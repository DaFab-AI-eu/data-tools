"""End to end against FDB access timestamps and a real store: runs in the DASI image."""

import logging
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

RETENTION = Path(__file__).parent / "retention.py"
SCHEMA = Path(__file__).parent / "ingest" / "schema"

pytestmark = pytest.mark.skipif(shutil.which("fdb-last-access") is None, reason="needs FDB with access timestamps")


def s2_key(mission, takedate, asset):
    return {
        "source": "cdse", "mission": mission, "collection": "sentinel-2-l2a", "level": "msil2a",
        "takedate": takedate, "gridcode": "t32ulb", "procver": "05.11", "taketime": "103741",
        "procdate": "20250322t161215", "orbit": "8", "asset_name": asset, "mediatype": "image_jp2",
    }


@pytest.fixture
def store(tmp_path):
    """Four S2 tile-month databases: idle since January, idle since June, just written, and never recorded."""
    from pydasi import Dasi

    root = tmp_path / "root"
    root.mkdir()
    dasi_config = tmp_path / "dasi.yml"
    dasi_config.write_text(
        f"schema: {SCHEMA}\ncatalogue: toc\nstore: file\nspaces:\n  - roots:\n      - path: {root}\n"
    )
    dasi = Dasi(str(dasi_config))
    for mission, takedate in [("s2a", "2025-03-05"), ("s2a", "2025-03-22"), ("s2b", "2025-04-10"),
                              ("s2c", "2025-05-10"), ("s2c", "2025-06-10")]:
        dasi.archive(s2_key(mission, takedate, "b01"), b"x" * 1024)
    dasi.flush()

    def touch(mission, when):
        subprocess.run(
            ["fdb-touch", f"--config={dasi_config}", "--read", "--write", "--raw", "--minimum-keys=",
             f"--time={when}", f"source=cdse,mission={mission}"],
            check=True, capture_output=True,
        )

    touch("s2a", "20260101")
    touch("s2b", "20260601")
    for name in ("read.timestamp", "write.timestamp"):
        (root / "cdse:s2c:sentinel-2-l2a:msil2a:202506:t32ulb" / name).unlink()

    policy = tmp_path / "retention.yml"

    def run(do_it, *options, **settings):
        policy.write_text("".join(f"{name}: {value}\n" for name, value in settings.items()))
        result = subprocess.run(
            [sys.executable, str(RETENTION), f"--root={root}", f"--config={policy}",
             f"--dasi-config={dasi_config}", f"--do-it={do_it}", *options],
            capture_output=True, text=True, check=False,
        )
        return result.returncode, sorted(path.name for path in root.iterdir() if path.name != ".trash"), result.stderr

    return run


TARGET_OUT_OF_REACH = 3
STORE_FULL = 75
COLD ="cdse:s2a:sentinel-2-l2a:msil2a:202503:t32ulb"
WARM = "cdse:s2b:sentinel-2-l2a:msil2a:202504:t32ulb"
FRESH = "cdse:s2c:sentinel-2-l2a:msil2a:202505:t32ulb"
UNKNOWN = "cdse:s2c:sentinel-2-l2a:msil2a:202506:t32ulb"
COLD_PRODUCT = "S2A_MSIL2A_20250305T103741_N0511_R008_T32ULB_20250322T161215"
WARM_PRODUCT = "S2B_MSIL2A_20250410T103741_N0511_R008_T32ULB_20250322T161215"


def test_delete_size_stops_after_the_least_recently_used_database(store):
    exit_code, remaining, log = store(do_it="true", min_free_percent=100, min_idle_days=7, delete_size_gb="0.000001")
    assert exit_code == 0
    assert remaining == [WARM, FRESH, UNKNOWN]
    assert f"Wiping: {COLD}" in log


def test_never_wipes_recently_accessed_or_unrecorded_databases(store):
    exit_code, remaining, log = store(do_it="true", min_free_percent=100, min_idle_days=7)
    assert exit_code == TARGET_OUT_OF_REACH
    assert remaining == [FRESH, UNKNOWN]
    assert log.index(f"Wiping: {COLD}") < log.index(f"Wiping: {WARM}")


def test_min_idle_days_defaults_to_30(store):
    _, remaining, _ = store(do_it="true", min_free_percent=100)
    assert remaining == [FRESH, UNKNOWN]


def test_min_idle_hours_replaces_min_idle_days(store, tmp_path):
    hours_ago = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y%m%d%H%M%S")
    subprocess.run(
        ["fdb-touch", f"--config={tmp_path / 'dasi.yml'}", "--read", "--write", "--raw", "--minimum-keys=",
         f"--time={hours_ago}", "source=cdse,mission=s2c"],
        check=True, capture_output=True,
    )
    for name in ("read.timestamp", "write.timestamp"):  # fdb-touch recorded UNKNOWN too; it stays unrecorded
        (tmp_path / "root" / UNKNOWN / name).unlink()
    _, remaining, _ = store(do_it="true", min_free_percent=100, min_idle_days=7, min_idle_hours=3.5)
    assert remaining == [FRESH, UNKNOWN]
    _, remaining, _ = store(do_it="true", min_free_percent=100, min_idle_days=7, min_idle_hours=2.5)
    assert remaining == [UNKNOWN]


def test_min_idle_days_0_spares_only_unrecorded_databases(store):
    _, remaining, _ = store(do_it="true", min_free_percent=100, min_idle_days=0)
    assert remaining == [UNKNOWN]


def database_sizes(root):
    return {
        path.name: sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
        for path in root.iterdir()
        if path.name != ".trash"
    }


def cap_outcome(sizes, cap, evict_to=0.70):
    """What the cap should wipe: the idle databases, longest idle first, until the store is at evict_to."""
    used, wiped = sum(sizes.values()), []
    for name in (COLD, WARM):
        if used <= evict_to * cap:
            break
        wiped.append(name)
        used -= sizes[name]
    return sorted(set(sizes) - set(wiped)), used


def test_cap_wipes_the_least_recently_used_down_to_its_lower_mark(store, tmp_path):
    sizes = database_sizes(tmp_path / "root")
    cap = sum(sizes.values()) / 0.90
    expected, left = cap_outcome(sizes, cap)
    exit_code, remaining, log = store(do_it="true", min_idle_days=7, cap_gb=cap / 1024**3)
    assert remaining == expected and COLD not in remaining
    assert exit_code == (0 if left <= 0.70 * cap else TARGET_OUT_OF_REACH)
    assert f"Wiping: {COLD}" in log


def test_cap_wipes_nothing_below_its_upper_mark(store, tmp_path):
    sizes = database_sizes(tmp_path / "root")
    exit_code, remaining, _ = store(do_it="true", min_idle_days=7, cap_gb=sum(sizes.values()) / 0.80 / 1024**3)
    assert exit_code == 0
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]


def test_cap_that_idle_databases_cannot_meet_exits_3(store, tmp_path):
    sizes = database_sizes(tmp_path / "root")
    cap = (sizes[FRESH] + sizes[UNKNOWN]) / 0.75  # what the idle databases leave stays above 70 %
    exit_code, remaining, _ = store(do_it="true", min_idle_days=7, cap_gb=cap / 1024**3)
    assert exit_code == TARGET_OUT_OF_REACH
    assert remaining == [FRESH, UNKNOWN]


def test_cap_dry_run_wipes_nothing(store, tmp_path):
    sizes = database_sizes(tmp_path / "root")
    _, remaining, log = store(do_it="false", min_idle_days=7, cap_gb=sum(sizes.values()) / 0.90 / 1024**3)
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]
    assert f"Would wipe: {COLD}" in log


@pytest.mark.parametrize(
    "settings",
    [
        {"cap_gb": 0},
        {"cap_gb": 1, "evict_to_percent": 85},
        {"cap_gb": 1, "evict_above_percent": 101},
        {"cap_gb": 1, "refuse_above_percent": 80},
    ],
)
def test_cap_refuses_settings_it_cannot_keep(store, settings):
    exit_code, remaining, log = store(do_it="true", min_idle_days=7, **settings)
    assert exit_code == 1 and "Invalid cap" in log
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]


def import_retention():
    sys.path.insert(0, str(Path(__file__).parent))
    import retention

    return retention


def cap_after_warm(sizes):
    """A cap that leaves the store at 90 % of it once WARM alone is wiped."""
    return (sum(sizes.values()) - sizes[WARM]) / 0.90


def test_cap_keeps_a_locked_database(store, tmp_path):
    queue = tmp_path / "queue"
    (queue / f"{COLD}.database.lock").mkdir(parents=True)
    cap_gb = cap_after_warm(database_sizes(tmp_path / "root")) / 1024**3
    _, _, log = store("false", f"--queue-dir={queue}", min_idle_days=7, cap_gb=cap_gb)
    assert f"Kept, locked: {COLD}" in log and f"Would wipe: {WARM}" in log and f"Would wipe: {COLD}" not in log
    _, remaining, log = store("true", f"--queue-dir={queue}", min_idle_days=7, cap_gb=cap_gb)
    assert COLD in remaining and WARM not in remaining
    assert f"Kept, locked: {COLD}" in log
    assert (queue / f"{COLD}.database.lock").is_dir()


def test_cap_keeps_a_database_that_a_queued_request_names(store, tmp_path):
    queue = tmp_path / "queue"
    queue.mkdir()
    (queue / f"{COLD_PRODUCT}.json").write_text("{}\n")
    sizes = database_sizes(tmp_path / "root")
    _, remaining, log = store("true", f"--queue-dir={queue}", min_idle_days=7, cap_gb=cap_after_warm(sizes) / 1024**3)
    assert COLD in remaining and WARM not in remaining
    assert f"Kept, queued: {COLD}" in log


def test_cap_warns_once_of_a_queued_request_it_cannot_read(store, tmp_path):
    queue = tmp_path / "queue"
    queue.mkdir()
    (queue / "not-a-product.json").write_text("{}\n")
    sizes = database_sizes(tmp_path / "root")
    cap = sum(sizes.values()) / 0.90
    _, remaining, log = store("true", f"--queue-dir={queue}", min_idle_days=7, cap_gb=cap / 1024**3)
    assert log.count("Queued request names no product that an ingestor archives: not-a-product.json") == 1
    assert remaining == cap_outcome(sizes, cap)[0]


def test_queue_dir_must_exist_and_needs_cap_gb(store, tmp_path):
    exit_code, _, log = store("true", f"--queue-dir={tmp_path / 'missing'}", min_idle_days=7, cap_gb=1)
    assert exit_code == 1 and "--queue-dir needs cap_gb and an existing folder" in log
    queue = tmp_path / "queue"
    queue.mkdir()
    exit_code, remaining, log = store("true", f"--queue-dir={queue}", min_free_percent=100, min_idle_days=7)
    assert exit_code == 1 and "--queue-dir needs cap_gb and an existing folder" in log
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]


@pytest.fixture
def wipe_cold(store, tmp_path, caplog):
    """Scan the store as the cap does, then return a call that tries to wipe COLD, as scanned, under its lock."""
    caplog.set_level(logging.INFO)
    retention = import_retention()
    dasi_config = tmp_path / "dasi.yml"
    policy = retention.DEFAULT_POLICY | {"min_idle_days": 7}
    [cold] = [d for d in retention._idle_databases(dasi_config, policy) if Path(d["location"]).name == COLD]
    (tmp_path / "queue").mkdir()
    trash = tmp_path / "root" / ".trash"
    trash.mkdir()
    return lambda: retention._wipe_unless_in_use(trash, dasi_config, cold, policy, tmp_path / "queue", COLD)


def test_cap_wipes_under_the_lock_and_releases_it(wipe_cold, tmp_path, caplog):
    assert wipe_cold()
    assert not (tmp_path / "root" / COLD).exists() and not any((tmp_path / "queue").iterdir())
    assert not any((tmp_path / "root" / ".trash").iterdir())
    assert wipe_cold() and f"Gone since the scan: {COLD}" in caplog.text
    assert not any((tmp_path / "queue").iterdir())


def test_cap_keeps_a_database_used_since_its_scan(wipe_cold, tmp_path, caplog):
    subprocess.run(
        ["fdb-touch", f"--config={tmp_path / 'dasi.yml'}", "--read", "--raw", "--minimum-keys=",
         "source=cdse,mission=s2a"],
        check=True, capture_output=True,
    )
    assert not wipe_cold() and f"Kept, used since the scan: {COLD}" in caplog.text
    assert (tmp_path / "root" / COLD).is_dir() and not any((tmp_path / "queue").iterdir())


def test_cap_keeps_a_database_queued_since_its_scan(wipe_cold, tmp_path, caplog):
    (tmp_path / "queue" / f"{COLD_PRODUCT}.json").write_text("{}\n")
    assert not wipe_cold() and f"Kept, queued since the scan: {COLD}" in caplog.text
    assert (tmp_path / "root" / COLD).is_dir()
    assert [path.name for path in (tmp_path / "queue").iterdir()] == [f"{COLD_PRODUCT}.json"]


def test_cap_refuses_writes_when_nothing_idle_can_go(store, tmp_path):
    sizes = database_sizes(tmp_path / "root")
    exit_code, remaining, log = store("true", min_idle_days=10000, cap_gb=sum(sizes.values()) / 0.97 / 1024**3)
    assert exit_code == STORE_FULL
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]
    assert "refusing writes" in log


def test_cap_wipes_queued_databases_when_only_they_keep_the_store_full(store, tmp_path):
    queue = tmp_path / "queue"
    queue.mkdir()
    (queue / f"{COLD_PRODUCT}.json").write_text("{}\n")
    sizes = database_sizes(tmp_path / "root")
    cap = (sum(sizes.values()) - sizes[WARM]) / 0.97  # wiping WARM alone leaves the store above 95 %
    left = sum(sizes.values()) - sizes[WARM] - sizes[COLD]
    exit_code, remaining, log = store("true", f"--queue-dir={queue}", min_idle_days=7, cap_gb=cap / 1024**3)
    assert remaining == [FRESH, UNKNOWN]
    assert "databases of queued requests too" in log
    assert exit_code == (0 if left <= 0.70 * cap else TARGET_OUT_OF_REACH)


def test_cap_wipes_queued_databases_only_down_to_the_refusal_mark(store, tmp_path):
    queue = tmp_path / "queue"
    queue.mkdir()
    for product in (COLD_PRODUCT, WARM_PRODUCT):
        (queue / f"{product}.json").write_text("{}\n")
    sizes = database_sizes(tmp_path / "root")
    cap = (sum(sizes.values()) - sizes[COLD]) / 0.94  # wiping COLD alone brings the store back below 95 %
    exit_code, remaining, _ = store("true", f"--queue-dir={queue}", min_idle_days=7, cap_gb=cap / 1024**3)
    assert remaining == [WARM, FRESH, UNKNOWN]
    assert exit_code == TARGET_OUT_OF_REACH


def test_cap_moves_a_database_aside_before_deleting_it(store, tmp_path, monkeypatch):
    retention = import_retention()
    root = tmp_path / "root"
    sizes = database_sizes(root)
    files = sorted(path.name for path in (root / COLD).iterdir())
    deleted, remove_tree = [], retention._remove_tree

    def record_then_remove(path):
        deleted.append((path, sorted(entry.name for entry in path.iterdir())))
        remove_tree(path)

    monkeypatch.setattr(retention, "_remove_tree", record_then_remove)
    cap = (sum(sizes.values()) - sizes[COLD]) / 0.69  # wiping COLD alone reaches the lower mark
    policy = retention.DEFAULT_POLICY | {"min_idle_days": 7, "cap_gb": cap / 1024**3}
    retention._run_cap(root, tmp_path / "dasi.yml", policy, do_it=True)
    [(moved, moved_files)] = deleted
    assert moved.parent == root / ".trash"
    assert moved.name.startswith(f"{COLD}.") and moved.name[len(COLD) + 1 :].isdigit()
    assert moved_files == files
    assert not (root / COLD).exists() and not any((root / ".trash").iterdir())


def test_cap_deletes_what_a_stopped_run_left_in_trash_first(store, tmp_path):
    root = tmp_path / "root"
    sizes = database_sizes(root)
    cap = sum(sizes.values()) / 0.80  # the databases alone stay below the upper mark, with the leftover above it
    leftover = root / ".trash" / f"{COLD}.1"
    leftover.mkdir(parents=True)
    (leftover / "toc").write_bytes(b"x" * round(0.10 * cap))
    exit_code, _, log = store("false", min_idle_days=7, cap_gb=cap / 1024**3)
    assert exit_code == 0 and "Would delete what earlier runs left" in log and "Would wipe" not in log
    assert leftover.is_dir()
    exit_code, remaining, log = store("true", min_idle_days=7, cap_gb=cap / 1024**3)
    assert exit_code == 0 and "Wiping" not in log
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]
    assert not any((root / ".trash").iterdir())


def test_without_min_free_percent_nothing_is_wiped(store):
    exit_code, remaining, _ = store(do_it="true")
    assert exit_code == 0
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]


def test_dry_run_wipes_nothing(store):
    exit_code, remaining, log = store(do_it="false", min_free_percent=100, min_idle_days=7)
    assert exit_code == TARGET_OUT_OF_REACH
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]
    assert f"Would wipe: {COLD}" in log
