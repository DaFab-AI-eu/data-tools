"""Reclaim DASI storage by wiping whole FDB databases, least recently used first.

A database (e.g. /data/root/cdse:s2a:sentinel-2-l2a:msil2a:202503:t32ulb) holds the products
acquired in one month: for Sentinel-2, in one tile.

Keeps the store's own size under cap_gb, and does nothing without it. It adds up the files under
the store root and, above evict_above_percent of the cap (default 85), wipes databases, longest
idle first, down to evict_to_percent (default 70).
    min_idle_days (default 30): never wipe databases read or written this recently
    min_idle_hours (optional): the same in hours; when set, it replaces min_idle_days
Access times come from FDB. Databases with no recorded access are never wiped.

Retention can run beside ingestion and staging: FDB locks a database for as long as it is wiping it,
so archiving into it fails and reads find nothing, while every other database stays in use. Eviction
leaves a locked database to the wipe that locked it and counts it as freed. A wipe that is killed leaves
its database locked: --wipe-locked wipes every locked database first, for the run after one that was killed.

Exits 3 if the store would still be above evict_to_percent of its cap after wiping every idle
database. Exits 75 instead while the store stays above refuse_above_percent of its cap (default 95),
so that writers can wait.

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
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import yaml
from logging_setup import setup_logging
from pydasi import Dasi, DASIException

logger = logging.getLogger(__name__)

GIB = 1024**3
SECONDS_PER_DAY = 86400
FDB_LOCKS = ("archive.lock", "retrieve.lock", "list.lock")
EXIT_TARGET_OUT_OF_REACH = 3
EXIT_STORE_FULL = 75
DEFAULT_POLICY = {
    "min_idle_days": 30,
    "min_idle_hours": None,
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
        "--wipe-locked",
        action="store_true",
        help="First wipe every locked database, as a killed wipe leaves them: for the run after one that was killed.",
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


def _databases(dasi_config: Path, *options: str) -> list[dict]:
    """The store's databases as fdb-last-access reports them."""
    command = ["fdb-last-access", f"--config={dasi_config}", "--all", "--json", *options]
    return json.loads(subprocess.check_output(command))


def _idle_databases(dasi_config: Path, policy: dict) -> list[dict]:
    """The databases idle longer than the policy's floor, longest idle first."""
    idle = _databases(dasi_config, f"--older-than={_older_than(policy)}")
    return sorted(idle, key=lambda database: database["age"], reverse=True)


def _locked(database: Path) -> bool:
    """Whether FDB holds the database locked, as it does for as long as a wipe lasts."""
    return any((database / name).exists() for name in FDB_LOCKS)


def _wipe(dasi_config: Path, key: dict[str, str]) -> None:
    request = {k: [v] for k, v in _full_date_key(key).items()}
    try:
        for element in Dasi(str(dasi_config)).wipe(request, doit=True, all=True):
            logger.debug("%s", element)
    except DASIException as error:
        logger.warning("Could not wipe %s: %s", ":".join(key.values()), error)


def _wipe_locked(dasi_config: Path, do_it: bool) -> None:
    """Wipe the locked databases: what a killed wipe leaves."""
    for database in _databases(dasi_config):
        if _locked(Path(database["location"])):
            logger.info("%s: %s [locked]", "Wiping" if do_it else "Would wipe", ":".join(database["key"].values()))
            if do_it:
                _wipe(dasi_config, database["key"])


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


def _wipe_idle(dasi_config: Path, policy: dict, to_free: float, do_it: bool) -> int:
    """Wipe databases, longest idle first, until what that frees adds up to to_free bytes. Returns those bytes.

    A database that another retention is wiping counts as freed, so that concurrent runs do not each go on to the
    next one. A wipe that fails frees only what it removed.
    """
    freed = 0
    for database in _idle_databases(dasi_config, policy):
        if freed >= to_free:
            break
        location = Path(database["location"])
        size = _dir_size(location)
        name = ":".join(database["key"].values())
        if _locked(location):
            logger.info("Leaving %s to the wipe that locked it [%.1f GiB]", name, size / GIB)
        else:
            logger.info(
                "%s: %s [%.1f GiB, idle %.1f days]",
                "Wiping" if do_it else "Would wipe",
                name,
                size / GIB,
                database["age"] / SECONDS_PER_DAY,
            )
            if do_it:
                _wipe(dasi_config, database["key"])
                size -= _dir_size(location)
        freed += size
    if not do_it:
        logger.info("Dry run: pass --do-it=true to wipe these databases.")
    return freed


def _run_cap(root: Path, dasi_config: Path, policy: dict, do_it: bool, wipe_locked: bool) -> None:
    if not (
        policy["cap_gb"] > 0
        and 0 < policy["evict_to_percent"] < policy["evict_above_percent"] <= policy["refuse_above_percent"] <= 100
    ):
        raise SystemExit(
            "Invalid cap: cap_gb must be above 0, and "
            "0 < evict_to_percent < evict_above_percent <= refuse_above_percent <= 100"
        )
    if wipe_locked:
        _wipe_locked(dasi_config, do_it)
    cap = policy["cap_gb"] * GIB
    used = _dir_size(root)
    logger.info("Store: %.1f of its %.1f GiB cap (%.1f%%)", used / GIB, cap / GIB, used / cap * 100)
    if used <= cap * policy["evict_above_percent"] / 100:
        logger.info("Store at or below %s%% of its cap; nothing to delete.", policy["evict_above_percent"])
        return

    target = cap * policy["evict_to_percent"] / 100
    used -= _wipe_idle(dasi_config, policy, used - target, do_it)
    logger.info("Store after wiping: %.1f GiB (%.1f%% of its cap)", used / GIB, used / cap * 100)
    if used > cap * policy["refuse_above_percent"] / 100:
        logger.error(
            "No idle databases left to wipe; the store stays above %s%% of its cap: refusing writes.",
            policy["refuse_above_percent"],
        )
        sys.exit(EXIT_STORE_FULL)
    if used > target:
        logger.error(
            "No idle databases left to wipe; the store stays above %s%% of its cap.", policy["evict_to_percent"]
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
    do_it = args.do_it == "true"

    if not args.root.is_dir() or args.root.is_symlink():
        raise SystemExit(f"Dasi store root not found or unsafe (volume not mounted?): {args.root}")

    if args.clear_all:
        _run_clear_all(args.root, do_it)
    else:
        settings = yaml.safe_load(args.config.read_text()) if args.config.is_file() else None
        policy = DEFAULT_POLICY | (settings or {})
        if policy["cap_gb"] is None:
            logger.info("No cap_gb set; nothing to delete.")
        else:
            _run_cap(args.root, args.dasi_config, policy, do_it, args.wipe_locked)


if __name__ == "__main__":
    main()
