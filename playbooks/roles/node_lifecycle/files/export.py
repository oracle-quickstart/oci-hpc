"""Export the dashboard's canonical query; never independently derive lifetimes."""
import argparse
import hashlib
import json
import logging
import time
from pathlib import Path

import pymysql

LOG = logging.getLogger("node-lifecycle-export")
FIELDS = {
    "Deployment ID": "deployment_id", "Cluster": "cluster_name",
    "Serial number": "serial", "Source": "record_source", "State": "state",
    "Start date": "started_at", "Terminated date": "terminated_at",
    "Start date basis": "start_basis", "Termination date basis": "termination_basis",
    "Up days": "up_days", "Down days": "down_days",
}


def connect(settings):
    options = dict(settings)
    if options.get("ssl_ca"):
        options.update(ssl_verify_cert=True, ssl_verify_identity=True)
    options.update(cursorclass=pymysql.cursors.DictCursor, autocommit=False,
                   charset="utf8mb4", connect_timeout=15, read_timeout=120,
                   write_timeout=120)
    conn = pymysql.connect(**options)
    with conn.cursor() as cur:
        cur.execute("SET time_zone = '+00:00'")
    return conn


def render_query(sql, clusters, observed_at):
    # PyMySQL interpolation uses percent-formatting, including inside date literals.
    query = sql.replace("%", "%%")
    query = query.replace("${cluster:sqlstring}", ",".join(["%s"] * len(clusters)) or "NULL")
    query = query.replace("${serial:sqlstring}", "%s")
    query = query.replace("${history:sqlstring}", "%s")
    query = query.replace("$__from", "0").replace("$__to", str(observed_at))
    if "${" in query or "$__" in query:
        raise ValueError("Unsupported dashboard variable in canonical query")
    # serial occurs twice in the canonical WHERE clause.
    return query, tuple(clusters) * 2 + ("", "", "all")


def read_snapshot(conn, sql):
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            cur.execute("SELECT CAST(UNIX_TIMESTAMP(UTC_TIMESTAMP()) * 1000 AS UNSIGNED) AS observed_at")
            observed_at = int(cur.fetchone()["observed_at"])
            cur.execute("""
                SELECT DISTINCT COALESCE(NULLIF(TRIM(cluster_name), ''), '(unknown)') AS cluster_name
                FROM nodes WHERE role = 'compute'
                UNION
                SELECT DISTINCT COALESCE(NULLIF(TRIM(cluster_name), ''), '(unknown)') AS cluster_name
                FROM terminated_nodes WHERE role = 'compute'
            """)
            clusters = sorted(row["cluster_name"] for row in cur.fetchall())
            query, params = render_query(sql, clusters, observed_at)
            cur.execute(query, params)
            lifecycle = cur.fetchall()
            if cur.description and {col[0] for col in cur.description} != set(FIELDS):
                raise ValueError("Canonical query columns do not match exporter schema")
        return observed_at, lifecycle
    finally:
        # End the read-only snapshot even if querying or validating rows fails.
        conn.rollback()


def upsert(cur, table, rows, keys):
    if not rows:
        return
    columns = list(rows[0])
    statement = ("INSERT INTO " + table + " (" + ",".join(columns) + ") VALUES ("
                 + ",".join(["%s"] * len(columns)) + ") ON DUPLICATE KEY UPDATE "
                 + ",".join(c + "=VALUES(" + c + ")" for c in columns if c not in keys))
    cur.executemany(statement, [tuple(row[c] for c in columns) for row in rows])


def write_snapshot(conn, source_id, query_hash, snapshot):
    observed_at, lifecycle = snapshot
    lock_name = "node-lifecycle:" + hashlib.sha256(source_id.encode()).hexdigest()[:40]
    with conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, 0) AS acquired", (lock_name,))
        if cur.fetchone()["acquired"] != 1:
            raise RuntimeError("Another export for this source is active")
        try:
            conn.begin()
            cur.execute("SELECT observed_at FROM node_lifecycle_exports WHERE source_id=%s FOR UPDATE", (source_id,))
            previous = cur.fetchone()
            if previous and previous["observed_at"] > observed_at:
                raise RuntimeError("Refusing to replace a newer snapshot")
            rows = []
            for record in lifecycle:
                row = {field: record[label] for label, field in FIELDS.items()}
                row.update(source_id=source_id, observed_at=observed_at, query_hash=query_hash)
                rows.append(row)
            upsert(cur, "node_lifecycle", rows, {"source_id", "deployment_id"})
            upsert(cur, "node_lifecycle_exports", [{
                "source_id": source_id, "observed_at": observed_at,
                "uploaded_at": int(time.time() * 1000), "row_count": len(rows),
                "query_hash": query_hash,
            }], {"source_id"})
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
    return len(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--sql", required=True, help="The installed node-lifecycle.sql used by Grafana")
    parser.add_argument("--dry-run", action="store_true", help="Read local rows only; do not connect to managed MySQL")
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    source_id = config["source_id"]
    if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128:
        raise ValueError("source_id must be a stable identifier of 1-128 characters")
    sql = Path(args.sql).read_text()
    with connect(config["source"]) as source:
        snapshot = read_snapshot(source, sql)
    if args.dry_run:
        LOG.info("Dry run: %d lifecycle rows; no destination connection", len(snapshot[1]))
        return
    with connect(config["destination"]) as destination:
        count = write_snapshot(destination, source_id, hashlib.sha256(sql.encode()).hexdigest(), snapshot)
    LOG.info("Export committed: %d lifecycle rows", count)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        main()
    except Exception as exc:  # noqa: BLE001 -- redact credential-bearing driver errors
        # Database exception messages may contain SQL/credentials. Keep journal safe.
        LOG.error("Export failed (%s); previous committed data retained", type(exc).__name__)
        raise SystemExit(1) from None
