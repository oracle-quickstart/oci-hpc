#!/usr/bin/env python3
"""
MySQL adapter for Slurm monitoring controller exporters.

Ansible owns database, user, grant, table, and index creation. This adapter only
connects to the provisioned MySQL schema and provides query helpers.

Environment Variables:
    SLURM_DB_HOST       - MySQL host (required)
    SLURM_DB_PORT       - MySQL port (default: 3306)
    SLURM_DB_USER       - MySQL user (default: slurm_exporter)
    SLURM_DB_PASSWORD   - MySQL password (required)
    SLURM_DB_NAME       - MySQL database name (default: slurm_jobs)
"""

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class MySQLAdapter:
    """MySQL adapter with reconnect handling."""

    def __init__(self, host: str, port: int, user: str, password: str, database: str):
        self.config = {
            "host": host,
            "port": port,
            "user": user,
            "password": password,
            "database": database,
            "autocommit": True,
            "charset": "utf8mb4",
            "connection_timeout": 10,
        }
        self.conn = None
        self._mysql_connector = None

    def connect(self) -> "MySQLAdapter":
        """Connect to an Ansible-provisioned MySQL database."""
        try:
            import mysql.connector
        except ImportError as exc:
            raise ImportError(
                "mysql-connector-python required. Install: pip install mysql-connector-python"
            ) from exc

        self.close()
        self._mysql_connector = mysql.connector
        self.conn = mysql.connector.connect(**self.config)
        logger.info(
            "Connected to MySQL database: %s:%s/%s",
            self.config["host"],
            self.config["port"],
            self.config["database"],
        )
        return self

    def _ensure_connected(self) -> None:
        """Reconnect if the MySQL connection has been lost."""
        if self._mysql_connector is None:
            self.connect()
            return
        if self.conn is None or not self.conn.is_connected():
            logger.debug("Opening MySQL connection for database work")
            self.conn = self._mysql_connector.connect(**self.config)
            logger.debug("MySQL connection opened")

    def execute(self, query: str, params: Optional[Tuple] = None) -> Any:
        """Execute a query and return the cursor."""
        self._ensure_connected()
        cursor = self.conn.cursor(dictionary=True)
        try:
            cursor.execute(query, params or ())
        except Exception:
            cursor.close()
            raise
        return cursor

    def executemany(self, query: str, params_list: List[Tuple]) -> Any:
        """Execute a query with multiple parameter sets."""
        self._ensure_connected()
        cursor = self.conn.cursor(dictionary=True)
        try:
            cursor.executemany(query, params_list)
        except Exception:
            cursor.close()
            raise
        return cursor

    def fetchall(self, query: str, params: Optional[Tuple] = None) -> List[Dict]:
        """Execute a query and return all rows as dictionaries."""
        self._ensure_connected()
        cursor = self.conn.cursor(dictionary=True)
        try:
            cursor.execute(query, params or ())
            return cursor.fetchall()
        finally:
            cursor.close()

    def fetchone(self, query: str, params: Optional[Tuple] = None) -> Optional[Dict]:
        """Execute a query and return one row as a dictionary."""
        self._ensure_connected()
        cursor = self.conn.cursor(dictionary=True, buffered=True)
        try:
            cursor.execute(query, params or ())
            return cursor.fetchone()
        finally:
            cursor.close()

    def validate_schema(self) -> None:
        """Fail fast if Ansible did not provision the expected tables."""
        rows = self.fetchall(
            """
            SELECT TABLE_NAME AS table_name
            FROM information_schema.tables
            WHERE table_schema = %s
              AND table_name IN ('jobs', 'job_utilization', 'job_accounting_history', 'job_queue')
            """,
            (self.config["database"],),
        )
        found_tables = {row["table_name"] for row in rows}
        missing_tables = {"jobs", "job_utilization", "job_accounting_history", "job_queue"} - found_tables
        if missing_tables:
            missing = ", ".join(sorted(missing_tables))
            raise RuntimeError(
                f"Slurm monitoring database schema is missing table(s): {missing}. "
                "Run the Slurm monitoring database Ansible tasks before starting exporters."
            )

        rows = self.fetchall("""
            SELECT COLUMN_NAME AS column_name FROM information_schema.columns
            WHERE table_schema=%s AND table_name='jobs'
              AND column_name IN ('display_id', 'accounting_id', 'aggregated_sample_id', 'report_time')
        """, (self.config["database"],))
        if len(rows) != 4:
            raise RuntimeError("Required job columns are missing; run the Slurm monitoring database tasks before starting the exporter")

        columns = self.fetchall("""
            SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name,
                   COLUMN_TYPE AS column_type, IS_NULLABLE AS is_nullable
            FROM information_schema.columns WHERE table_schema=%s
              AND ((table_name='jobs' AND column_name='accounting_id')
                OR (table_name='job_accounting_history'
                    AND column_name IN ('accounting_id','display_id','job_id','raw_job_id','user','account')))
        """, (self.config["database"],))
        metadata = {(row['table_name'], row['column_name']): row for row in columns}
        for table in ('jobs', 'job_accounting_history'):
            column = metadata.get((table, 'accounting_id'), {})
            column_type = column.get('column_type', '').lower()
            if not column_type.startswith('bigint') or 'unsigned' not in column_type:
                raise RuntimeError(f"{table}.accounting_id must be BIGINT UNSIGNED; run the Slurm monitoring database tasks")
        for name in ('display_id', 'job_id', 'raw_job_id', 'user', 'account'):
            if ('job_accounting_history', name) not in metadata:
                raise RuntimeError(f"job_accounting_history.{name} is missing; run the Slurm monitoring database tasks")
        for name, nullable in (('display_id', 'NO'), ('job_id', 'YES'), ('raw_job_id', 'NO')):
            if metadata[('job_accounting_history', name)]['is_nullable'] != nullable:
                raise RuntimeError(f"job_accounting_history.{name} has incompatible nullability; run the Slurm monitoring database tasks")
        primary_key = self.fetchall("""
            SELECT COLUMN_NAME AS column_name FROM information_schema.statistics
            WHERE table_schema=%s AND table_name='job_accounting_history'
              AND index_name='PRIMARY' ORDER BY seq_in_index
        """, (self.config["database"],))
        if [row['column_name'] for row in primary_key] != ['accounting_id', 'display_id']:
            raise RuntimeError("job_accounting_history requires PRIMARY KEY (accounting_id, display_id); run the Slurm monitoring database tasks")

    def close(self) -> None:
        """Close the database connection."""
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None
            logger.debug("MySQL connection closed")


def get_adapter(config: Optional[Dict] = None) -> MySQLAdapter:
    """Return a MySQL adapter configured from explicit values or environment."""
    if config is None:
        config = {}

    host = config.get("host") or os.environ.get("SLURM_DB_HOST")
    password = config.get("password") or os.environ.get("SLURM_DB_PASSWORD")

    if not host:
        raise ValueError("SLURM_DB_HOST environment variable is required")
    if not password:
        raise ValueError("SLURM_DB_PASSWORD environment variable is required")

    return MySQLAdapter(
        host=host,
        port=int(config.get("port") or os.environ.get("SLURM_DB_PORT", 3306)),
        user=config.get("user") or os.environ.get("SLURM_DB_USER", "slurm_exporter"),
        password=password,
        database=config.get("database") or os.environ.get("SLURM_DB_NAME", "slurm_jobs"),
    )
