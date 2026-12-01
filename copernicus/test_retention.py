"""End to end against FDB access timestamps and a real store: runs in the DASI image."""

import json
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
        return result.returncode, sorted(path.name for path in root.iterdir()), result.stderr

    return run


TARGET_OUT_OF_REACH = 3
STORE_FULL = 75
ONE_BYTE_CAP = "0.000000001"
COLD = "cdse:s2a:sentinel-2-l2a:msil2a:202503:t32ulb"
WARM = "cdse:s2b:sentinel-2-l2a:msil2a:202504:t32ulb"
FRESH = "cdse:s2c:sentinel-2-l2a:msil2a:202505:t32ulb"
UNKNOWN = "cdse:s2c:sentinel-2-l2a:msil2a:202506:t32ulb"


def test_never_wipes_recently_accessed_or_unrecorded_databases(store):
    _, remaining, log = store(do_it="true", cap_gb=ONE_BYTE_CAP, min_idle_days=7)
    assert remaining == [FRESH, UNKNOWN]
    assert log.index(f"Wiping: {COLD}") < log.index(f"Wiping: {WARM}")


def test_min_idle_days_defaults_to_30(store):
    _, remaining, _ = store(do_it="true", cap_gb=ONE_BYTE_CAP)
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
    _, remaining, _ = store(do_it="true", cap_gb=ONE_BYTE_CAP, min_idle_days=7, min_idle_hours=3.5)
    assert remaining == [FRESH, UNKNOWN]
    _, remaining, _ = store(do_it="true", cap_gb=ONE_BYTE_CAP, min_idle_days=7, min_idle_hours=2.5)
    assert remaining == [UNKNOWN]


def test_min_idle_days_0_spares_only_unrecorded_databases(store):
    _, remaining, _ = store(do_it="true", cap_gb=ONE_BYTE_CAP, min_idle_days=0)
    assert remaining == [UNKNOWN]


def database_sizes(root):
    return {path.name: sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) for path in root.iterdir()}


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


def lock(tmp_path, mission):
    """Lock a mission's databases as a wipe does when it starts, and as it leaves them when it is killed."""
    subprocess.run(
        ["fdb-lock", f"--config={tmp_path / 'dasi.yml'}", "--archive", "--retrieve", "--list", "--raw",
         "--minimum-keys=", f"source=cdse,mission={mission}"],
        check=True, capture_output=True,
    )


def test_wipe_locked_wipes_the_databases_a_killed_wipe_left_locked(store, tmp_path):
    lock(tmp_path, "s2a")
    _, remaining, log = store("false", "--wipe-locked", cap_gb=1)
    assert remaining == [COLD, WARM, FRESH, UNKNOWN] and f"Would wipe: {COLD}" in log
    exit_code, remaining, _ = store("true", "--wipe-locked", cap_gb=1)
    assert exit_code == 0
    assert remaining == [WARM, FRESH, UNKNOWN]


def test_cap_leaves_a_database_being_wiped_and_counts_it(store, tmp_path):
    lock(tmp_path, "s2a")
    sizes = database_sizes(tmp_path / "root")
    cap = sum(sizes.values()) / 0.90
    expected, left = cap_outcome(sizes, cap)
    exit_code, remaining, log = store(do_it="true", min_idle_days=7, cap_gb=cap / 1024**3)
    assert remaining == sorted([COLD, *expected])
    assert exit_code == (0 if left <= 0.70 * cap else TARGET_OUT_OF_REACH)
    assert f"Leaving {COLD}" in log


def test_a_database_that_cannot_be_wiped_does_not_count_as_freed(store, tmp_path):
    root = tmp_path / "root"
    (root / COLD / "folder" / "inner").mkdir(parents=True)
    cap = sum(database_sizes(root).values()) / 0.90
    exit_code, remaining, log = store(do_it="true", min_idle_days=7, cap_gb=cap / 1024**3)
    assert remaining == [COLD, FRESH, UNKNOWN]
    assert exit_code == (0 if sum(database_sizes(root).values()) <= 0.70 * cap else TARGET_OUT_OF_REACH)
    assert f"Could not wipe {COLD}" in log


ARCHIVE_WITHOUT_FLUSHING = """
import json, os, sys
from pydasi import Dasi

dasi = Dasi(sys.argv[1])
dasi.archive(json.loads(sys.argv[2]), b"y" * 1024)
os._exit(0)
"""


def test_a_writer_killed_before_its_flush_does_not_stop_retention(store, tmp_path):
    cold = tmp_path / "root" / COLD
    before = set(cold.glob("*.data"))
    product = s2_key("s2a", "2025-03-28", "b02")
    subprocess.run(
        [sys.executable, "-c", ARCHIVE_WITHOUT_FLUSHING, str(tmp_path / "dasi.yml"), json.dumps(product)], check=True
    )
    assert len(set(cold.glob("*.data")) - before) == 1
    subprocess.run(
        ["fdb-touch", f"--config={tmp_path / 'dasi.yml'}", "--read", "--write", "--raw", "--minimum-keys=",
         "--time=20260101", "source=cdse,mission=s2a"],
        check=True, capture_output=True,
    )
    _, remaining, _ = store(do_it="true", cap_gb=ONE_BYTE_CAP, min_idle_days=7)
    assert remaining == [FRESH, UNKNOWN]


def test_cap_that_idle_databases_cannot_meet_exits_3(store, tmp_path):
    sizes = database_sizes(tmp_path / "root")
    cap = (sizes[FRESH] + sizes[UNKNOWN]) / 0.75  # what the idle databases leave stays above 70 %
    exit_code, remaining, _ = store(do_it="true", min_idle_days=7, cap_gb=cap / 1024**3)
    assert exit_code == TARGET_OUT_OF_REACH
    assert remaining == [FRESH, UNKNOWN]


def test_store_that_stays_above_its_top_mark_exits_75(store):
    exit_code, remaining, _ = store(do_it="true", min_idle_days=7, cap_gb=ONE_BYTE_CAP)
    assert exit_code == STORE_FULL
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
        {"cap_gb": 1, "evict_above_percent": 96},
        {"cap_gb": 1, "refuse_above_percent": 101},
    ],
)
def test_cap_refuses_settings_it_cannot_keep(store, settings):
    exit_code, remaining, log = store(do_it="true", min_idle_days=7, **settings)
    assert exit_code == 1 and "Invalid cap" in log
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]


def test_without_a_cap_nothing_is_wiped(store):
    exit_code, remaining, _ = store(do_it="true")
    assert exit_code == 0
    assert remaining == [COLD, WARM, FRESH, UNKNOWN]
