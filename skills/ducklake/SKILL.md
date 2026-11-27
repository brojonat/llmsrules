---
name: ducklake
description: Work with DuckLake, an open lakehouse format built on DuckDB. Use when creating or querying DuckLake tables, managing snapshots, time travel, schema evolution, partitioning, or lakehouse maintenance operations.
---

# DuckLake

DuckLake is an open lakehouse format with a SQL catalog database (PostgreSQL, DuckDB, SQLite) and Parquet data files on any storage backend (local, S3, R2, GCS, Azure).

Every mutation creates an immutable **snapshot**, enabling time travel, change feeds, and conflict resolution.

## Installation & Connection

```sql
INSTALL ducklake;
LOAD ducklake;

-- Local DuckDB catalog + local files
ATTACH 'ducklake:metadata.ducklake' AS my_lake;

-- PostgreSQL catalog + S3 storage
ATTACH 'ducklake:postgres:dbname=ducklake host=myhost' AS my_lake
    (DATA_PATH 's3://my-bucket/data/');

-- Read-only / at specific snapshot
ATTACH 'ducklake:metadata.ducklake' AS my_lake (READ_ONLY);
ATTACH 'ducklake:metadata.ducklake' AS my_lake (SNAPSHOT_VERSION 3);
ATTACH 'ducklake:metadata.ducklake' AS my_lake (SNAPSHOT_TIME '2025-05-26 00:00:00');
```

## Core Operations

```sql
-- DDL
CREATE SCHEMA my_schema;
CREATE TABLE my_schema.tbl (id INTEGER NOT NULL, name VARCHAR, ts TIMESTAMP);

-- DML
INSERT INTO tbl VALUES (1, 'alice', now());
UPDATE tbl SET name = 'bob' WHERE id = 1;
DELETE FROM tbl WHERE id = 1;

-- Upsert via MERGE INTO (no primary keys in DuckLake)
MERGE INTO target USING source
    ON target.id = source.id
    WHEN MATCHED THEN UPDATE SET name = source.name
    WHEN NOT MATCHED THEN INSERT VALUES (source.id, source.name);
```

## Schema Evolution

All changes are metadata-only (no file rewrites):

```sql
ALTER TABLE tbl ADD COLUMN new_col INTEGER;
ALTER TABLE tbl ADD COLUMN new_col VARCHAR DEFAULT 'hello';
ALTER TABLE tbl DROP COLUMN old_col;
ALTER TABLE tbl RENAME old_col TO new_name;
ALTER TABLE tbl ALTER col SET TYPE BIGINT;  -- lossless promotions only
```

Valid type promotions: int8->int16/32/64, int16->int32/64, int32->int64, float32->float64.

## Snapshots & Time Travel

```sql
-- List / inspect snapshots
SELECT * FROM my_lake.snapshots();
FROM my_lake.current_snapshot();

-- Add metadata to a snapshot
BEGIN;
INSERT INTO tbl VALUES (1, 'data');
CALL my_lake.set_commit_message('author', 'Description', extra_info => '{"key": "value"}');
COMMIT;

-- Time travel
SELECT * FROM tbl AT (VERSION => 3);
SELECT * FROM tbl AT (TIMESTAMP => now() - INTERVAL '1 week');

-- Change feed between snapshots
FROM my_lake.table_changes('tbl', 2, 5);
FROM my_lake.table_changes('tbl', now() - INTERVAL '1 week', now());
```

## Partitioning

```sql
ALTER TABLE tbl SET PARTITIONED BY (region);
ALTER TABLE tbl SET PARTITIONED BY (year(ts), month(ts));
ALTER TABLE tbl RESET PARTITIONED BY;
```

Functions: `identity`, `year()`, `month()`, `day()`, `hour()`. Only affects new data.

## Maintenance

```sql
-- All-in-one
CHECKPOINT;

-- Individual operations
CALL ducklake_merge_adjacent_files('my_lake');
CALL ducklake_expire_snapshots('my_lake', older_than => now() - INTERVAL '1 week');
CALL ducklake_cleanup_old_files('my_lake', older_than => now() - INTERVAL '1 week');
CALL ducklake_delete_orphaned_files('my_lake', older_than => now() - INTERVAL '1 week');
CALL ducklake_rewrite_data_files('my_lake', 'tbl', delete_threshold => 0.5);
```

## Configuration

```sql
-- Persistent settings (stored in catalog)
CALL my_lake.set_option('parquet_compression', 'zstd');
CALL my_lake.set_option('target_file_size', '256MB', table_name => 'big_table');
```

Key settings: `parquet_compression` (snappy/zstd/gzip), `target_file_size` (512MB), `data_inlining_row_limit`, `encrypted` (false), `require_commit_message` (false).

Small writes are **inlined into the catalog database by default** (verified on DuckDB 1.5.5: a 2-row insert writes no Parquet file). They stay there until `ducklake_flush_inlined_data` runs. See the next section for why that matters.

## Remote Catalogs: Every Metadata Read Is Network Egress

With a local DuckDB-file catalog, metadata is effectively free. With a managed Postgres catalog (PlanetScale, RDS, Neon, ...), it is bytes over the wire, and providers bill egress. Code that was fine locally can cost a lot in production, and nothing errors to tell you.

**Why reads are bigger than they look.** DuckDB's postgres extension reads catalog tables with `COPY (SELECT ... WHERE ctid BETWEEN ...)` and does most joins and filters on the client. A query that joins `__ducklake_metadata_<alias>.ducklake_file_column_stats` to find one max timestamp pulls the **whole table** (one row per file per column) every time. Reading inlined rows does the same: a `WHERE batch_id = ?` lookup against a ledger table pulls every inlined row. Postgres-side `seq_tup_read` in `pg_stat_user_tables` shows this.

Measured on a real lake (23k files, Postgres catalog):

| read | bytes |
| --- | --- |
| `ducklake_file_column_stats` (3 cols) | 12.3 MB |
| `ducklake_table_column_stats` (same max timestamps) | 4 KB |
| 45k inlined rows of a small ledger table | 2.9 MB |

A once-a-minute status report plus a per-file ledger check came to roughly 24 GB a day of catalog egress.

Rules:

- **Prefer table-level metadata.** `ducklake_table_column_stats` has per-table min/max; don't aggregate `ducklake_file_column_stats` yourself. Note `ducklake_table_stats.record_count` is cumulative inserts and ignores deletes.
- **Batch lookups.** One `list_contains(?, id)` query per load, never one query per file or batch.
- **Poll rarely.** Status and report loops pay for full metadata reads every run. Pick the slowest cadence the consumer tolerates.
- **Back off on failure.** A failing load retried every poll repeats every metadata read in the loop. One malformed row did this for a week and was the bulk of a PlanetScale bill. Use a fixed retry delay (minutes) per table.
- **Flush inlined data in maintenance.** `CALL ducklake_flush_inlined_data('lake')` moves inlined rows to Parquet. Object-store reads are cheap (R2 egress is free); catalog reads are not.
- **Don't write rows that didn't change.** An unconditional `MERGE ... WHEN MATCHED THEN UPDATE` on a dimension that gets re-sent periodically rewrites every row each time: one table reached 20k files of ~143 rows. Guard the update:
  ```sql
  WHEN MATCHED AND (t.a IS DISTINCT FROM s.a OR t.b IS DISTINCT FROM s.b) THEN UPDATE SET ...
  ```
- **Lower the rewrite threshold for upserted tables.** `merge_adjacent_files` skips files with deletes, and `rewrite_data_files` at its default threshold (0.95) only rewrites nearly-dead files. Partially superseded files pile up, and every MERGE scans all of them: one 771-row upsert took 11 minutes. Use `delete_threshold => 0.1` (or similar) before `merge_adjacent_files`.
- **Read timestamps as text when the source may send `""`.** With explicit `columns=` in `read_json`, an empty string in a TIMESTAMP column fails the whole read. Read as VARCHAR and `CAST(NULLIF(col, '') AS TIMESTAMP)`. If one load covers many batch files, one bad row blocks all of them.

To find what is pulling data, sample `pg_stat_activity` for active `COPY` statements, and measure a candidate read with `psql -c "\copy (SELECT ...) to stdout binary" | wc -c`.

## Key Differences from Plain DuckDB

- No indexes, primary keys, foreign keys, unique constraints, or check constraints
- `MERGE INTO` instead of `INSERT ... ON CONFLICT`
- Every transaction creates a snapshot
- Schema changes are metadata-only
- Deletes use merge-on-read (delete files, not in-place mutation)
- Updates = DELETE + INSERT in one transaction
- Only `NOT NULL` constraint is supported
