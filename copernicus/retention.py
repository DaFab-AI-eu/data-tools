"""Reclaim DASI storage by wiping whole FDB databases, least recently used first.

A database (e.g. /data/root/cdse:s2a:sentinel-2-l2a:msil2a:202503:t32ulb) holds the products
acquired in one month: for Sentinel-2, in one tile.

Does nothing unless free disk space is below min_free_percent (default 0: disabled). It
then wipes databases, longest idle first, until their sizes add up to the target.
    min_idle_days (default 30): never wipe databases read or written this recently
    min_idle_hours (optional): the same in hours; when set, it replaces min_idle_days
    delete_size_gb (default unlimited): stop a run once this much has been wiped
Access times and sizes come from FDB. Databases with no recorded access are never wiped.

With cap_gb set, retention keeps the store's own size under that cap instead, for a store that
shares its file system with other data, where free space says nothing about the store. It adds up
the files under the store root and, above evict_above_percent of the cap (default 85), wipes
databases, longest idle first, down to evict_to_percent (default 70).

With --queue-dir, the ingestion queue's folder (one <product ID>.json per queued request, and the
writers' <database>.database.lock folders), the cap runs beside ingestion and staging instead of in
a maintenance window: it passes over a database that is locked or that a queued request names, and
wipes one only after taking its lock and reading its last use and the queue again.
When the store would stay above refuse_above_percent of its cap (default 95), the databases of
queued requests go too, longest idle first, until it is back below that mark, since a request
leaves the queue only once ingested.
In cap mode a database leaves the store in one rename into .trash in the store root, which FDB does
not read as a database, and is deleted there, so a new reader or a stopped run finds it whole or
gone; a run first deletes what an earlier one left in .trash, which the store counts until then.

Exits 3 if free space would still be below the target, or the store above evict_to_percent of its
cap, after wiping every idle database. Exits 75 while the store stays above refuse_above_percent of
its cap, so that writers can wait.

--clear-all wipes everything under the store root, ignoring the policy. Without
--do-it=true every mode is a dry run.

Example usage:
    python copernicus/retention.py
    python copernicus/retention.py --root=/data/root --do-it=true
    python copernicus/retention.py --root=/data/root --clear-all --do-it=true

"""

import argparse
import json
import logging
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import yaml
from logging_setup import setup_logging
from pydasi import Dasi

logger = logging.getLogger(__name__)

GIB = 1024**3
SECONDS_PER_DAY = 86400
EXIT_TARGET_OUT_OF_REACH = 3
EXIT_STORE_FULL = 75
DEFAULT_POLICY = {
    "min_free_percent": 0,
    "min_idle_days": 30,
    "min_idle_hours": None,
    "delete_size_gb": math.inf,
    "cap_gb": None,
    "evict_above_percent": 85,
    "evict_to_percent": 70,
    "refuse_above_percent": 95,
}

__copyright__ = "Copyright 2025, ECMWF"
__license__ = "Apache License Version 2.0"


def _parse_arguments() -> argparse.Namespace:
    arg_parser = argparse.ArgumentParser("retention_dasi_db")
    arg_parser.add_argument(
        "--root",
        type=Path,
        help="Dasi store root holding the database directories. default: /data/root",
        default=Path("/data/root"),
    )
    arg_parser.add_argument(
        "--config",
        type=Path,
        help="Retention policy YAML; a missing file means every default. default: /tools/copernicus/ingest/retention.yml",
        default=Path("/tools/copernicus/ingest/retention.yml"),
    )
    arg_parser.add_argument(
        "--dasi-config",
        type=Path,
        help="Dasi configuration of the store. default: /tools/copernicus/ingest/dasi.yml",
        default=Path("/tools/copernicus/ingest/dasi.yml"),
    )
    arg_parser.add_argument(
        "--queue-dir",
        type=Path,
        help="With cap_gb: the ingestion queue, one <product ID>.json per request and the writers' "
        "<database>.database.lock folders, so that retention runs beside ingestion and staging. default: none",
        default=None,
    )
    arg_parser.add_argument(
        "--do-it",
        choices=["true", "false"],
        help="Wipe for real. default: false (dry run)",
        default="false",
    )
    arg_parser.add_argument(
        "--clear-all",
        action="store_true",
        help="Wipe everything under the store root, ignoring the retention policy.",
    )
    arg_parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose output",
    )
    return arg_parser.parse_args()


def _full_date_key(key: dict[str, str]) -> dict[str, str]:
    """A database key as FDB requests accept it.

    FDB reports takedate as YearMonth; queries need a full date, so we expand 202503 to 2025-03-00, a day no product has.
    """
    month = key["takedate"]
    return {**key, "takedate": f"{month[:4]}-{month[4:]}-00"}


def _older_than(policy: dict) -> str:
    """fdb-last-access's --older-than in whole seconds: min_idle_hours when it is set, otherwise min_idle_days."""
    hours = policy["min_idle_hours"]
    seconds = hours * 3600 if hours is not None else policy["min_idle_days"] * SECONDS_PER_DAY
    return f"{round(seconds)}s"


def _idle_databases(dasi_config: Path, policy: dict) -> list[dict]:
    """The databases idle longer than the policy's floor, as fdb-last-access reports them, longest idle first."""
    idle = json.loads(
        subprocess.check_output(
            ["fdb-last-access", f"--config={dasi_config}", "--all", "--json", f"--older-than={_older_than(policy)}"]
        )
    )
    return sorted(idle, key=lambda database: database["age"], reverse=True)


def _dir_size(path: Path) -> int:
    """Bytes in the regular files below path, not following symlinks; a file deleted meanwhile counts as gone."""
    total = 0
    for directory, _folders, files in os.walk(path):
        for name in files:
            try:
                status = os.lstat(os.path.join(directory, name))
            except FileNotFoundError:
                continue
            if stat.S_ISREG(status.st_mode):
                total += status.st_size
    return total


def _run_retention(root: Path, dasi_config: Path, policy: dict[str, float], do_it: bool) -> None:
    usage = shutil.disk_usage(root)
    target_free = usage.total * policy["min_free_percent"] / 100
    delete_size = policy["delete_size_gb"] * GIB

    logger.info(
        "Free space: %.1f of %.1f GiB (%.1f%%), target %.1f%%",
        usage.free / GIB,
        usage.total / GIB,
        usage.free / usage.total * 100,
        policy["min_free_percent"],
    )
    if usage.free >= target_free:
        logger.info("Free space above threshold; nothing to delete.")
        return

    dasi = Dasi(str(dasi_config))
    freed = 0
    for database in _idle_databases(dasi_config, policy):
        if usage.free + freed >= target_free or freed >= delete_size:
            break
        key = _full_date_key(database["key"])
        stats = subprocess.check_output(
            ["fdb-stats", f"--config={dasi_config}", "--raw", "--minimum-keys=", ",".join(f"{k}={v}" for k, v in key.items())],
            text=True,
        )
        [total] = re.findall(r"^Total size\s*: ([\d,]+)", stats, re.MULTILINE)
        size = int(total.replace(",", ""))
        logger.info(
            "%s: %s [%.1f GiB, idle %.1f days]",
            "Wiping" if do_it else "Would wipe",
            ":".join(database["key"].values()),
            size / GIB,
            database["age"] / SECONDS_PER_DAY,
        )
        if do_it:
            for element in dasi.wipe({k: [v] for k, v in key.items()}, doit=True):
                logger.debug("%s", element)
        freed += size

    logger.info("Freeing %.1f GiB (projected free %.1f%%)", freed / GIB, (usage.free + freed) / usage.total * 100)
    if not do_it:
        logger.info("Dry run: pass --do-it=true to wipe these databases.")
    if usage.free + freed < target_free and freed < delete_size:
        logger.error("No idle databases left to wipe; free space stays below the target.")
        sys.exit(EXIT_TARGET_OUT_OF_REACH)


def _remove_tree(path: Path) -> None:
    """Delete a directory tree as far as it can be deleted now.

    Entries that another process deletes meanwhile are skipped. Any other failure, such as an NFS client's
    EBUSY for a file that a reader still holds open, is logged and left for a later run.
    """

    def keep(_function, name, exc_info):
        if not issubclass(exc_info[0], FileNotFoundError):
            logger.warning("Could not delete %s yet: %s", name, exc_info[1])

    shutil.rmtree(path, onerror=keep)


def _prepare_trash(trash: Path) -> None:
    """Create the store's .trash, and delete what earlier runs left in it."""
    trash.mkdir(exist_ok=True)
    for entry in trash.iterdir():
        _remove_tree(entry)


def _move_aside(path: Path, trash: Path) -> Path:
    """Move a database out of FDB's view in one rename, under a name of its own."""
    moved = trash / f"{path.name}.{time.time_ns()}"
    path.rename(moved)
    return moved


def _queued_databases(queue_dir: Path, warn: bool = True) -> set[str]:
    """The databases that the queued requests, one <product ID>.json each, will write."""
    from pydafab import INGESTORS
    from pydafab.dasi_copernicus import CopernicusKey

    databases = set()
    for request in queue_dir.glob("*.json"):
        try:
            collection = CopernicusKey.from_product_id("", request.stem)["collection"]
            databases.add(CopernicusKey.from_product_id(INGESTORS[collection].source, request.stem).database())
        except (KeyError, ValueError):
            if warn:
                logger.warning("Queued request names no product that an ingestor archives: %s", request.name)
    return databases


def _still_idle(dasi_config: Path, database: dict, policy: dict) -> bool:
    """Whether FDB still records the database as idle beyond the policy's floor."""
    request = ",".join(f"{k}={v}" for k, v in _full_date_key(database["key"]).items())
    older_than = f"--older-than={_older_than(policy)}"
    found = subprocess.run(
        ["fdb-last-access", f"--config={dasi_config}", "--json", "--raw", older_than, request],
        capture_output=True,
        text=True,
    )
    return found.returncode == 0 and bool(json.loads(found.stdout or "[]"))


def _wipe_unless_in_use(
    trash: Path,
    dasi_config: Path,
    database: dict,
    policy: dict,
    queue_dir: Path,
    description: str,
    spare_queued: bool = True,
) -> bool:
    """Wipe a database under its writers' lock, unless it is locked, or was used (or, with spare_queued, queued)
    since the scan.

    Returns whether the database is gone: wiped here, or by another run since the scan.
    """
    path = Path(database["location"])
    lock = queue_dir / f"{path.name}.database.lock"
    try:
        lock.mkdir()
    except FileExistsError:
        logger.info("Kept, locked: %s", path.name)
        return False
    try:
        if not path.is_dir():
            logger.info("Gone since the scan: %s", path.name)
            return True
        if spare_queued and path.name in _queued_databases(queue_dir, warn=False):
            logger.info("Kept, queued since the scan: %s", path.name)
            return False
        if not _still_idle(dasi_config, database, policy):
            logger.info("Kept, used since the scan: %s", path.name)
            return False
        logger.info("Wiping: %s", description)
        moved = _move_aside(path, trash)
    finally:
        lock.rmdir()
    _remove_tree(moved)
    return True


def _run_cap(root: Path, dasi_config: Path, policy: dict, do_it: bool, queue_dir: Path | None = None) -> None:
    if not (
        policy["cap_gb"] > 0
        and 0 < policy["evict_to_percent"] < policy["evict_above_percent"] <= policy["refuse_above_percent"] <= 100
    ):
        raise SystemExit(
            "Invalid cap: cap_gb must be above 0, and "
            "0 < evict_to_percent < evict_above_percent <= refuse_above_percent <= 100"
        )
    cap = policy["cap_gb"] * GIB
    trash = root / ".trash"
    if do_it:
        _prepare_trash(trash)
    used = _dir_size(root)
    if not do_it and trash.is_dir() and any(trash.iterdir()):
        logger.info("Would delete what earlier runs left in %s first", trash)
        used -= _dir_size(trash)
    logger.info("Store: %.1f of its %.1f GiB cap (%.1f%%)", used / GIB, cap / GIB, used / cap * 100)
    if used <= cap * policy["evict_above_percent"] / 100:
        logger.info("Store at or below %s%% of its cap; nothing to delete.", policy["evict_above_percent"])
        return

    target = cap * policy["evict_to_percent"] / 100
    refuse = cap * policy["refuse_above_percent"] / 100
    wiped = set()

    def wipe_down_to(mark: float, spare_queued: bool) -> None:
        nonlocal used
        queued = _queued_databases(queue_dir) if queue_dir is not None and spare_queued else set()
        for database in _idle_databases(dasi_config, policy):
            if used <= mark:
                break
            path = Path(database["location"])
            if path.name in wiped:
                continue
            if path.name in queued:
                logger.info("Kept, queued: %s", path.name)
                continue
            if queue_dir is not None and (queue_dir / f"{path.name}.database.lock").is_dir():
                logger.info("Kept, locked: %s", path.name)
                continue
            size = _dir_size(path)
            description = f"{path.name} [{size / GIB:.1f} GiB, idle {database['age'] / 3600:.1f} h]"
            if not do_it:
                logger.info("Would wipe: %s", description)
                used -= size
            elif queue_dir is None:
                logger.info("Wiping: %s", description)
                _remove_tree(_move_aside(path, trash))
                used = _dir_size(root)  # measured again, so that the stop counts what the wipe actually freed
            elif _wipe_unless_in_use(trash, dasi_config, database, policy, queue_dir, description, spare_queued):
                used = _dir_size(root)
            else:
                continue
            wiped.add(path.name)

    wipe_down_to(target, spare_queued=True)
    if used > refuse and queue_dir is not None:
        # A request leaves the queue only once ingested, which cannot happen while writes are refused
        logger.warning(
            "Store above %s%% of its cap: wiping databases of queued requests too", policy["refuse_above_percent"]
        )
        wipe_down_to(refuse, spare_queued=False)

    logger.info("Store now %.1f GiB (%.1f%% of its cap)", used / GIB, used / cap * 100)
    if not do_it:
        logger.info("Dry run: pass --do-it=true to wipe these databases.")
    if used > refuse:
        logger.warning("Store still above %s%% of its cap: refusing writes.", policy["refuse_above_percent"])
        sys.exit(EXIT_STORE_FULL)
    if used > target:
        logger.error(
            "The databases that may go are gone; the store stays above %s%% of its cap.", policy["evict_to_percent"]
        )
        sys.exit(EXIT_TARGET_OUT_OF_REACH)


def _run_clear_all(root: Path, do_it: bool) -> None:
    children = sorted(root.iterdir())
    logger.info("Clear-all under: %s", root)
    logger.info("Found %d items", len(children))

    for child in children:
        if do_it:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
            logger.info("Deleted: %s", child)
        else:
            logger.info("Would delete: %s", child)

    if not do_it:
        logger.info("Dry run: pass --do-it=true to delete these items.")


def main() -> None:
    args = _parse_arguments()
    setup_logging(args.verbose)
    # A stop (SIGTERM, as Kubernetes and Slurm send) runs the finally blocks, which release the locks this run holds
    signal.signal(signal.SIGTERM, lambda signum, _frame: sys.exit(128 + signum))
    do_it = args.do_it == "true"

    if not args.root.is_dir() or args.root.is_symlink():
        raise SystemExit(f"Dasi store root not found or unsafe (volume not mounted?): {args.root}")

    if args.clear_all:
        _run_clear_all(args.root, do_it)
    else:
        settings = yaml.safe_load(args.config.read_text()) if args.config.is_file() else None
        policy = DEFAULT_POLICY | (settings or {})
        if args.queue_dir is not None and (policy["cap_gb"] is None or not args.queue_dir.is_dir()):
            raise SystemExit(f"--queue-dir needs cap_gb and an existing folder: {args.queue_dir}")
        if policy["cap_gb"] is not None:
            _run_cap(args.root, args.dasi_config, policy, do_it, args.queue_dir)
        else:
            _run_retention(args.root, args.dasi_config, policy, do_it)


if __name__ == "__main__":
    main()
