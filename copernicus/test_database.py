"""CopernicusKey.database() against the schema and against the folders DASI makes: runs in the DASI image."""

import re
from pathlib import Path

from pydafab.dasi_copernicus import S1_DATABASE, S2_DATABASE, CopernicusKey

SCHEMA = Path(__file__).parent / "ingest" / "schema"
EXAMPLES = re.findall(r"# Example: (\S+) +\(asset (\S+), (\S+)\)\n#\s+dir:\s+(\S+)", SCHEMA.read_text())


def key_of(product_id, database, asset_name=None):
    return CopernicusKey.from_product_id(database.split(":", 1)[0].upper(), product_id, asset_name)


def test_the_schema_has_an_example_per_rule():
    assert len(EXAMPLES) == 2


def test_database_names_the_schema_examples():
    for product_id, _, _, database in EXAMPLES:
        assert key_of(product_id, database).database() == database


def test_database_keys_are_the_schema_first_levels():
    rules = re.sub(r"#.*", "", SCHEMA.read_text())
    first_levels = [
        tuple(re.split(r"[=:]", word)[0].strip() for word in level.split(","))
        for level in re.findall(r"^\[([^\[]*)\[", rules, flags=re.M)
    ]
    assert first_levels == [S2_DATABASE, S1_DATABASE]


def test_database_is_the_folder_dasi_makes(tmp_path):
    from pydasi import Dasi

    root = tmp_path / "root"
    root.mkdir()
    config = tmp_path / "dasi.yml"
    config.write_text(f"schema: {SCHEMA}\ncatalogue: toc\nstore: file\nspaces:\n  - roots:\n      - path: {root}\n")
    dasi = Dasi(str(config))
    keys = []
    for product_id, asset_name, mediatype, database in EXAMPLES:
        key = key_of(product_id, database, asset_name)
        key["mediatype"] = mediatype.replace("/", "_")
        dasi.archive(key, b"x")
        keys.append(key)
    dasi.flush()
    reader = Dasi(str(config))
    assert [[bytes(r.data) for r in reader.retrieve(key.to_dasi_query())] for key in keys] == [[b"x"], [b"x"]]
    assert sorted(path.name for path in root.iterdir()) == sorted(database for *_, database in EXAMPLES)


def test_a_sentinel_2_database_holds_one_tile_for_one_month():
    def database(product_id):
        return CopernicusKey.from_product_id("CDSE", product_id).database()

    first = database("S2A_MSIL2A_20250322T103741_N0511_R008_T32ULB_20250322T161215")
    assert database("S2A_MSIL2A_20250330T103741_N0511_R008_T32ULB_20250330T161215") == first
    assert database("S2A_MSIL2A_20250401T103741_N0511_R008_T32ULB_20250401T161215") != first
    assert database("S2A_MSIL2A_20250322T103741_N0511_R008_T32ULC_20250322T161215") != first
    assert database("S2B_MSIL2A_20250322T103741_N0511_R008_T32ULB_20250322T161215") != first
