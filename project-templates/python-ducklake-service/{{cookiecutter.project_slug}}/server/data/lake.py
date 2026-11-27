"""DuckLake connection management via Ibis."""

from contextlib import contextmanager
from functools import lru_cache
from typing import Generator

import ibis
from ibis.backends.duckdb import Backend as DuckDBBackend

from server.config import Settings, get_settings
from server.log_config import get_logger

log = get_logger(__name__)


class LakeConnection:
    """DuckLake connection wrapper with Ibis backend."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._connection: DuckDBBackend | None = None

    @property
    def catalog_type(self) -> str:
        """Detect catalog type from DSN."""
        dsn = self.settings.catalog_dsn
        # libpq format: host=... dbname=... user=... password=...
        if "dbname=" in dsn or "host=" in dsn:
            return "postgresql"
        elif dsn == ":memory:":
            return "memory"
        else:
            return "file"

    def _build_ducklake_uri(self) -> str:
        """Build DuckLake connection URI from settings."""
        if self.catalog_type == "postgresql":
            return f"ducklake:postgres:{self.settings.catalog_dsn}"
        return f"ducklake:{self.settings.catalog_dsn}"

    def _build_attach_options(self) -> str:
        """Build ATTACH options for DATA_PATH and ENCRYPTED."""
        options = []

        # DATA_PATH for S3 storage location
        data_path = f"s3://{self.settings.s3_bucket}/"
        options.append(f"DATA_PATH '{data_path}'")

        # ENCRYPTED mode - auto-generates per-file keys stored in catalog
        if self.settings.encryption_enabled:
            options.append("ENCRYPTED")
            log.info("ducklake_encryption_enabled")

        return ", ".join(options)

    def _install_extensions(self, con: DuckDBBackend) -> None:
        """Install and load required DuckDB extensions."""
        extensions = ["ducklake"]

        # PostgreSQL catalog requires postgres extension
        if self.catalog_type == "postgresql":
            extensions.append("postgres")

        for ext in extensions:
            try:
                con.raw_sql(f"INSTALL {ext}")
                con.raw_sql(f"LOAD {ext}")
                log.debug("extension_loaded", extension=ext)
            except Exception as e:
                # Extension might already be installed/loaded
                log.debug("extension_load_info", extension=ext, message=str(e))

    def _configure_storage(self, con: DuckDBBackend) -> None:
        """Configure S3 storage credentials."""
        con.raw_sql(f"SET s3_access_key_id='{self.settings.s3_access_key.get_secret_value()}'")
        con.raw_sql(f"SET s3_secret_access_key='{self.settings.s3_secret_key.get_secret_value()}'")
        con.raw_sql(f"SET s3_endpoint='{self.settings.s3_endpoint}'")
        con.raw_sql("SET s3_url_style='path'")

    def connect(self) -> DuckDBBackend:
        """Establish connection to DuckLake via DuckDB."""
        if self._connection is not None:
            return self._connection

        # Log connection info (redact password from PostgreSQL DSN)
        display_dsn = self.settings.catalog_dsn
        if self.catalog_type == "postgresql":
            import re

            display_dsn = re.sub(r"password=\S+", "password=***", display_dsn)

        log.info(
            "connecting_to_ducklake",
            catalog_type=self.catalog_type,
            catalog_dsn=display_dsn,
            s3_endpoint=self.settings.s3_endpoint,
            s3_bucket=self.settings.s3_bucket,
        )

        # Create DuckDB connection
        con = ibis.duckdb.connect()

        # Configure DuckDB settings
        con.raw_sql(f"SET memory_limit='{self.settings.duckdb_memory_limit}'")
        con.raw_sql(f"SET threads={self.settings.duckdb_threads}")

        # Configure S3 storage credentials
        self._configure_storage(con)

        # Install required extensions (ducklake, postgres if using PG catalog)
        self._install_extensions(con)

        # Attach DuckLake catalog
        ducklake_uri = self._build_ducklake_uri()
        attach_options = self._build_attach_options()
        if attach_options:
            con.raw_sql(f"ATTACH '{ducklake_uri}' AS lake ({attach_options})")
        else:
            con.raw_sql(f"ATTACH '{ducklake_uri}' AS lake")

        self._connection = con
        log.info("ducklake_connected")
        return con

    def close(self) -> None:
        """Close the connection."""
        if self._connection is not None:
            self._connection.disconnect()
            self._connection = None
            log.info("ducklake_disconnected")

    @property
    def con(self) -> DuckDBBackend:
        """Get or create connection."""
        return self.connect()

    def table(self, name: str) -> ibis.Table:
        """Get a table from the lake catalog."""
        return self.con.table(name, database="lake")


@lru_cache
def get_connection() -> LakeConnection:
    """Get cached lake connection."""
    settings = get_settings()
    return LakeConnection(settings)


@contextmanager
def lake_session() -> Generator[LakeConnection, None, None]:
    """Context manager for lake connection."""
    conn = get_connection()
    try:
        yield conn
    finally:
        pass  # Connection pooling - don't close
