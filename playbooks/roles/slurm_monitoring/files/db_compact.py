#!/usr/bin/env python3
"""
Retain and optimize Slurm monitoring MySQL data.

Ansible provisions the monitoring database schema. This script only deletes old
rows and optionally runs MySQL table maintenance.
"""

import argparse
import logging
import sys
from datetime import datetime, timedelta
from typing import Dict

from db_adapter_controller import get_adapter

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("db_compact")

# Retain active/requeued rows even if an older deployment left a stale end time.
ENDED_JOBS_PREDICATE = """end_time < %s AND state IN
    ('BOOT_FAIL', 'CANCELLED', 'COMPLETED', 'DEADLINE', 'FAILED', 'NODE_FAIL',
     'OUT_OF_MEMORY', 'PREEMPTED', 'REVOKED', 'TIMEOUT')"""


def get_db_size(db) -> int:
    """Return database size in bytes from information_schema."""
    try:
        row = db.fetchone(
            """
            SELECT SUM(data_length + index_length) AS size
            FROM information_schema.tables
            WHERE table_schema = %s
            """,
            (db.config["database"],),
        )
        return int(row["size"]) if row and row["size"] else 0
    except Exception as exc:
        logger.warning("Failed to read database size: %s", exc)
        return 0


def format_size(bytes_size: int) -> str:
    """Format bytes as a human-readable string."""
    for unit in ["B", "KB", "MB", "GB"]:
        if bytes_size < 1024:
            return f"{bytes_size:.2f} {unit}"
        bytes_size /= 1024
    return f"{bytes_size:.2f} TB"


def get_table_counts(db) -> Dict[str, int]:
    """Return row counts for monitoring tables."""
    counts = {}
    for table in ["jobs", "job_utilization"]:
        try:
            row = db.fetchone(f"SELECT COUNT(*) AS cnt FROM {table}")
            counts[table] = row["cnt"] if row else 0
        except Exception as exc:
            logger.warning("Failed to count table %s: %s", table, exc)
            counts[table] = 0
    return counts


def delete_in_batches(db, query: str, params: tuple, total: int, verbose: bool) -> int:
    """Delete rows in batches to avoid long MySQL locks."""
    deleted = 0
    batch_size = 10000
    while deleted < total:
        cursor = db.execute(query, (*params, batch_size))
        try:
            rowcount = cursor.rowcount
        finally:
            cursor.close()
        if rowcount <= 0:
            break
        deleted += rowcount
        if verbose:
            logger.info("Deleted %s/%s rows", min(deleted, total), total)
    return deleted


def run_table_maintenance(db, operation: str) -> None:
    """Consume maintenance results and report server-side failures."""
    for table in ("jobs", "job_utilization", "job_accounting_history"):
        for row in db.fetchall(f"{operation} TABLE {table}"):
            fields = {key.lower(): value for key, value in row.items()}
            if str(fields.get("msg_type", "")).lower() == "error":
                raise RuntimeError(f"{table}: {fields.get('msg_text', 'maintenance failed')}")


def nonnegative_days(value: str) -> int:
    """Accept zero or a positive number of retention days."""
    try:
        days = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("retention days must be a non-negative integer") from exc
    if days < 0:
        raise argparse.ArgumentTypeError("retention days must be a non-negative integer")
    return days


def compact_database(
    retention_days: int = 90,
    retention_util_days: int = 30,
    dry_run: bool = False,
    optimize: bool = False,
    analyze: bool = False,
    verbose: bool = False,
) -> Dict:
    """Delete old monitoring rows and optionally optimize/analyze MySQL tables."""
    if retention_days < 0 or retention_util_days < 0:
        raise ValueError("retention days must be non-negative")
    results = {
        "jobs_deleted": 0,
        "accounting_history_deleted": 0,
        "utilization_deleted": 0,
        "initial_size": 0,
        "final_size": 0,
        "space_reclaimed": 0,
        "dry_run": dry_run,
        "errors": [],
    }

    db = None
    try:
        try:
            db = get_adapter().connect()
            db.validate_schema()
        except Exception as exc:
            results["errors"].append(f"Failed to connect to database: {exc}")
            return results

        jobs_cutoff = (datetime.now() - timedelta(days=retention_days)).strftime("%Y-%m-%d %H:%M:%S")
        util_cutoff = (datetime.now() - timedelta(days=retention_util_days)).strftime("%Y-%m-%d %H:%M:%S")

        if verbose:
            logger.info("Jobs retention: %s days, cutoff %s", retention_days, jobs_cutoff)
            logger.info("Utilization retention: %s days, cutoff %s", retention_util_days, util_cutoff)

        results["initial_size"] = get_db_size(db)
        counts = get_table_counts(db)
        logger.info(
            "Initial database size: %s; jobs=%s, job_utilization=%s",
            format_size(results["initial_size"]),
            counts["jobs"],
            counts["job_utilization"],
        )

        try:
            row = db.fetchone(
                f"SELECT COUNT(*) AS cnt FROM jobs WHERE {ENDED_JOBS_PREDICATE}",
                (jobs_cutoff,),
            )
            jobs_count = row["cnt"] if row else 0
        except Exception as exc:
            jobs_count = 0
            results["errors"].append(f"Failed to count jobs: {exc}")

        try:
            row = db.fetchone(
                "SELECT COUNT(*) AS cnt FROM job_utilization WHERE timestamp < %s",
                (util_cutoff,),
            )
            util_count = row["cnt"] if row else 0
        except Exception as exc:
            util_count = 0
            results["errors"].append(f"Failed to count utilization records: {exc}")

        try:
            row = db.fetchone(
                "SELECT COUNT(*) AS cnt FROM job_accounting_history WHERE end_time < %s",
                (jobs_cutoff,),
            )
            history_count = row["cnt"] if row else 0
        except Exception as exc:
            history_count = 0
            results["errors"].append(f"Failed to count accounting history: {exc}")

        logger.info("Accounting history rows to delete: %s", history_count)
        logger.info("Jobs to delete: %s", jobs_count)
        logger.info("Utilization rows to delete: %s", util_count)

        if dry_run:
            logger.info("Dry run complete; no rows deleted")
            return results

        if util_count > 0:
            try:
                results["utilization_deleted"] = delete_in_batches(
                    db,
                    """
                    DELETE FROM job_utilization
                    WHERE timestamp < %s
                    LIMIT %s
                    """,
                    (util_cutoff,),
                    util_count,
                    verbose,
                )
            except Exception as exc:
                results["errors"].append(f"Failed to delete utilization records: {exc}")
                logger.error("Failed to delete utilization records: %s", exc)

        if history_count > 0:
            try:
                results["accounting_history_deleted"] = delete_in_batches(
                    db,
                    "DELETE FROM job_accounting_history WHERE end_time < %s LIMIT %s",
                    (jobs_cutoff,),
                    history_count,
                    verbose,
                )
            except Exception as exc:
                results["errors"].append(f"Failed to delete accounting history: {exc}")
                logger.error("Failed to delete accounting history: %s", exc)

        if jobs_count > 0:
            try:
                results["jobs_deleted"] = delete_in_batches(
                    db,
                    f"DELETE FROM jobs WHERE {ENDED_JOBS_PREDICATE} LIMIT %s",
                    (jobs_cutoff,),
                    jobs_count,
                    verbose,
                )
            except Exception as exc:
                results["errors"].append(f"Failed to delete jobs: {exc}")
                logger.error("Failed to delete jobs: %s", exc)

        if analyze:
            try:
                run_table_maintenance(db, "ANALYZE")
            except Exception as exc:
                results["errors"].append(f"Failed to analyze tables: {exc}")
                logger.warning("Failed to analyze tables: %s", exc)

        if optimize:
            try:
                run_table_maintenance(db, "OPTIMIZE")
            except Exception as exc:
                results["errors"].append(f"Failed to optimize tables: {exc}")
                logger.warning("Failed to optimize tables: %s", exc)

        results["final_size"] = get_db_size(db)
        results["space_reclaimed"] = results["initial_size"] - results["final_size"]
        logger.info("Final database size: %s", format_size(results["final_size"]))
        if results["space_reclaimed"] > 0:
            logger.info("Space reclaimed: %s", format_size(results["space_reclaimed"]))

        if verbose:
            counts = get_table_counts(db)
            logger.info("Final counts: jobs=%s, job_utilization=%s", counts["jobs"], counts["job_utilization"])

        return results
    finally:
        if db is not None:
            db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Retain and optimize Slurm monitoring MySQL data")
    parser.add_argument("--retention-days", type=nonnegative_days, default=90, help="Keep jobs for N days (zero permits deletion before now)")
    parser.add_argument("--retention-util-days", type=nonnegative_days, default=30, help="Keep utilization samples for N days (zero permits deletion before now)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be deleted")
    parser.add_argument("--optimize", action="store_true", help="Request OPTIMIZE TABLE (requires --allow-table-rebuild)")
    parser.add_argument("--allow-table-rebuild", action="store_true", help="Explicitly permit the table rebuild requested by --optimize")
    parser.add_argument("--analyze", action="store_true", help="Run ANALYZE TABLE after deletion")
    parser.add_argument("--verbose", "-v", action="store_true", help="Print detailed progress")
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging level",
    )
    args = parser.parse_args()

    logging.getLogger().setLevel(getattr(logging, args.log_level))
    if args.optimize and not args.allow_table_rebuild:
        parser.error("--optimize rebuilds tables; pass --allow-table-rebuild to permit it")
    results = compact_database(
        retention_days=args.retention_days,
        retention_util_days=args.retention_util_days,
        dry_run=args.dry_run,
        optimize=args.optimize,
        analyze=args.analyze,
        verbose=args.verbose,
    )

    if results["errors"]:
        for error in results["errors"]:
            logger.warning(error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
