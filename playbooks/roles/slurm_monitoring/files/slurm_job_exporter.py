#!/usr/bin/env python3
"""
Slurm Job Exporter with Database Storage

Collects job data from sacct and stores in database for Grafana visualization.
Supports hierarchical account structures (team/subteam/project).
Uses the Ansible-provisioned MySQL monitoring schema.

Usage:
    python slurm_job_exporter.py --interval 60

Environment:
    SLURM_DB_HOST       - MySQL host
    SLURM_DB_PORT       - MySQL port
    SLURM_DB_USER       - MySQL user
    SLURM_DB_PASSWORD   - MySQL password
    SLURM_DB_NAME       - MySQL database name

Grafana: Use the built-in MySQL datasource to query the database.
"""

import argparse
import json
import logging
import platform
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from db_adapter_controller import get_adapter

try:
    from prometheus_client import Gauge, Counter, start_http_server
    PROMETHEUS_AVAILABLE = True
except ImportError:
    PROMETHEUS_AVAILABLE = False

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('slurm_job_exporter')

UPSERT_BATCH_SIZE = 500  # rows per database round trip
QUERY_BATCH_SIZE = 500  # IDs per database lookup or update
SACCT_BATCH_SIZE = 500  # allocation IDs per sacct invocation
SLURM_NO_VALUE = 2**32 - 2
SLURM_INFINITE = 2**32 - 1
SACCT_ACTIVE_ARRAY_STATES = ['RUNNING', 'COMPLETING', 'SUSPENDED', 'RESIZING', 'STAGE_OUT']

# Reconciliation budget per cycle. Vanished tasks are persisted first, so the
# caps only pace the work instead of deciding which task is ever reconciled.
RECONCILE_BATCH_SIZE = 200
RECONCILE_PARENT_LIMIT = 20
RECONCILE_RETENTION_DAYS = 7

SACCT_TERMINAL_STATES = [
    'BOOT_FAIL',
    'CANCELLED',
    'COMPLETED',
    'DEADLINE',
    'FAILED',
    'NODE_FAIL',
    'OUT_OF_MEMORY',
    'PREEMPTED',
    'REVOKED',
    'TIMEOUT',
]


# ============================================================================
# Data Classes
# ============================================================================

@dataclass
class JobRecord:
    """A single job record from sacct."""
    job_id: str
    job_name: str
    user: str
    account: str  # Full hierarchical account path: ai/research/project1
    partition: str
    state: str
    exit_code: str = ""
    display_id: str = ""  # Stable array_task display identity, including pending tasks
    accounting_id: Optional[int] = None  # Slurm DBIndex plus display_id identifies an accounting record
    raw_job_id: str = ""  # May be shared by never-allocated array elements
    confirmed_live_requeue: bool = False  # Queue rechecked after conflicting accounting

    # Resource allocation
    num_nodes: int = 0
    num_cpus: int = 0
    num_gpus: int = 0
    node_list: str = ""  # Comma-separated list of nodes
    memory_requested: str = ""
    memory_used: str = ""

    # Timing
    submit_time: Optional[datetime] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    elapsed_seconds: int = 0
    wait_seconds: int = 0  # Time from submit to start

    # Cluster info
    cluster: str = ""
    qos: str = ""
    priority: int = 0

    # Derived hierarchy levels
    account_l1: str = ""  # Top level (e.g., "ai")
    account_l2: str = ""  # Second level (e.g., "research")
    account_l3: str = ""  # Third level (e.g., "project1")
    account_depth: int = 0  # How many levels deep

    # Utilization metrics (aggregated from NVML data). None means unmeasured;
    # a measured job keeps 0 for a reading that really was zero.
    avg_gpu_util: Optional[float] = None
    max_gpu_util: Optional[float] = None
    avg_gpu_mem_util: Optional[float] = None
    avg_cpu_util: Optional[float] = None
    avg_mem_util_bytes: Optional[int] = None

    def __post_init__(self):
        """Parse hierarchical account structure."""
        if self.account:
            parts = self.account.split('/')
            self.account_depth = len(parts)
            if len(parts) >= 1:
                self.account_l1 = parts[0]
            if len(parts) >= 2:
                self.account_l2 = parts[1]
            if len(parts) >= 3:
                self.account_l3 = parts[2]


# ============================================================================
# Database Operations (using db_adapter)
# ============================================================================

class JobDatabase:
    """Database for job records with hierarchical account support.

    Uses the MySQL schema provisioned by Ansible.
    """

    def __init__(self):
        """Configure a lazy connection; validate the schema during collection."""
        self.db = get_adapter()
        self._schema_validated = False

    def initialize(self) -> None:
        """Validate on first collection; subsequent queries reconnect lazily."""
        if not self._schema_validated:
            self.db.validate_schema()
            self._schema_validated = True
            logger.info("Database initialized")

    def upsert_sql(self, confirmed_live_requeue: bool) -> str:
        """Build the upsert statement for one class of live-queue evidence."""
        confirmed_live = "TRUE" if confirmed_live_requeue else "FALSE"
        live_tie = f"({confirmed_live} AND VALUES(submit_time) = submit_time AND VALUES(display_id) = display_id)"
        # Assign identity fields last so every guard sees the old row identity.
        # node_list takes the first non-empty allocation evidence and is never blanked.
        newer = f"""({live_tie} OR submit_time IS NULL OR VALUES(submit_time) > submit_time OR
            (VALUES(submit_time) = submit_time AND
             CASE WHEN VALUES(accounting_id) IS NOT NULL AND accounting_id IS NOT NULL
                       AND VALUES(accounting_id) <> accounting_id
                  THEN VALUES(accounting_id) > accounting_id
                  ELSE end_time IS NULL OR VALUES(end_time) >= end_time END))"""
        reset = f"""(({live_tie} AND end_time IS NOT NULL) OR VALUES(submit_time) > submit_time OR
            (VALUES(submit_time) = submit_time AND VALUES(accounting_id) > COALESCE(accounting_id, 0)))"""
        return f"""
            INSERT INTO jobs (
                job_id, display_id, accounting_id, name, `user`, account, `partition`, state, exit_code,
                num_nodes, num_cpus, num_gpus, node_list,
                submit_time, start_time, end_time, elapsed_seconds,
                cluster, qos, priority,
                account_l1, account_l2, account_l3,
                avg_gpu_util, max_gpu_util, avg_gpu_mem_util,
                avg_cpu_util, avg_mem_util_bytes, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                name = IF({newer}, VALUES(name), name),
                `user` = IF({newer}, VALUES(`user`), `user`),
                account = IF({newer}, VALUES(account), account),
                account_l1 = IF({newer}, VALUES(account_l1), account_l1),
                account_l2 = IF({newer}, VALUES(account_l2), account_l2),
                account_l3 = IF({newer}, VALUES(account_l3), account_l3),
                `partition` = IF({newer}, VALUES(`partition`), `partition`),
                cluster = IF({newer}, VALUES(cluster), cluster),
                qos = IF({newer}, VALUES(qos), qos),
                priority = IF({newer}, VALUES(priority), priority),
                num_nodes = IF({newer}, VALUES(num_nodes), num_nodes),
                num_cpus = IF({newer}, VALUES(num_cpus), num_cpus),
                num_gpus = IF({newer}, VALUES(num_gpus), num_gpus),
                node_list = IF({newer} AND VALUES(node_list) <> '', VALUES(node_list), node_list),
                aggregated_sample_id = IF({reset}, 0, aggregated_sample_id),
                state = IF({newer}, VALUES(state), state),
                exit_code = IF({newer}, VALUES(exit_code), exit_code),
                start_time = IF({newer}, VALUES(start_time), start_time),
                elapsed_seconds = IF({newer}, VALUES(elapsed_seconds), elapsed_seconds),
                avg_gpu_util = IF({reset}, VALUES(avg_gpu_util), avg_gpu_util),
                max_gpu_util = IF({reset}, VALUES(max_gpu_util), max_gpu_util),
                avg_gpu_mem_util = IF({reset}, VALUES(avg_gpu_mem_util), avg_gpu_mem_util),
                avg_cpu_util = IF({reset}, VALUES(avg_cpu_util), avg_cpu_util),
                avg_mem_util_bytes = IF({reset}, VALUES(avg_mem_util_bytes), avg_mem_util_bytes),
                updated_at = IF({newer}, VALUES(updated_at), updated_at),
                end_time = IF({newer}, VALUES(end_time), end_time),
                submit_time = IF({newer}, VALUES(submit_time), submit_time),
                accounting_id = IF({newer}, IF({confirmed_live}, NULL, COALESCE(VALUES(accounting_id), accounting_id)), accounting_id),
                display_id = IF({newer}, VALUES(display_id), display_id)
        """

    def upsert_params(self, job: JobRecord, now: str) -> tuple:
        """Build the parameter tuple for one upsert."""
        return (
            parse_job_id(job.job_id), job.display_id or job.job_id, job.accounting_id, job.job_name, job.user, job.account, job.partition,
            job.state, job.exit_code, job.num_nodes, job.num_cpus, job.num_gpus,
            job.node_list,
            job.submit_time.isoformat() if job.submit_time else None,
            job.start_time.isoformat() if job.start_time else None,
            job.end_time.isoformat() if job.end_time else None,
            job.elapsed_seconds,
            job.cluster, job.qos, job.priority,
            job.account_l1, job.account_l2, job.account_l3,
            job.avg_gpu_util, job.max_gpu_util, job.avg_gpu_mem_util,
            job.avg_cpu_util, job.avg_mem_util_bytes, now
        )

    def upsert_jobs(self, jobs: List[JobRecord]) -> int:
        """Bulk insert/update job records, one round trip per batch."""
        if not jobs:
            return 0

        now = datetime.now().isoformat()
        for confirmed_live in (False, True):
            batch = [job for job in jobs if job.confirmed_live_requeue == confirmed_live]
            if not batch:
                continue
            sql = self.upsert_sql(confirmed_live)
            params = [self.upsert_params(job, now) for job in batch]
            for offset in range(0, len(params), UPSERT_BATCH_SIZE):
                self.db.executemany(sql, params[offset:offset + UPSERT_BATCH_SIZE]).close()
        return len(jobs)

    def save_accounting_history(self, jobs: List[JobRecord]) -> None:
        """Keep every ended task/attempt, including tasks that never allocated."""
        params = []
        for job in jobs:
            if not job.end_time:
                continue
            if job.accounting_id is None:
                raise ValueError(f"Missing accounting DBIndex for task {job.display_id or job.job_id}")
            raw_job_id = parse_job_id(job.raw_job_id or job.job_id)
            params.append((job.accounting_id, job.display_id or job.job_id,
                           parse_job_id(job.job_id) if job.job_id else None, raw_job_id,
                           job.user, job.account, job.submit_time, job.start_time,
                           job.end_time, job.state, job.exit_code))
        for offset in range(0, len(params), UPSERT_BATCH_SIZE):
            self.db.executemany("""
                INSERT INTO job_accounting_history
                    (accounting_id, display_id, job_id, raw_job_id, `user`, account,
                     submit_time, start_time, end_time, state, exit_code)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    job_id = VALUES(job_id), raw_job_id = VALUES(raw_job_id),
                    `user` = VALUES(`user`), account = VALUES(account),
                    submit_time = VALUES(submit_time), start_time = VALUES(start_time),
                    state = VALUES(state),
                    exit_code = VALUES(exit_code), end_time = VALUES(end_time)
            """, params[offset:offset + UPSERT_BATCH_SIZE]).close()

    def remove_unallocated_jobs(self, jobs: List[JobRecord]) -> None:
        """Remove a never-allocated row whose numeric ID never held an allocation.

        Only a numeric ID that never allocated can be false. A task that started
        once keeps its row when a later attempt ends without allocating, so its
        stored identity and reporting survive the reconciliation that follows.
        """
        placeholders = ', '.join(['%s'] * len(SACCT_TERMINAL_STATES))
        for job in jobs:
            if job.job_id or not job.end_time or not job.raw_job_id or '_' not in job.display_id:
                continue
            if job.raw_job_id != job.display_id.split('_', 1)[0]:
                continue
            self.db.execute(f"""
                DELETE FROM jobs WHERE job_id=%s AND display_id=%s AND accounting_id=%s
                  AND start_time IS NULL AND end_time IS NOT NULL AND state IN ({placeholders})
                  AND NOT EXISTS (
                      SELECT 1 FROM job_accounting_history h
                      WHERE h.display_id=jobs.display_id AND h.raw_job_id=jobs.job_id
                        AND h.start_time IS NOT NULL
                  )
            """, (parse_job_id(job.raw_job_id), job.display_id, job.accounting_id,
                  *SACCT_TERMINAL_STATES)).close()

    def finish_unallocated_terminal_attempts(self, jobs: List[JobRecord],
                                             queue_is_current: bool = True) -> int:
        """Finish a stored task whose requeued attempt ended before allocating again.

        Slurm keeps a never-started array attempt under the array's numeric ID, so
        latest_job_records() cannot key it and the stored row would stay
        non-terminal forever. The row already carries that attempt, so apply the
        terminal outcome instead of inventing an allocation ID. A task still
        published in the current queue snapshot is live and is left alone.
        """
        placeholders = ', '.join(['%s'] * len(SACCT_TERMINAL_STATES))
        live_guard = f"""
                  AND NOT EXISTS (
                      SELECT 1 FROM job_queue q WHERE q.display_id=jobs.display_id
                        AND q.state NOT IN ({placeholders})
                  )""" if queue_is_current else ""
        finished = 0
        for job in jobs:
            if job.job_id or not job.end_time or job.start_time is not None:
                continue
            if job.state not in SACCT_TERMINAL_STATES:
                continue
            if '_' not in job.display_id or job.raw_job_id != job.display_id.split('_', 1)[0]:
                continue
            params = (job.state, job.end_time, job.exit_code, job.elapsed_seconds,
                      datetime.now(), parse_job_id(job.raw_job_id), job.display_id,
                      *SACCT_TERMINAL_STATES, job.submit_time)
            if queue_is_current:
                params += tuple(SACCT_TERMINAL_STATES)
            cursor = self.db.execute(f"""
                UPDATE jobs SET state=%s, end_time=%s, exit_code=%s,
                    elapsed_seconds=%s, updated_at=%s
                WHERE job_id=%s AND display_id=%s
                  AND start_time IS NULL AND end_time IS NULL
                  AND state NOT IN ({placeholders})
                  AND (submit_time IS NULL OR submit_time <= %s){live_guard}
            """, params)
            try:
                finished += cursor.rowcount
            finally:
                cursor.close()
        return finished

    def replace_queue(self, jobs: List[JobRecord]) -> None:
        """Publish a complete successful squeue snapshot in one transaction."""
        self.db._ensure_connected()
        conn = self.db.conn
        conn.start_transaction()
        cursor = conn.cursor()
        try:
            cursor.execute("DELETE FROM job_queue")
            now = datetime.now()
            if jobs:
                cursor.executemany("""
                    INSERT INTO job_queue
                        (display_id, job_id, name, `user`, account, state, submit_time,
                         observed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, [(j.display_id or j.job_id, parse_job_id(j.job_id) if j.job_id else None,
                       j.job_name, j.user, j.account, j.state, j.submit_time, now)
                      for j in jobs])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()

    def get_queue_snapshot(
            self
    ) -> Tuple[Dict[str, Tuple[Optional[int], Optional[datetime]]], Optional[datetime]]:
        """Published queue snapshot: attempt identity per display, and when it was taken.

        The identity is the allocation id the task ran with plus its submit time,
        because Slurm reuses the allocation id across requeues. A task that never
        allocated keeps job_id as None.
        """
        rows = self.db.fetchall(
            "SELECT display_id, job_id, submit_time, observed_at FROM job_queue")
        attempts: Dict[str, Tuple[Optional[int], Optional[datetime]]] = {}
        observed = []
        for row in rows:
            display = row.get('display_id')
            if not display:
                continue
            attempts[display] = attempt_identity(row.get('job_id'), row.get('submit_time'))
            if row.get('observed_at'):
                observed.append(row['observed_at'])
        return attempts, max(observed) if observed else None

    def recorded_attempts(self, displays: List[str]) -> Dict[str, set]:
        """Terminal records already stored, keyed by task display id.

        Each entry is the attempt identity (allocation id, submit time), so a
        requeued task's earlier attempt cannot stand in for a later one that
        reuses the same allocation id.
        """
        placeholders = ', '.join(['%s'] * len(SACCT_TERMINAL_STATES))
        recorded: Dict[str, set] = {}
        for offset in range(0, len(displays), QUERY_BATCH_SIZE):
            chunk = displays[offset:offset + QUERY_BATCH_SIZE]
            rows = self.db.fetchall(f"""
                SELECT DISTINCT display_id, job_id, submit_time
                FROM job_accounting_history
                WHERE display_id IN ({', '.join(['%s'] * len(chunk))})
                  AND state IN ({placeholders})
            """, (*chunk, *SACCT_TERMINAL_STATES))
            for row in rows:
                recorded.setdefault(row['display_id'], set()).add(
                    attempt_identity(row.get('job_id'), row.get('submit_time')))
        return recorded

    def queue_reconcile_pending(
            self, items: List[Tuple[str, Optional[int], Optional[datetime]]]
    ) -> int:
        """Persist tasks that left the queue so a capped cycle cannot lose one.

        Callers pass every vanished task, regardless of the per-cycle budget, and
        the attempt identity travels with it so only a record for that attempt
        resolves it.
        """
        items = [(display, *attempt_identity(job_id, submit_time))
                 for display, job_id, submit_time in items if display]
        if not items:
            return 0
        recorded = self.recorded_attempts([display for display, _, _ in items])
        now = datetime.now()
        rows = [(attempt_key(display, job_id, submit_time), display, job_id, submit_time,
                 now, now)
                for display, job_id, submit_time in items
                if not attempt_is_recorded(recorded.get(display, set()), job_id, submit_time)]
        for offset in range(0, len(rows), UPSERT_BATCH_SIZE):
            # A mass cancellation can vanish tens of thousands of tasks at once.
            self.db.executemany("""
                INSERT IGNORE INTO job_reconcile_pending
                    (attempt_key, display_id, seen_job_id, submit_time, observed_at, queued_at)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, rows[offset:offset + UPSERT_BATCH_SIZE]).close()
        return len(rows)

    def pick_reconcile_pending(
            self, limit: int = RECONCILE_BATCH_SIZE
    ) -> List[Tuple[str, Optional[int], Optional[datetime]]]:
        """Unresolved tasks, least-tried first so nothing starves the rest."""
        rows = self.db.fetchall("""
            SELECT display_id, seen_job_id, submit_time FROM job_reconcile_pending
             ORDER BY attempts, queued_at, display_id, attempt_key LIMIT %s
        """, (limit,))
        return [(row['display_id'], *attempt_identity(row.get('seen_job_id'),
                                                      row.get('submit_time')))
                for row in rows]

    def mark_reconcile_attempted(self, keys: List[str]) -> int:
        """Count a try so the next cycle moves on to less-tried attempts."""
        targets = [key for key in keys if key]
        bumped = 0
        for offset in range(0, len(targets), QUERY_BATCH_SIZE):
            chunk = targets[offset:offset + QUERY_BATCH_SIZE]
            cursor = self.db.execute(
                f"UPDATE job_reconcile_pending SET attempts = attempts + 1 "
                f"WHERE attempt_key IN ({', '.join(['%s'] * len(chunk))})", tuple(chunk))
            try:
                bumped += cursor.rowcount
            finally:
                cursor.close()
        return bumped

    def drop_reconcile_pending(self, keys: List[str]) -> int:
        """Forget resolved attempts (or ones that are alive again)."""
        targets = [key for key in keys if key]
        dropped = 0
        for offset in range(0, len(targets), QUERY_BATCH_SIZE):
            chunk = targets[offset:offset + QUERY_BATCH_SIZE]
            cursor = self.db.execute(
                f"DELETE FROM job_reconcile_pending WHERE attempt_key IN "
                f"({', '.join(['%s'] * len(chunk))})", tuple(chunk))
            try:
                dropped += cursor.rowcount
            finally:
                cursor.close()
        return dropped

    def drop_live_reconcile_pending(self) -> int:
        """Forget a pending task only when the same attempt is live again.

        A requeued task runs under the same display id, so matching on the
        display alone would delete the earlier attempt while its accounting is
        still outstanding. The attempt identity has to match too.
        """
        pending = self.db.fetchall(
            "SELECT display_id, seen_job_id, submit_time FROM job_reconcile_pending")
        if not pending:
            return 0
        live: Dict[str, Tuple[Optional[int], Optional[datetime], str]] = {}
        displays = [row['display_id'] for row in pending]
        for offset in range(0, len(displays), QUERY_BATCH_SIZE):
            chunk = displays[offset:offset + QUERY_BATCH_SIZE]
            rows = self.db.fetchall(f"""
                SELECT display_id, job_id, submit_time, state FROM job_queue
                 WHERE display_id IN ({', '.join(['%s'] * len(chunk))})
            """, tuple(chunk))
            for row in rows:
                live[row['display_id']] = (row.get('job_id'), row.get('submit_time'),
                                           row.get('state'))
        settled = []
        for row in pending:
            current = live.get(row['display_id'])
            if current is None or normalize_job_state(current[2]) in SACCT_TERMINAL_STATES:
                continue
            if attempt_identity(*current[:2]) == attempt_identity(row.get('seen_job_id'),
                                                                row.get('submit_time')):
                settled.append(attempt_key(row['display_id'], row.get('seen_job_id'),
                                           row.get('submit_time')))
        return self.drop_reconcile_pending(settled)

    def prune_reconcile_pending(self, days: int = RECONCILE_RETENTION_DAYS) -> int:
        """Give up on tasks whose accounting never arrives."""
        cursor = self.db.execute(
            "DELETE FROM job_reconcile_pending WHERE queued_at < %s",
            (datetime.now() - timedelta(days=days),))
        try:
            pruned = cursor.rowcount
        finally:
            cursor.close()
        if pruned:
            logger.warning(
                "Pruned %s unresolved reconciliation attempts older than %s days; "
                "accounting history may be incomplete", pruned, days)
        return pruned

    def count_reconcile_pending(self) -> int:
        """Unresolved tasks across cycles, for the backlog gauge."""
        row = self.db.fetchone("SELECT COUNT(*) AS pending FROM job_reconcile_pending")
        return int((row or {}).get('pending') or 0)

    def displays_missing_history(
            self, items: List[Tuple[str, Optional[int], Optional[datetime]]]
    ) -> List[Tuple[str, Optional[int], Optional[datetime]]]:
        """Tasks whose vanished attempt has no terminal accounting record.

        A task keeps its display id across requeues and can even reuse its
        allocation id, so an earlier attempt's record must not count as evidence
        for the attempt that just left the queue.
        """
        recorded = self.recorded_attempts([display for display, _, _ in items])
        return [item for item in items
                if not attempt_is_recorded(recorded.get(item[0], set()), item[1], item[2])]

    def get_known_array_allocations(self, displays: List[str]) -> Dict[str, str]:
        """Recover allocated parent-ID array elements across pending requeues.

        Only the displays awaiting resolution are read, so the lookup does not
        grow with the size of the jobs table.
        """
        placeholders = ', '.join(['%s'] * len(SACCT_ACTIVE_ARRAY_STATES))
        known = {}
        for offset in range(0, len(displays), UPSERT_BATCH_SIZE):
            chunk = displays[offset:offset + UPSERT_BATCH_SIZE]
            rows = self.db.fetchall(f"""
                SELECT display_id, job_id FROM jobs
                 WHERE display_id IN ({', '.join(['%s'] * len(chunk))})
                   AND job_id IS NOT NULL
                   AND (start_time IS NOT NULL OR state IN ({placeholders}))
            """, (*chunk, *SACCT_ACTIVE_ARRAY_STATES))
            known.update({row['display_id']: str(row['job_id']) for row in rows})
        return known

    def get_active_job_ids(self) -> List[int]:
        """Rows that still need accounting evidence.

        Open rows always qualify, including old pending/requeued jobs. squeue can
        report a terminal state before accounting has an end time, so terminal
        rows without an end time also qualify regardless of submission age.
        """
        placeholders = ', '.join(['%s'] * len(SACCT_TERMINAL_STATES))
        rows = self.db.fetchall(f"""
            SELECT job_id FROM jobs
             WHERE state IS NULL
                OR state NOT IN ({placeholders})
                OR end_time IS NULL
        """, tuple(SACCT_TERMINAL_STATES))
        return [int(row['job_id']) for row in rows if row.get('job_id') is not None]

    def update_job_utilization(self, job_id: str, metrics: Dict[str, Any]) -> None:
        """Publish only if the attempt has not changed during aggregation."""
        self.db.execute("""
            UPDATE jobs SET avg_gpu_util=%s, max_gpu_util=%s, avg_gpu_mem_util=%s,
                avg_cpu_util=%s, avg_mem_util_bytes=%s, aggregated_sample_id=%s
            WHERE job_id=%s AND submit_time <=> %s AND start_time <=> %s
              AND end_time <=> %s AND aggregated_sample_id <= %s
        """, (metrics['avg_gpu'], metrics['max_gpu'], metrics['avg_gpu_mem'],
              metrics['avg_cpu'], metrics['avg_mem'], metrics['sample_id'],
              parse_job_id(job_id), metrics['submit_time'], metrics['start_time'],
              metrics['end_time'], metrics['sample_id'])).close()

    def aggregate_job_utilization(self, job_id: int) -> Dict[str, Any]:
        """Aggregate one attempt and a fixed sample watermark using existing indexes."""
        job = self.db.fetchone(
            "SELECT submit_time, start_time, end_time, num_cpus FROM jobs WHERE job_id=%s",
            (job_id,),
        )
        if not job or not job['start_time'] or not job['end_time']:
            return {}
        bounds = (job_id, job['start_time'], job['end_time'])
        high = self.db.fetchone("""
            SELECT MAX(id) AS sample_id FROM job_utilization
            WHERE job_id=%s AND timestamp >= %s AND timestamp <= %s
        """, bounds)
        sample_id = high['sample_id'] if high else None
        if sample_id is None:
            return {}
        row = self.db.fetchone("""
            SELECT AVG(CASE WHEN gpu_index >= 0 THEN gpu_util END) AS avg_gpu,
                   MAX(CASE WHEN gpu_index >= 0 THEN gpu_util END) AS max_gpu,
                   AVG(CASE WHEN gpu_index >= 0 THEN gpu_mem_util END) AS avg_gpu_mem,
                   SUM(CASE WHEN gpu_index >= 0 THEN 1 ELSE 0 END) AS gpu_rows
            FROM job_utilization
            WHERE job_id=%s AND timestamp >= %s AND timestamp <= %s AND id <= %s
        """, (*bounds, sample_id))
        # CPU/memory repeat for every GPU. Deduplicate host/timestamp first.
        host = self.db.fetchone("""
            SELECT SUM(avg_cpu) AS total_cpu, SUM(avg_mem) AS total_mem
            FROM (
                SELECT hostname, AVG(cpu) AS avg_cpu, AVG(mem) AS avg_mem
                FROM (
                    SELECT hostname, timestamp, MAX(cpu_util) AS cpu,
                           MAX(mem_util_bytes) AS mem
                    FROM job_utilization
                    WHERE job_id=%s AND timestamp >= %s AND timestamp <= %s AND id <= %s
                    GROUP BY hostname, timestamp
                ) samples GROUP BY hostname
            ) hosts
        """, (*bounds, sample_id))
        total_cpu = (host or {}).get('total_cpu')
        total_mem = (host or {}).get('total_mem')
        row = row or {}
        if row.get('gpu_rows'):
            avg_gpu = None if row['avg_gpu'] is None else round(row['avg_gpu'], 1)
            max_gpu = None if row['max_gpu'] is None else round(row['max_gpu'], 1)
            avg_gpu_mem = None if row['avg_gpu_mem'] is None else round(row['avg_gpu_mem'], 1)
        else:
            # Samples exist but no device row: the job measured no GPU usage at all.
            avg_gpu = max_gpu = avg_gpu_mem = 0.0
        return {
            'avg_gpu': avg_gpu,
            'max_gpu': max_gpu,
            'avg_gpu_mem': avg_gpu_mem,
            # An unmeasured CPU or memory sample stays empty instead of reading as zero use.
            'avg_cpu': None if total_cpu is None else round(total_cpu / (job['num_cpus'] or 1), 1),
            'avg_mem': None if total_mem is None else int(total_mem),
            'sample_id': sample_id,
            **{k: job[k] for k in ('submit_time', 'start_time', 'end_time')},
        }

    def get_completed_jobs_needing_aggregation(self, hours: int = 24) -> List[int]:
        """Refresh late samples, including CPU-only/zero-GPU jobs, without starvation."""
        rows = self.db.fetchall("""
            SELECT j.job_id FROM jobs j
            WHERE j.end_time > DATE_SUB(NOW(), INTERVAL %s HOUR)
              AND j.start_time IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM job_utilization u
                  WHERE u.job_id=j.job_id AND u.timestamp >= j.start_time
                    AND u.timestamp <= j.end_time AND u.id > j.aggregated_sample_id
              )
            ORDER BY j.end_time, j.job_id LIMIT 1000
        """, (hours,))
        return [row['job_id'] for row in rows]

    def update_account_hierarchy(self, accounts: List[str]) -> None:
        """Update account hierarchy from a list of account paths.

        Note: This is a simplified version - the full hierarchy table
        is optional and mainly used for recursive queries.
        """
        # For now, just log the unique accounts
        unique_accounts = set(a for a in accounts if a)
        logger.debug(f"Seen {len(unique_accounts)} unique accounts")

    def get_stats(self) -> Dict[str, Any]:
        """Get database statistics."""
        stats = {}

        # Total jobs
        row = self.db.fetchone("SELECT COUNT(*) as cnt FROM jobs")
        stats['total_jobs'] = row['cnt'] if row else 0

        # Jobs by state
        rows = self.db.fetchall("SELECT state, COUNT(*) as cnt FROM jobs GROUP BY state")
        for row in rows:
            state = row['state'] or 'unknown'
            stats[f'jobs_{state.lower()}'] = row['cnt']

        # Unique accounts
        row = self.db.fetchone("SELECT COUNT(DISTINCT account) as cnt FROM jobs")
        stats['unique_accounts'] = row['cnt'] if row else 0

        # Date range
        row = self.db.fetchone("SELECT MIN(submit_time) as min_t, MAX(submit_time) as max_t FROM jobs")
        if row:
            stats['earliest_job'] = row['min_t']
            stats['latest_job'] = row['max_t']

        return stats

    def close(self) -> None:
        """Close database connection."""
        self.db.close()


# ============================================================================
# Slurm Data Collection (sacct)
# ============================================================================

def parse_job_id(job_id_str: str) -> int:
    """Accept only numeric allocation IDs (sacct JobIDRaw / squeue %A).

    Never collapse an array display ID to its parent, or invent job ID zero.
    Python int() also accepts underscores, so validate the characters first.
    """
    if not re.fullmatch(r'[0-9]+', job_id_str or '') or int(job_id_str) <= 0:
        raise ValueError(f"Invalid numeric Slurm allocation ID: {job_id_str!r}")
    return int(job_id_str)


def normalize_job_state(value: str) -> str:
    """Remove reason text and display suffixes without changing Slurm's state."""
    return value.strip().split()[0].rstrip('+').upper() if value.strip() else ''


def is_pending_state(state: str) -> bool:
    state = normalize_job_state(state)
    return state == 'PENDING' or state.startswith('REQUEUE') or state in ('SPECIAL_EXIT', 'RESV_DEL_HOLD')


def parse_accounting_id(value: str) -> int:
    """DBIndex occupies the unsigned 64-bit range in Slurm accounting."""
    if not re.fullmatch(r'[0-9]+', value or '') or not 0 < int(value) <= 2**64 - 1:
        raise ValueError(f"Invalid unsigned Slurm DBIndex: {value!r}")
    return int(value)


def allocation_job_id(raw_job_id: str, display_id: str, state: str,
                      start_time: Optional[datetime] = None) -> str:
    """Require allocation evidence before treating an array parent ID as unique."""
    if '_' in display_id and raw_job_id == display_id.split('_', 1)[0]:
        allocated_state = normalize_job_state(state) in ('RUNNING', 'COMPLETING', 'SUSPENDED', 'RESIZING', 'STAGE_OUT')
        if is_pending_state(state) or (start_time is None and not allocated_state):
            return ''
    return raw_job_id


def resolve_pending_array_jobs(jobs: List[JobRecord], known: Dict[str, str]) -> None:
    """Restore ambiguous array IDs only with evidence of the same allocation."""
    allocations = dict(known)
    allocations.update({j.display_id: j.job_id for j in jobs if j.job_id and j.display_id})
    for job in jobs:
        if not job.job_id and job.raw_job_id and allocations.get(job.display_id) == job.raw_job_id:
            job.job_id = job.raw_job_id


def latest_job_records(jobs: List[JobRecord]) -> List[JobRecord]:
    """Choose the newest submission, using confirmed live evidence for ties.

    Slurm changes Submit on requeue. Older terminal attempts must not replace a
    newer pending/running attempt. Callers pass squeue before accounting records,
    so an equal-time accounting record wins unless the queue confirmed it live.
    """
    latest = {}
    for job in jobs:
        if not job.job_id:  # Unallocated tasks live in queue/history, not the allocation-keyed jobs table.
            continue
        key = parse_job_id(job.job_id)
        previous = latest.get(key)
        rank = (job.submit_time or datetime.min, job.confirmed_live_requeue,
                job.accounting_id or 0, job.end_time or datetime.min)
        if previous is None or rank >= (
            previous.submit_time or datetime.min, previous.confirmed_live_requeue,
            previous.accounting_id or 0, previous.end_time or datetime.min
        ):
            latest[key] = job
    return list(latest.values())


def live_attempt_key(job: JobRecord):
    """Identify live queue observations that can conflict with accounting."""
    if (job.job_id and job.submit_time and
            (is_pending_state(job.state) or job.state in ('RUNNING', 'SUSPENDED', 'CONFIGURING', 'RESIZING'))):
        return (job.display_id or job.job_id, job.job_id, job.submit_time)
    return None


def terminal_attempt_key(job: JobRecord):
    if job.job_id and job.submit_time and job.end_time and job.state in SACCT_TERMINAL_STATES:
        return (job.display_id or job.job_id, job.job_id, job.submit_time)
    return None


def vanished_array_displays(previous_displays: List[str], queued_jobs: List[JobRecord]) -> List[str]:
    """Array tasks that left the queue since the previous snapshot.

    Every vanished task is returned: the caller persists them all first and only
    then applies a per-cycle budget, so a burst larger than the budget cannot
    drop the tasks it did not reach. squeue --states=all keeps reporting ended
    tasks, so a terminal queue state counts as gone. A task that ends before it
    allocated produces no record in a time-windowed sacct query, so its parent
    has to be read again by ID.
    """
    current = {job.display_id or job.job_id for job in queued_jobs
               if normalize_job_state(job.state) not in SACCT_TERMINAL_STATES}
    vanished = {display for display in previous_displays
                if '_' in display and display not in current
                and display.split('_', 1)[0].isdigit()}
    return sorted(vanished)


def as_datetime(value: Any) -> Optional[datetime]:
    """Coerce a driver timestamp into a datetime for comparisons."""
    if value is None or not isinstance(value, str):
        return value
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def attempt_identity(job_id: Any, submit_time: Any) -> Tuple[Optional[int], Optional[datetime]]:
    """Identity of one attempt: its allocation id and the submit time it ran with.

    Slurm reuses the allocation id across requeues, so the submit time has to
    travel with it; a never-allocated attempt keeps job_id as None.
    """
    return (None if job_id is None else int(job_id), as_datetime(submit_time))


def attempt_is_recorded(recorded: set, job_id: Optional[int],
                        submit_time: Optional[datetime]) -> bool:
    """Whether a stored attempt matches the one a task left the queue with.

    Slurm can allocate a task after the queue snapshot, so a missing allocation
    id matches a terminal record with the same submit time. A known allocation
    id must match too. When submit time is unavailable, match by allocation id.
    """
    if submit_time is None:
        return any(seen_job_id == job_id for seen_job_id, _ in recorded)
    if job_id is None:
        return any(seen_submit == submit_time for _, seen_submit in recorded)
    return (job_id, submit_time) in recorded


def attempt_key(display_id: str, job_id: Optional[int],
                submit_time: Optional[datetime]) -> str:
    """Stable key for one attempt, so a task can queue several of them."""
    stamp = as_datetime(submit_time)
    return '{}|{}|{}'.format(
        display_id,
        '-' if job_id is None else int(job_id),
        '-' if stamp is None else stamp.isoformat(timespec='microseconds'))


def parse_node_list(value: str) -> str:
    """Return the nodes a job ran on, treating Slurm's empty markers as blank.

    sacct reports "None assigned" for an attempt that has not been placed, so
    every spelling of "no nodes" has to be normalised to an empty string instead
    of being stored as a node name.
    """
    value = (value or '').strip()
    return '' if value.lower() in ('none', 'none assigned', 'unknown', 'n/a', '(null)') else value


def parse_tres(tres_str: str, key: str = 'gres/gpu') -> int:
    """Parse TRES string to extract resource count."""
    if not tres_str or tres_str in ('', 'Unknown', 'None'):
        return 0

    # Format: billing=8,cpu=4,gres/gpu=2,mem=64G,node=1
    for part in tres_str.split(','):
        if '=' in part:
            k, v = part.split('=', 1)
            if k.strip() == key:
                try:
                    return int(v)
                except ValueError:
                    return 0
    return 0


def json_number(value):
    """Read the v0.0.45 optional-number representation."""
    return value['number'] if value['set'] and not value['infinite'] else None


def _json_tres_counts(resources):
    """Key JSON TRES counts like text TRES: cpu, mem, gres/gpu, etc."""
    counts = {}
    for item in resources:
        name = item['type'] + ('/' + item['name'] if item['name'] else '')
        counts[name] = item['count']
    return counts


def json_time(value):
    # Accounting timestamps also use Slurm's NO_VAL/INFINITE sentinels.
    if value in (None, 0, SLURM_NO_VALUE, SLURM_INFINITE):
        return None
    # SQL timestamps use the controller's local wall time, without tzinfo.
    return datetime.fromtimestamp(value, timezone.utc).astimezone().replace(tzinfo=None)


def accounting_sluid(value):
    """v0.0.45 serializes DBIndex (not original_sluid) as Crockford base32."""
    alphabet = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
    if not isinstance(value, str) or not re.fullmatch(r's[0-9A-HJKMNP-TV-Z]{13}', value):
        raise ValueError('Invalid accounting SLUID')
    number = 0
    for digit in value[1:]:
        number = number * 32 + alphabet.index(digit)
    return parse_accounting_id(str(number))


def json_jobs(output):
    payload = json.loads(output)
    if not isinstance(payload, dict) or payload.get('errors') or not isinstance(payload.get('jobs'), list):
        raise ValueError('Slurm JSON contains errors or lacks a jobs list')
    return payload['jobs']


def array_displays(raw_id, parent, task_id, expression):
    """Expand JSON's compressed arrays; --array only expands text output."""
    if not parent:
        return [raw_id]
    task = json_number(task_id)
    if task is not None:
        return [f'{parent}_{task}']
    tasks = []
    if expression.startswith('0x'):
        remaining_bits = int(expression, 16)
        while remaining_bits:
            # Each set bit identifies a task; visit them in ascending order.
            lowest_bit = remaining_bits & -remaining_bits
            tasks.append(lowest_bit.bit_length() - 1)
            remaining_bits ^= lowest_bit
    else:
        for span in expression.split('%', 1)[0].split(','):
            match = re.fullmatch(r'(\d+)(?:-(\d+)(?::(\d+))?)?', span)
            if not match:
                raise ValueError('Invalid array task expression')
            first, last, step = match.groups()
            tasks.extend(range(int(first), int(last or first) + 1, int(step or 1)))
    if not tasks:
        raise ValueError('Array record has no task identity')
    return [f'{parent}_{task}' for task in tasks]


def collect_sacct(
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    states: Optional[List[str]] = None,
    cluster: str = "",
    job_ids: Optional[List[int]] = None
) -> List[JobRecord]:
    """Collect job records from sacct."""
    jobs = []

    # Build sacct command
    cmd = [
        'sacct',
        '--json=v0.0.45',  # Slurm 26.05 schema: escaped names and DBIndex as SLUID
        '--duplicates',  # Preserve terminal states from earlier requeue attempts
        '-X',  # Allocations only; skip batch/extern job steps
        '-a',  # All users
    ]

    if job_ids:
        cmd.extend(['-j', ','.join(str(job_id) for job_id in job_ids)])
    else:
        if start_time:
            cmd.extend(['-S', start_time.strftime('%Y-%m-%dT%H:%M:%S')])
        else:
            # Default to last 24 hours
            cmd.extend(['-S', (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%S')])

        if end_time:
            cmd.extend(['-E', end_time.strftime('%Y-%m-%dT%H:%M:%S')])

        if states:
            cmd.extend(['-s', ','.join(states)])

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            logger.error(f"sacct failed: {result.stderr}")
            raise RuntimeError(result.stderr.strip() or "Slurm command failed")

        for row in json_jobs(result.stdout):
            raw_id = str(row['job_id'])
            parse_job_id(raw_id)
            times = row['time']
            submit = json_time(times['submission'])
            start = json_time(times['start'])
            end = json_time(times['end'])
            current_states = row['state']['current']
            state = normalize_job_state(current_states[0])
            if state == 'PENDING' and 'REQUEUED' in current_states:
                state = 'REQUEUED'
            requested = _json_tres_counts(row['tres']['requested'])
            allocated = _json_tres_counts(row['tres']['allocated'])
            exit_code = row['exit_code']
            job = JobRecord(
                job_id=raw_id, raw_job_id=raw_id,
                accounting_id=accounting_sluid(row['sluid']),
                job_name=row['name'], user=row['user'], account=row['account'],
                partition=row['partition'], state=state,
                exit_code=f"{json_number(exit_code['return_code']) or 0}:{json_number(exit_code['signal']['id']) or 0}",
                num_nodes=allocated.get('node', requested.get('node', 0)),
                num_cpus=allocated.get('cpu', 0),
                num_gpus=requested.get('gres/gpu', 0),
                memory_requested=','.join(f"{key}={value}{'M' if key == 'mem' else ''}"
                                          for key, value in sorted(requested.items())),
                submit_time=submit, start_time=start, end_time=end,
                elapsed_seconds=times['elapsed'],
                wait_seconds=max(0, int((start - submit).total_seconds())) if start and submit else 0,
                cluster=row['cluster'] or cluster, qos=row['qos'],
                priority=json_number(row['priority']) or 0,
                node_list=parse_node_list(row['nodes']))
            array = row['array']
            for display in array_displays(raw_id, array['job_id'], array['task_id'], array['task']):
                jobs.append(replace(job, display_id=display,
                                    job_id=allocation_job_id(raw_id, display, state, start)))

    except (ValueError, KeyError, TypeError, IndexError, OverflowError) as e:
        raise RuntimeError('Invalid sacct JSON; refusing a partial accounting snapshot') from e

    except Exception:
        logger.exception("Failed to collect sacct data")
        raise

    return jobs


def collect_running_jobs(cluster: str = "") -> List[JobRecord]:
    """Collect currently running/pending jobs from squeue."""
    jobs = []

    cmd = [
        'squeue',
        '--json=v0.0.45',
        '--states=all',
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            logger.error(f"squeue failed: {result.stderr}")
            raise RuntimeError(result.stderr.strip() or "Slurm command failed")

        for row in json_jobs(result.stdout):
            raw_id = str(row['job_id'])
            parse_job_id(raw_id)
            states = row['job_state']
            state = 'COMPLETING' if 'COMPLETING' in states else normalize_job_state(states[0])
            job = JobRecord(
                job_id=raw_id, raw_job_id=raw_id,
                job_name=row['name'], user=row['user_name'], account=row['account'],
                partition=row['partition'], state=state,
                num_nodes=json_number(row['node_count']) or 0,
                num_cpus=json_number(row['cpus']) or 0,
                num_gpus=parse_tres(row['tres_req_str'], 'gres/gpu'),
                submit_time=json_time(json_number(row['submit_time'])),
                start_time=json_time(json_number(row['start_time'])),
                priority=json_number(row['priority']) or 0,
                node_list=parse_node_list(row['nodes']), cluster=cluster)
            for display in array_displays(raw_id, json_number(row['array_job_id']),
                                          row['array_task_id'], row['array_task_string']):
                jobs.append(replace(job, display_id=display,
                                    job_id=allocation_job_id(raw_id, display, state)))

    except (ValueError, KeyError, TypeError, IndexError, OverflowError) as e:
        raise RuntimeError('Invalid squeue JSON; refusing a partial queue snapshot') from e

    except Exception:
        logger.exception("Failed to collect squeue data")
        raise

    return jobs


# ============================================================================
# Prometheus Metrics (Optional)
# ============================================================================

class JobMetrics:
    """Prometheus metrics for job data."""

    def __init__(self, prefix: str = "slurm"):
        if not PROMETHEUS_AVAILABLE:
            return

        self.jobs_collected = Counter(
            f'{prefix}_jobs_collected_total',
            'Total jobs collected',
            ['cluster_name']
        )

        self.collection_duration = Gauge(
            f'{prefix}_job_collection_duration_seconds',
            'Time spent collecting job data',
            ['cluster_name']
        )

        self.jobs_in_db = Gauge(
            f'{prefix}_jobs_in_database',
            'Total jobs in database',
            ['cluster_name', 'state']
        )

        self.reconciliation_backlog = Gauge(
            f'{prefix}_job_reconciliation_backlog',
            'Non-terminal jobs in the database that are absent from the current queue',
            ['cluster_name']
        )

        self.reconcile_pending = Gauge(
            f'{prefix}_job_reconcile_pending',
            'Tasks waiting for a terminal accounting record',
            ['cluster_name']
        )

        self.reconcile_pruned = Counter(
            f'{prefix}_job_reconcile_pruned_total',
            'Unresolved reconciliation attempts removed after retention expires',
            ['cluster_name']
        )

        self.phase_seconds = Gauge(
            f'{prefix}_job_collection_phase_seconds',
            'Duration of one collection phase',
            ['cluster_name', 'phase']
        )

        self.phase_records = Gauge(
            f'{prefix}_job_collection_phase_records',
            'Records handled by one collection phase',
            ['cluster_name', 'phase']
        )

    def update(self, cluster: str, stats: Dict):
        """Update Prometheus metrics."""
        if not PROMETHEUS_AVAILABLE:
            return

        # Jobs by state
        for key, value in stats.items():
            if key.startswith('jobs_'):
                state = key.replace('jobs_', '').upper()
                self.jobs_in_db.labels(cluster_name=cluster, state=state).set(value)


# ============================================================================
# Main Collector
# ============================================================================

def timed(results: Dict[str, Any], phase: str, action, *args, **kwargs):
    """Run one collection phase and record how long it took."""
    started = time.monotonic()
    try:
        return action(*args, **kwargs)
    finally:
        results['phase_seconds'][phase] = round(time.monotonic() - started, 4)


class SlurmJobCollector:
    """Main collector that fetches jobs and stores in database."""

    stats_interval = 10  # cycles between full database statistics scans

    def __init__(
        self,
        cluster: str = "",
        lookback_hours: int = 24,
        collect_running: bool = True
    ):
        self.db = JobDatabase()
        self.cluster = cluster or self._detect_cluster()
        self.lookback_hours = lookback_hours
        self.collect_running = collect_running
        self.metrics = JobMetrics() if PROMETHEUS_AVAILABLE else None
        if self.metrics:
            self.metrics.reconcile_pruned.labels(cluster_name=self.cluster)

    def database_stats(self) -> Dict[str, Any]:
        """Reuse database statistics between full scans of the jobs table."""
        tick = getattr(self, '_stats_tick', 0)
        cached = getattr(self, '_cached_stats', None)
        if cached is None or tick % self.stats_interval == 0:
            cached = self.db.get_stats()
        self._cached_stats, self._stats_tick = cached, tick + 1
        return cached

    def _detect_cluster(self) -> str:
        """Detect cluster name from hostname (e.g., 'controller-1' -> 'controller')."""
        return platform.node().rsplit('-', 1)[0]

    def _reconcile_array_jobs(
        self,
        results: Dict[str, Any],
        running_jobs: List[JobRecord],
        accounting_jobs: List[JobRecord],
        all_jobs: List[JobRecord],
    ) -> List[Tuple[str, Optional[int], Optional[datetime]]]:
        """Publish the queue and refresh accounting for vanished array tasks.

        Append recovered records to accounting_jobs and all_jobs in place.
        Return the attempts to check again after accounting history is written.

        A failed parent lookup is not fatal: this phase is auxiliary to the
        windowed accounting query, so its failure must not cost the cycle the
        queue snapshot and the accounting history it already collected.
        """
        previous_attempts, _ = self.db.get_queue_snapshot()
        vanished = vanished_array_displays(
            list(previous_attempts), running_jobs)
        if vanished:
            # Persist every vanished task, with the attempt it was running,
            # before the snapshot that proves it existed is replaced. A
            # crash, a failed lookup or a burst above the per-cycle budget
            # then cannot lose the identity.
            self.db.queue_reconcile_pending(
                [(display, *previous_attempts.get(display, (None, None)))
                 for display in vanished])
        timed(results, 'queue_write', self.db.replace_queue, running_jobs)
        results['phase_records']['queue_write'] = len(running_jobs)
        self.db.drop_live_reconcile_pending()
        pruned = self.db.prune_reconcile_pending()
        if self.metrics and pruned:
            self.metrics.reconcile_pruned.labels(
                cluster_name=self.cluster).inc(pruned)
        pending = self.db.pick_reconcile_pending()
        unrecorded = (
            self.db.displays_missing_history(pending) if pending else [])
        if len(unrecorded) != len(pending):
            # A record that arrived after the row was queued, or a cycle
            # that stopped before deleting it, must not keep the slot.
            missing = set(unrecorded)
            settled = [attempt_key(*item) for item in pending if item not in missing]
            self.db.drop_reconcile_pending(settled)
        parents = sorted({
            int(display.split('_', 1)[0]) for display, _, _ in unrecorded
        })[:RECONCILE_PARENT_LIMIT]
        if parents:
            # Never-allocated tasks are absent from a windowed query, so
            # read their parent by ID to keep accounting history whole.
            try:
                reconciled = timed(results, 'sacct_reconcile', collect_sacct,
                                   cluster=self.cluster, job_ids=parents)
            except Exception as e:
                results['phase_records']['sacct_reconcile'] = 0
                results['errors'].append(f"Reconcile lookup: {e}")
                logger.warning(
                    f"Reconcile lookup for {len(parents)} array job(s) "
                    f"failed, keeping their attempts queued: {e}")
            else:
                results['phase_records']['sacct_reconcile'] = len(reconciled)
                accounting_jobs += reconciled
                all_jobs += reconciled
                logger.info(
                    f"Reconciled {len(parents)} array job(s) "
                    "with unrecorded tasks")
            # Count failed lookups too, so less-tried attempts get the next slots.
            looked_up = set(parents)
            self.db.mark_reconcile_attempted(
                [attempt_key(*item) for item in unrecorded
                 if int(item[0].split('_', 1)[0]) in looked_up])
        # Anything the lookups did not resolve stays queued for the next
        # cycle; the resolved ones are dropped after history is written.
        return unrecorded

    def collect(self) -> Dict[str, Any]:
        """Run a collection cycle."""
        start_time = time.time()
        results = {
            'jobs_collected': 0,
            'accounts_updated': 0,
            'attempts_finished': 0,
            'reconciliation_backlog': 0,
            'reconcile_pending': 0,
            'phase_seconds': {},
            'phase_records': {},
            'errors': []
        }

        try:
            self.db.initialize()

            # Accounting first: the queue snapshot below is read afterwards, so a
            # job still listed for the same attempt is newer evidence than an
            # attempt accounting reports as ended.
            logger.info(f"Collecting jobs from last {self.lookback_hours} hours...")

            sacct_jobs = timed(results, 'sacct_window', collect_sacct,
                start_time=datetime.now() - timedelta(hours=self.lookback_hours),
                end_time=datetime.now(),
                # Include new requeue attempts, not only earlier terminal attempts.
                states=None,
                cluster=self.cluster
            )
            results['phase_records']['sacct_window'] = len(sacct_jobs)

            running_jobs = []
            if self.collect_running:
                running_jobs = timed(results, 'squeue', collect_running_jobs, cluster=self.cluster)
                results['phase_records']['squeue'] = len(running_jobs)

            # Reconcile stored active rows against the queue snapshot
            stale_jobs = []
            if self.collect_running:
                # squeue --states=all keeps reporting ended jobs, so only a live
                # entry proves the stored row is current. A terminal entry must
                # not hide a row that still needs its accounting evidence.
                live_job_ids = {parse_job_id(job.job_id) for job in running_jobs
                                if job.job_id
                                and normalize_job_state(job.state) not in SACCT_TERMINAL_STATES}
                db_active_job_ids = set(self.db.get_active_job_ids())
                stale_active_job_ids = sorted(db_active_job_ids - live_job_ids)
                results['reconciliation_backlog'] = len(stale_active_job_ids)

                if stale_active_job_ids:
                    logger.info(
                        f"Refreshing {len(stale_active_job_ids)} stale active jobs from sacct..."
                    )
                    stale_started = time.monotonic()
                    for offset in range(
                        0, len(stale_active_job_ids), SACCT_BATCH_SIZE
                    ):
                        stale_jobs.extend(collect_sacct(
                            cluster=self.cluster,
                            job_ids=stale_active_job_ids[
                                offset:offset + SACCT_BATCH_SIZE]
                        ))
                    results['phase_seconds']['sacct_stale'] = round(time.monotonic() - stale_started, 4)
                    results['phase_records']['sacct_stale'] = len(stale_jobs)

                all_jobs = running_jobs + sacct_jobs + stale_jobs
            else:
                all_jobs = sacct_jobs

            unallocated = [j for j in all_jobs if not j.job_id and j.raw_job_id and j.display_id]
            if unallocated:
                resolve_pending_array_jobs(
                    all_jobs,
                    self.db.get_known_array_allocations(
                        sorted({j.display_id for j in unallocated})))

            accounting_jobs = sacct_jobs + stale_jobs
            terminal_keys = {terminal_attempt_key(j) for j in accounting_jobs} - {None}
            live_keys = {live_attempt_key(j) for j in running_jobs} - {None}
            if terminal_keys & live_keys:
                # The queue was read after accounting, so a job listed for the same
                # attempt is live: a requeue, not an attempt that just ended.
                latest_accounting = {}
                for record in accounting_jobs:
                    if record.job_id and record.submit_time:
                        key = (record.display_id or record.job_id, record.job_id, record.submit_time)
                        previous = latest_accounting.get(key)
                        if previous is None or (record.accounting_id or 0) > (previous.accounting_id or 0):
                            latest_accounting[key] = record
                for record in running_jobs:
                    key = live_attempt_key(record)
                    latest = latest_accounting.get(key)
                    record.confirmed_live_requeue = bool(latest and terminal_attempt_key(latest))

            unrecorded: List[Tuple[str, Optional[int], Optional[datetime]]] = []
            if self.collect_running:
                unrecorded = self._reconcile_array_jobs(
                    results, running_jobs, accounting_jobs, all_jobs)
            timed(results, 'history_write', self.db.save_accounting_history, accounting_jobs)
            results['phase_records']['history_write'] = len(accounting_jobs)
            if unrecorded:
                still_missing = set(self.db.displays_missing_history(unrecorded))
                resolved = [attempt_key(*item) for item in unrecorded
                            if item not in still_missing]
                if resolved:
                    self.db.drop_reconcile_pending(resolved)
            if self.collect_running:
                results['reconcile_pending'] = self.db.count_reconcile_pending()
            self.db.remove_unallocated_jobs(accounting_jobs)
            results['attempts_finished'] = self.db.finish_unallocated_terminal_attempts(
                accounting_jobs, queue_is_current=self.collect_running)
            if results['attempts_finished']:
                logger.info(
                    f"Finished {results['attempts_finished']} requeued attempt(s) "
                    "that ended before allocating again"
                )
            all_jobs = latest_job_records(all_jobs)

            # Store the latest attempt in jobs; earlier states remain in history.
            count = timed(results, 'jobs_write', self.db.upsert_jobs, all_jobs)
            results['phase_records']['jobs_write'] = count
            results['jobs_collected'] = count
            results['stale_running_refreshed'] = len(stale_jobs)

            # Update account hierarchy
            accounts = list(set(j.account for j in all_jobs if j.account))
            self.db.update_account_hierarchy(accounts)
            results['accounts_updated'] = len(accounts)

            # Aggregate utilization for completed jobs
            try:
                jobs_to_aggregate = self.db.get_completed_jobs_needing_aggregation(
                    hours=self.lookback_hours
                )
                aggregated_count = 0

                for job_id in jobs_to_aggregate:
                    metrics = self.db.aggregate_job_utilization(job_id)
                    if not metrics:
                        continue
                    self.db.update_job_utilization(str(job_id), metrics)
                    aggregated_count += 1

                results['jobs_aggregated'] = aggregated_count
                if aggregated_count > 0:
                    logger.info(f"Aggregated utilization for {aggregated_count} jobs")
            except Exception as e:
                logger.error(f"Aggregation failed: {e}")
                results['errors'].append(f"Aggregation: {str(e)}")

            # Update metrics
            if self.metrics:
                duration = time.time() - start_time
                self.metrics.collection_duration.labels(cluster_name=self.cluster).set(duration)
                self.metrics.jobs_collected.labels(cluster_name=self.cluster).inc(count)
                self.metrics.reconciliation_backlog.labels(cluster_name=self.cluster).set(
                    results['reconciliation_backlog'])
                self.metrics.reconcile_pending.labels(cluster_name=self.cluster).set(
                    results['reconcile_pending'])
                for phase, seconds in results['phase_seconds'].items():
                    self.metrics.phase_seconds.labels(
                        cluster_name=self.cluster, phase=phase).set(seconds)
                for phase, records in results['phase_records'].items():
                    self.metrics.phase_records.labels(
                        cluster_name=self.cluster, phase=phase).set(records)
                self.metrics.update(self.cluster, self.database_stats())

            details = ' '.join(
                f"{phase}={results['phase_seconds'][phase]:.2f}s/"
                f"{results['phase_records'].get(phase, 0)}"
                for phase in results['phase_seconds'])
            logger.info(f"Collected {count} jobs in {time.time() - start_time:.2f}s ({details})")

        except Exception as e:
            logger.error(f"Collection failed: {e}")
            results['errors'].append(str(e))
        finally:
            self.db.close()

        return results

    def close(self) -> None:
        """Clean up resources."""
        self.db.close()


# ============================================================================
# Main
# ============================================================================

def main():
    parser = argparse.ArgumentParser(
        description='Slurm Job Exporter with database storage for Grafana',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --interval 300
  %(prog)s --lookback 48 --once

Environment Variables:
  SLURM_DB_HOST       MySQL host
  SLURM_DB_PORT       MySQL port (default: 3306)
  SLURM_DB_USER       MySQL user
  SLURM_DB_PASSWORD   MySQL password
  SLURM_DB_NAME       MySQL database name

Grafana Setup:
  1. Add the built-in MySQL datasource pointing to the monitoring database
  2. Use SQL queries to visualize job data

Example Queries:
  -- All jobs under 'ai' team:
  SELECT * FROM jobs WHERE account LIKE 'ai/%%'

  -- Aggregate by top-level account:
  SELECT account_l1, SUM(elapsed_seconds * num_gpus) as gpu_seconds
  FROM jobs GROUP BY account_l1
"""
    )

    parser.add_argument(
        '--port', '-p',
        type=int,
        default=9902,
        help='Prometheus metrics port (default: 9902)'
    )

    parser.add_argument(
        '--interval', '-i',
        type=int,
        default=300,
        help='Collection interval in seconds (default: 300)'
    )

    parser.add_argument(
        '--lookback',
        type=int,
        default=24,
        help='Hours of job history to collect (default: 24)'
    )

    parser.add_argument(
        '--cluster', '-c',
        default='',
        help='Cluster name (auto-detected if not set)'
    )

    parser.add_argument(
        '--once',
        action='store_true',
        help='Collect once and exit'
    )

    parser.add_argument(
        '--no-prometheus',
        action='store_true',
        help='Disable Prometheus metrics endpoint'
    )

    parser.add_argument(
        '--log-level',
        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        default='INFO',
        help='Logging level'
    )

    args = parser.parse_args()

    logging.getLogger().setLevel(getattr(logging, args.log_level))

    # Create collector
    collector = SlurmJobCollector(
        cluster=args.cluster,
        lookback_hours=args.lookback
    )

    if args.once:
        try:
            result = collector.collect()
            print(f"Collection complete: {result}")

            # Print database stats
            stats = collector.db.get_stats()
            print("\nDatabase stats:")
            for k, v in stats.items():
                print(f"  {k}: {v}")
            return 1 if result['errors'] else 0
        finally:
            collector.close()

    # Start Prometheus endpoint
    if not args.no_prometheus and PROMETHEUS_AVAILABLE:
        try:
            start_http_server(args.port)
            logger.info(f"Prometheus metrics on port {args.port}")
        except OSError as e:
            logger.warning(f"Could not start Prometheus server: {e}")

    # Handle signals
    stop_event = threading.Event()

    def signal_handler(signum, frame):
        logger.info("Shutting down...")
        stop_event.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Collection loop
    logger.info(f"Starting collection loop (interval: {args.interval}s)")

    while not stop_event.is_set():
        collector.collect()
        stop_event.wait(args.interval)

    logger.info("Exporter stopped")
    return 0


if __name__ == '__main__':
    sys.exit(main())
