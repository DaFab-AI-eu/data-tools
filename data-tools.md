# DaFab Data Tools

## Introduction

DaFab Data Tools provides search, ingestion, archival, retrieval, and storage lifecycle operations for Copernicus Earth observation products. It connects STAC-compatible catalogues and object storage to DASI while exposing both a reusable Python package (`pydafab`) and command-line tools for automated workflows.

This deliverable describes the architectural design, implemented workflows, and key capabilities of the repository.

## 1. Architecture

The command-line tools expose search, ingest, stage, and retention workflows, while the `pydafab` package provides the reusable Copernicus, key-mapping, and DASI integration logic:

```text
Workflow or Operator
    └─→ Copernicus CLI Tools
            ├─→ search.py     → STAC Catalogue
            ├─→ ingest.py     → PyDaFab → STAC/S3 → DASI
            ├─→ stage.py      → PyDaFab → DASI → Filesystem
            └─→ retention.py  → DASI Storage
```

### 1.1 Core Components

The implementation comprises:

- **`CopernicusIngestor`**: Searches the Copernicus STAC catalogue and retrieves product metadata and assets
- **`PlanetaryComputerIngestor`**: Searches the Microsoft Planetary Computer STAC catalogue for Sentinel-1 RTC products and retrieves their metadata and assets
- **`DasiProductHandler`**: Coordinates archive, list, and retrieve operations across DASI stores
- **`CopernicusKey`**: Maps Sentinel-2, Sentinel-1 and Sentinel-1 RTC product identifiers to schema-driven DASI keys
- **Command-line tools**: Provide focused search, ingest, stage, and retention operations

The base `StacIngestor` accepts a configurable STAC catalogue; each implementation downloads assets from its own storage. The Copernicus implementation uses the Copernicus Data Space catalogue and S3 EO Data endpoint. The Planetary Computer implementation signs Azure Blob Storage hrefs. Commands pick the catalogue from `--collections` through `INGESTORS`: `sentinel-2-l2a`, `sentinel-1-grd` and `sentinel-1-slc` come from Copernicus and `sentinel-1-rtc` from the Planetary Computer.

### 1.2 DASI Storage Model

Product metadata and binary assets share one DASI store, defined by `dasi.yml` and `schema`:

```text
DASI Store (one database per acquisition month, and per tile for Sentinel-2)
    └─→ Product → STAC document (reserved asset "metadata") + selected product assets
```

Sentinel product identifiers are parsed into hierarchical archive keys containing source, mission, acquisition, processing, orbit, and spatial attributes, extended with the asset name and media type. The raw STAC document is archived under the reserved asset name `metadata`, so a product's metadata and data always live in the same database. `CopernicusKey.database()` names that database: the schema's first level in lowercase, with `takedate` as its month, which is the name DASI gives its folder in the store root. Databases are keyed by acquisition month, and Sentinel-2's also by tile, so a Sentinel-2 database holds one tile's month: whole-database retention removes a few GB at a time, and writers of different tiles never share a database. Every key, including the date, is derived from the product ID. The schema types `takedate` as `YearMonth` at the database level, so FDB stores `2025-03-22` there as `202503`, and keeps the full date one level down; `YearMonth` needs FDB 5.22 or later. Queries name a whole date: `takedate=2025-03` is rejected, so list without `takedate` to see a month.

Every key carries a `collection` (`sentinel-2-l1c`, `sentinel-2-l2a`, `sentinel-1-grd`, `sentinel-1-slc` or `sentinel-1-rtc`), read from the product ID and checked against the STAC item. A derived product can keep the identity of its source: a Sentinel-1 RTC product keeps that of the GRD it was made from, so without the collection the two would share a key and overwrite each other. A DASI `list` that omits `collection` returns every collection; specify it to select one.

FDB joins the innermost key values (`asset_name:mediatype`) into an index key of at most 32 characters by default, which Sentinel-1 annotation assets exceed (e.g. `schema-calibration-iw1-vh:application_xml`). The image sets `FDB_INDEX_TYPE=BTreeIndex64` to allow 64; every process that *writes* to the store needs it. Readers do not, since each index records its own type.

The supplied configuration uses `/data/root`, but the tools remain agnostic to the orchestration and storage environment.

---

## 2. Core Workflows

### 2.1 Search Operation

Product discovery follows a four-step process:

1. **Search construction**: Collection, datetime, bounding box, cloud cover, and result limit are converted into a STAC Item Search
2. **Spatial filtering**: The bounding box is represented as a GeoJSON polygon
3. **Catalogue query**: Matching products are streamed from the Copernicus STAC API
4. **Result output**: Product identifiers are written to a JSON file

```bash
python copernicus/search.py \
  --collections=sentinel-2-l2a \
  --datetime=2025-01-21/2025-01-23 \
  --bbox=6.95,50.65,7.25,50.85 \
  --cloud_cover_max=20 \
  --output_file=/tmp/products.json
```

### 2.2 Ingest Operation

Product ingestion follows a six-step process:

1. **Product lookup**: Find the requested product ID in the STAC catalogue
2. **Metadata retrieval**: Download the raw STAC product document
3. **Key generation**: Parse the Sentinel identifier into a DASI key
4. **Metadata archive**: Store the product document as the reserved asset `metadata`
5. **Asset retrieval**: Download each requested asset from S3-compatible storage
6. **Asset archive**: Add asset name and media type to the key, store the asset data, then flush the document and assets together

```bash
python copernicus/ingest.py \
  --collections=sentinel-2-l2a \
  --product_id=S2C_MSIL2A_20250123T230911_N0511_R044_T01UBS_20250124T013809 \
  --asset_names=WVP_10m,TCI_20m
```

Existing metadata and requested assets are detected and skipped, allowing ingestion to be rerun without downloading or archiving the same records again. Missing assets are reported while other requested assets continue processing.

### 2.3 Stage Operation

Staging retrieves archived data into local files:

1. **Query generation**: Reconstruct the DASI query from the product ID
2. **Metadata retrieval**: Write the product document as `<product_id>.json`
3. **Asset resolution**: List available assets and resolve their media types
4. **Selective retrieval**: Retrieve only the requested asset names
5. **File output**: Write each asset as `<product_id>_<asset_name>.<extension>`

```bash
python copernicus/stage.py \
  --product_id=S2C_MSIL2A_20250123T230911_N0511_R044_T01UBS_20250124T013809 \
  --asset_names=WVP_10m,TCI_20m \
  --output_dir=/tmp/staged
```

Metadata retrieval is mandatory, while asset retrieval is optional and selective.

### 2.4 Retention Operation

Retention provides capacity- and usage-driven lifecycle control for the DASI store. Each FDB database under the store root holds the products acquired in one month, for Sentinel-2 in one tile, and is the unit retention removes. FDB (from DASI 0.3.3) records when each database was last read and last written: a DASI `retrieve`, as used by staging, counts as a read and archiving as a write, while a `list`, as used by ingest's duplicate checks, counts as neither. The policy is read from `retention.yml`. Every setting is optional, and so is the file: with no file or no settings, retention does nothing.

- `min_free_percent`: optional; retention acts only when free disk space is below this, and wipes until it is met again. 0 or omitted disables retention
- `min_idle_days`: optional, default 30; databases read or written within this many days are never wiped. 0 removes the floor
- `min_idle_hours`: optional; the same floor in hours, which replaces `min_idle_days` when set, for a store that fills within days
- `delete_size_gb`: optional; a run stops once this many GiB have been wiped in total. Omit for no limit
- `cap_gb`: optional; keep the store's own size under this cap instead of watching free space, for a store that shares its file system with other data. The store is measured by adding up the files under its root, and `min_free_percent` and `delete_size_gb` do not apply. Databases with no recorded access count towards the cap but are never wiped, so a store written before DASI 0.3.3 must be cleared or re-archived before it is capped
- `evict_above_percent`: default 85; with `cap_gb`, retention acts above this share of the cap
- `evict_to_percent`: default 70; with `cap_gb`, it wipes down to this share. Retention refuses to run unless `0 < evict_to_percent < evict_above_percent <= refuse_above_percent <= 100`
- `refuse_above_percent`: default 95; with `cap_gb`, retention exits 75 while the store stays above this share, so that writers can wait. With `--queue-dir`, it first wipes the databases of queued requests too, longest idle first, until the store is back below this share, since a request leaves the queue only once ingested

The workflow:

1. **Store validation**: Confirm that the store root exists
2. **Threshold check**: Report disk usage; stop when free space is already at or above `min_free_percent`. With `cap_gb`, report the store's size instead, and stop when it is at or below `evict_above_percent` of the cap
3. **Access scan**: Read each database's last read and write times with `fdb-last-access --all --json`
4. **Selection**: Drop databases accessed within `min_idle_days` (or `min_idle_hours`) and databases with no recorded access, then choose the least recently used (the later of last read and last write), sizing each with `fdb-stats`, until the free-space target is met or `delete_size_gb` is reached, whichever comes first. With `cap_gb`, each is sized by adding up its files, and selection stops once the store is at `evict_to_percent` of the cap
5. **Dry-run inspection**: Report each selected database, its size, its idle time and the projected free space without modifying anything. With `cap_gb`, also report what earlier runs left in `.trash`, which a real run deletes first
6. **Confirmed deletion**: Wipe the selected databases through DASI only when `--do-it=true` is supplied. With `cap_gb`, each leaves the store in one rename into `.trash` in the store root, which FDB does not read as a database, and is deleted there, so a new reader or a stopped run finds it whole or gone; a run first deletes what earlier runs left in `.trash`, which counts towards the store until then

```bash
# Dry run
python copernicus/retention.py --root=/data/root --config=copernicus/ingest/retention.yml

# Apply the policy
python copernicus/retention.py --root=/data/root --config=copernicus/ingest/retention.yml --do-it=true

# Legacy full wipe of the store root (ignores the policy)
python copernicus/retention.py --root=/data/root --clear-all --do-it=true
```

`--dasi-config` (default `/tools/copernicus/ingest/dasi.yml`) names the DASI configuration of the store. With `cap_gb`, `--queue-dir` names the folder of the ingestion queue, which must exist: one `<product ID>.json` per queued request, and the writers' locks. Retention then runs beside ingestion and staging: it passes over a database that is locked or that a queued request names, and wipes one only after taking its lock and reading its last use and the queue again. This holds only if the writers keep to the same rules:

- A writer locks the database it will write by making the folder `<CopernicusKey.database()>.database.lock` in the queue's folder with one `mkdir`, before its duplicate checks, and removes it only after closing its DASI handle following the flush. If the folder exists, the database is locked: the writer waits and tries again
- A request leaves the queue only after its flush
- Readers take no lock. A read that starts after a wipe finds the database whole or not at all; a read already under way can fail and should be retried
- A lock outlives a process killed outright (`SIGKILL`, a lost node) and keeps its database from being wiped or written until it is removed by hand. On `SIGTERM`, retention releases the locks it holds

Exit codes:

| Code | Meaning |
|---|---|
| 0 | Success. Either there was already enough free space, or retention wiped enough to reach `min_free_percent`, or it wiped as much as `delete_size_gb` allows in one run |
| 1 | Retention could not run: the store root or a config file is missing, the cap settings are invalid, `--queue-dir` is missing or given without `cap_gb`, or FDB or DASI reported an error |
| 2 | Invalid command-line arguments |
| 3 | Retention cannot free enough space: every database idle for `min_idle_days` has been wiped (or, in a dry run, would be) and free space is still below `min_free_percent`, or, with `cap_gb`, the store is still above `evict_to_percent` of its cap |
| 75 | With `cap_gb`: the store stays above `refuse_above_percent` of its cap, so writes should wait |

#### Operational Considerations

Without `--queue-dir`, retention is designed to run as a **blocking scheduled task**, a maintenance window with no ingest or stage activity, because the access times are read before the wipes and a read in between would not be seen. With `--queue-dir` it can run beside ingestion and staging, since it reads a database's last use again under that database's lock. FDB only allows a database's owner to wipe it, so retention must run as the same user as ingest. With `cap_gb`, the rename needs write access to the store root and to the database's folder instead, which the ingest user has. FDB updates a timestamp at most once an hour within one process (`FDB_ACCESS_TIMESTAMP_GRANULARITY`), which is immaterial at the scale of `min_idle_days`. In hours it is not: a process that lives longer than an hour records its reads of a database at most hourly, so keep `min_idle_hours` above 1 or lower the granularity.

---

## 3. Key Features and Capabilities

| Capability | Implementation |
|------------|----------------|
| **Catalogue Search** | Collection, datetime, bounding box, cloud cover, and result limits |
| **Product Lookup** | Exact STAC product ID with optional collection restriction |
| **Product Archive** | Raw STAC documents and selected assets in one DASI store, keyed by acquisition month, and Sentinel-2's also by tile |
| **Duplicate Handling** | Existing products and requested assets are skipped |
| **Data Staging** | Metadata and selected assets written to local files |
| **Sentinel Support** | Sentinel-2 and Sentinel-1 GRD/SLC from Copernicus; Sentinel-1 radiometrically terrain corrected (RTC) from the Planetary Computer |
| **Storage Lifecycle** | Capacity-driven retention of the least recently used databases, or explicit full-store clearing, with dry-run inspection |
| **Integration Model** | Python API and command-line tools for automated workflows |

---

## 4. Conclusion

DaFab Data Tools provides a focused bridge between Copernicus catalogue and object-storage services and schema-driven DASI archives. Its layered architecture supports product discovery, selective ingestion, efficient staging, and explicit storage lifecycle control through both reusable Python interfaces and workflow-friendly commands.

The implementation supports Sentinel-1 and Sentinel-2 data without coupling the tools to a particular orchestration or storage deployment.

**Status:** Core search, ingestion, staging, and retention workflows implemented

**Availability:** `copernicus/` commands and the `pydafab` Python package
