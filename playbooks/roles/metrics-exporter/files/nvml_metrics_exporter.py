#!/usr/bin/env python3
"""
NVML/CPU Metrics Exporter for Slurm Jobs

Collects per-job CPU, memory, and GPU utilization and stores it in central MySQL.
Only node-level metrics exported to Prometheus to avoid cardinality explosion.
Runs on each compute node when Slurm job monitoring is enabled.

Environment Variables:
    CPU_ONLY_MODE           - Set to "true" for nodes without NVIDIA GPUs (default: false)
    SCONTROL_PATH           - Path to scontrol binary
    METRICS_PORT            - Prometheus metrics port (default: 9800)
    SCRAPE_INTERVAL         - Metrics collection interval in seconds (default: 15)

    # MySQL database
    SLURM_DB_HOST           - MySQL host (required)
    SLURM_DB_PORT           - MySQL port (default: 3306)
    SLURM_DB_USER           - MySQL user (default: slurm)
    SLURM_DB_PASSWORD       - MySQL password (required)
    SLURM_DB_NAME           - MySQL database name (default: slurm_jobs)
    SLURM_NVML_DB_INTERVAL  - Database write interval in seconds (default: 60)
"""

import os
import time
import random
import socket
import signal
import sys
import logging
import psutil
import subprocess
import re
import platform
import json
import glob
from datetime import datetime
from prometheus_client import start_http_server, Gauge, Counter

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def positive_interval(name, default):
    value = int(os.getenv(name, default))
    if value <= 0:
        raise ValueError(f"{name} must be a positive number of seconds")
    return value


# Configuration from environment
CPU_ONLY_MODE = os.getenv("CPU_ONLY_MODE", "false").lower() == "true"
SCONTROL_PATH = os.getenv("SCONTROL_PATH")
METRICS_PORT = int(os.getenv("METRICS_PORT", "9800"))
SCRAPE_INTERVAL = positive_interval("SCRAPE_INTERVAL", "15")
DB_WRITE_INTERVAL = positive_interval("SLURM_NVML_DB_INTERVAL", "60")
LISTPIDS_RETRY_SECONDS = float(os.getenv("LISTPIDS_RETRY_SECONDS", "1"))

# Global state
cluster_name = "none"
hostname = socket.gethostname()
db_adapter = None
# Jobs already reported as undiscoverable through scontrol listpids.
_pids_missing_warned = set()

# Conditional NVML import
NVML_AVAILABLE = False
if not CPU_ONLY_MODE:
    try:
        import pynvml
        NVML_AVAILABLE = True
    except ImportError:
        logger.warning("pynvml not available, falling back to CPU_ONLY_MODE")
        CPU_ONLY_MODE = True

logger.info(f"SCONTROL_PATH: {SCONTROL_PATH}")
logger.info(f"CPU_ONLY_MODE: {CPU_ONLY_MODE}")
logger.info(f"NVML_AVAILABLE: {NVML_AVAILABLE}")
logger.info(f"METRICS_PORT: {METRICS_PORT}")
logger.info(f"SCRAPE_INTERVAL: {SCRAPE_INTERVAL}s")
logger.info(f"DB_WRITE_INTERVAL: {DB_WRITE_INTERVAL}s")

try:
    from db_adapter_compute import get_adapter
    db_adapter = get_adapter()
    logger.info("Database adapter initialized for utilization storage")
except ImportError as e:
    logger.error(f"Could not import db_adapter_compute: {e}")
    logger.error("Database storage is required. Exiting.")
    sys.exit(1)
except Exception as e:
    logger.error(f"Could not configure database: {e}")
    logger.error("Database storage is required. Exiting.")
    sys.exit(1)


# Keep shutdown cleanup explicit because this script owns both NVML and DB handles.
def signal_handler(signum, frame):
    """Handle shutdown signals gracefully."""
    logger.info("Shutting down...")
    if NVML_AVAILABLE and not CPU_ONLY_MODE:
        try:
            pynvml.nvmlShutdown()
        except Exception as e:
            logger.debug(f"Error during NVML shutdown: {e}")
    if db_adapter:
        try:
            db_adapter.close()
        except Exception as e:
            logger.debug(f"Error closing database: {e}")
    sys.exit(0)


# =============================================================================
# Prometheus Metrics - Node level only (bounded cardinality)
# =============================================================================

# Collection metrics
collection_duration_seconds = Gauge(
    "nvml_collection_duration_seconds",
    "Time spent collecting metrics",
    ["cluster_name", "hostname"]
)

db_writes_total = Counter(
    "nvml_db_writes_total",
    "Total number of utilization samples confirmed written to the database",
    ["cluster_name", "hostname"]
)

gpu_metric_errors_total = Counter(
    "nvml_gpu_metric_errors_total",
    "NVML could not report GPU utilization for a process",
    ["cluster_name", "hostname"]
)
slurm_commands_total = Counter(
    "nvml_slurm_commands_total",
    "Slurm client commands invoked by the compute node exporter",
    ["cluster_name", "hostname", "command"]
)
slurm_discovery_duration_seconds = Gauge(
    "nvml_slurm_discovery_duration_seconds",
    "Time spent resolving local jobs through squeue and scontrol",
    ["cluster_name", "hostname"]
)
db_write_errors_total = Counter(
    "nvml_db_write_errors_total",
    "Total number of utilization samples not confirmed written to the database",
    ["cluster_name", "hostname"]
)


def get_cluster_name():
    """Extract cluster name from SLURM node features or metadata."""
    cluster = "none"
    try:
        gpu_host = platform.node().split('.')[0]

        if not SCONTROL_PATH:
            logger.error("SCONTROL_PATH not set")
            return cluster

        scontrol_output = subprocess.check_output(
            [SCONTROL_PATH, "show", f"node={gpu_host}", "-o", "--json"],
            universal_newlines=True,
            timeout=30
        )
        slurm_node_data = json.loads(scontrol_output)

        features = slurm_node_data['nodes'][0].get('features', [])
        logger.debug(f"Node features: {features}")

        if isinstance(features, list):
            for feature in features:
                if '__' in feature:
                    cluster = feature.split("__")[1]
                    break
            if cluster == "none" and len(features) > 0:
                cluster = features[0]
        elif isinstance(features, str):
            cluster = features

    except subprocess.CalledProcessError as e:
        logger.error(f"Error running scontrol: {e}")
    except subprocess.TimeoutExpired:
        logger.error("scontrol command timed out")
    except (json.JSONDecodeError, KeyError, IndexError) as e:
        logger.error(f"Error parsing scontrol output: {e}")

    return cluster.strip() if cluster else "none"


def record_slurm_command(command):
    """Count a Slurm client invocation; fleet cost is nodes x commands."""
    slurm_commands_total.labels(cluster_name=cluster_name, hostname=hostname,
                                command=command).inc()


def get_slurm_job_id_from_scontrol(pid):
    """Get SLURM job ID for a given PID using scontrol pidinfo."""
    try:
        if not SCONTROL_PATH:
            return "none"

        record_slurm_command("pidinfo")
        result = subprocess.run(
            [SCONTROL_PATH, "pidinfo", str(pid)],
            capture_output=True,
            text=True,
            check=True,
            timeout=10
        )
        output = result.stdout.strip()
        match = re.search(r"Slurm JobId=(\d+)", output)
        if match:
            return match.group(1)
        return "none"
    except subprocess.CalledProcessError:
        return "none"
    except subprocess.TimeoutExpired:
        return "none"


_cgroup_layout_warned = False


def report_unmappable_cgroup_layout():
    """Say once that this image's job cgroups carry no Slurm job identifier.

    Some images nest the job cgroups under an opaque SLUID instead of
    ``job_<id>``, and nothing on the node maps those directories to a Slurm job
    without root-readable evidence. Returning silently would look like "no jobs
    are running", so the fallback states that it cannot recover the job.
    """
    global _cgroup_layout_warned
    if _cgroup_layout_warned:
        return
    scopes = sorted(path for path in glob.glob('/sys/fs/cgroup/system.slice/slurmstepd.scope/*')
                    if os.path.isdir(path))
    if not scopes:
        return
    _cgroup_layout_warned = True
    logger.warning(
        "cgroup job layout is not job_<id> (found: %s); cannot map PIDs to Slurm "
        "jobs from cgroups, relying on scontrol listpids",
        ', '.join(scopes[:3]))


def get_slurm_job_pids_from_cgroups():
    """Discover SLURM job PIDs from cgroup filesystem (v1 and v2).

    Every directory that matches a job is merged, so a job with several steps
    contributes the processes of all of them. Used to fill gaps when the Slurm
    commands omit a job rather than to replace them. Returns an empty mapping
    when the layout carries no job identifier; see
    report_unmappable_cgroup_layout() for the diagnostic.
    """
    job_pids = {}

    cgroup_patterns = [
        "/sys/fs/cgroup/system.slice/slurmstepd.scope/job_*/",
        "/sys/fs/cgroup/system.slice/slurmstepd.scope/job_*/step_*/",
        "/sys/fs/cgroup/memory/slurm/uid_*/job_*/",
        "/sys/fs/cgroup/cpuacct/slurm/uid_*/job_*/",
        "/sys/fs/cgroup/cpu,cpuacct/slurm/uid_*/job_*/",
        "/sys/fs/cgroup/freezer/slurm/uid_*/job_*/",
        "/sys/fs/cgroup/*/slurm_*/job_*/",
    ]

    for pattern in cgroup_patterns:
        for job_path in glob.glob(pattern):
            job_id_match = re.search(r'job_(\d+)', job_path)
            if not job_id_match:
                continue
            job_id = job_id_match.group(1)
            pids = job_pids.setdefault(job_id, set())

            for procs_file in ['cgroup.procs', 'tasks']:
                procs_path = os.path.join(job_path, procs_file)
                if not os.path.exists(procs_path):
                    continue
                try:
                    with open(procs_path, 'r') as processes:
                        found = {
                            int(line) for line in processes
                            if line.strip().isdigit()
                        }
                except (IOError, PermissionError):
                    continue
                if found:
                    pids |= found
                    logger.debug(
                        f"Discovered {len(found)} PIDs for job {job_id} "
                        f"from {job_path}")
                    break

    if not job_pids:
        report_unmappable_cgroup_layout()
    return {job_id: sorted(pids) for job_id, pids in job_pids.items() if pids}


def get_slurm_jobs_from_squeue():
    """Get jobs running on this node via squeue."""
    job_pids = {}
    short_hostname = hostname.split('.')[0]

    try:
        if SCONTROL_PATH:
            squeue_path = os.path.join(os.path.dirname(SCONTROL_PATH), "squeue")
        else:
            squeue_path = "squeue"

        record_slurm_command("squeue")
        result = subprocess.run(
            [squeue_path, "-w", short_hostname, "-h", "--array", "-o", "%A"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30
        )

        job_ids = [jid.strip() for jid in result.stdout.strip().split('\n') if jid.strip()]
        logger.debug(f"squeue reported {len(job_ids)} jobs on {short_hostname}")

        for job_id in job_ids:
            job_pids[job_id] = get_pids_for_job(job_id)

    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return job_pids

    # listpids reports nothing while a step is still starting, or when the command
    # times out. One retry after a short pause recovers most of those tasks.
    missing = [job_id for job_id, pids in job_pids.items() if not pids]
    if missing:
        time.sleep(LISTPIDS_RETRY_SECONDS)
        for job_id in missing:
            job_pids[job_id] = get_pids_for_job(job_id)
            if job_pids[job_id]:
                logger.debug(f"scontrol listpids found PIDs for job {job_id} on retry")
            elif job_id in _pids_missing_warned:
                logger.debug(f"scontrol listpids still reports no PIDs for job {job_id}")
            else:
                _pids_missing_warned.add(job_id)
                logger.warning(f"scontrol listpids reports no PIDs for job {job_id}")
    _pids_missing_warned.intersection_update(job_pids)

    return job_pids


def get_pids_for_job(job_id):
    """Get all PIDs for a SLURM job using scontrol listpids."""
    pids = []

    if not SCONTROL_PATH:
        return pids

    try:
        record_slurm_command("listpids")
        result = subprocess.run(
            [SCONTROL_PATH, "listpids", str(job_id)],
            capture_output=True,
            text=True,
            timeout=10
        )

        for line in result.stdout.strip().split('\n')[1:]:
            parts = line.split()
            if parts:
                try:
                    pid = int(parts[0])
                    if pid > 0:
                        pids.append(pid)
                except ValueError:
                    continue

    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass

    logger.debug(f"scontrol listpids found {len(pids)} PIDs for job {job_id}")
    return pids


def discover_job_pids():
    """Discover all SLURM job PIDs on this node."""
    started = time.monotonic()
    try:
        return _discover_job_pids()
    finally:
        slurm_discovery_duration_seconds.labels(
            cluster_name=cluster_name, hostname=hostname).set(time.monotonic() - started)


def _discover_job_pids():
    job_pids = get_slurm_jobs_from_squeue()

    if not job_pids:
        # The Slurm lookup produced nothing at all; use the cgroup tree instead.
        job_pids = get_slurm_job_pids_from_cgroups()
    else:
        missing = [job_id for job_id, pids in job_pids.items() if not pids]
        if missing:
            # Slurm can omit one job while others resolve. Fill those gaps from the
            # cgroup tree, which still lists every step of every local job.
            from_cgroups = get_slurm_job_pids_from_cgroups()
            recovered = [job_id for job_id in missing if from_cgroups.get(job_id)]
            for job_id in recovered:
                job_pids[job_id] = from_cgroups[job_id]
            job_pids = {job_id: pids for job_id, pids in job_pids.items() if pids}
            logger.debug(
                f"Recovered {len(recovered)} of {len(missing)} jobs missing from scontrol listpids")

    logger.debug(f"Discovered {len(job_pids)} SLURM jobs with local PIDs")
    return job_pids


# GPU Vendor Constants
GPU_VENDOR_CPU_ONLY = 0
GPU_VENDOR_NVIDIA = 1
GPU_VENDOR_AMD = 2
GPU_VENDOR_INTEL = 3

# System resources for percentage calculations
TOTAL_MEMORY = psutil.virtual_memory().total
CPU_COUNT = psutil.cpu_count()

# Track previous cgroup counters for rate calculation.
_prev_cpu_times = {}
# Jobs already reported as having no readable CPU cgroup counter.
_cpu_counter_warned = set()


def get_job_cpu_counter(job_id, pids):
    """Read the cumulative CPU counter from the job's cgroup (v1 or v2)."""
    paths = []
    for pid in pids:
        try:
            with open(f'/proc/{pid}/cgroup', 'r') as f:
                for line in f:
                    hierarchy, controllers, cgroup = line.strip().split(':', 2)
                    parts = cgroup.strip('/').split('/')
                    if hierarchy == '0' and not controllers and 'slurmstepd.scope' in parts:
                        index = parts.index('slurmstepd.scope')
                        if len(parts) > index + 1:
                            paths.append(os.path.join('/sys/fs/cgroup', *parts[:index + 2], 'cpu.stat'))
        except (OSError, ValueError):
            continue
    patterns = [
        f"/sys/fs/cgroup/system.slice/slurmstepd.scope/job_{job_id}/cpu.stat",
        f"/sys/fs/cgroup/cpuacct/slurm/uid_*/job_{job_id}/cpuacct.usage",
        f"/sys/fs/cgroup/cpu,cpuacct/slurm/uid_*/job_{job_id}/cpuacct.usage",
    ]
    for pattern in patterns:
        paths.extend(glob.glob(pattern))
    for path in dict.fromkeys(paths):
        try:
            stat = os.stat(os.path.dirname(path))
            with open(path, 'r') as f:
                if path.endswith('cpu.stat'):
                    values = dict(line.split() for line in f if line.strip())
                    seconds = int(values['usage_usec']) / 1_000_000
                else:
                    seconds = int(f.read().strip()) / 1_000_000_000
            return (stat.st_dev, stat.st_ino), seconds
        except (OSError, ValueError, KeyError):
            logger.debug("Could not read job CPU counter from %s", path)
    return None


def get_job_cpu_percent(job_id, pids):
    """Calculate CPU utilization from the cumulative job cgroup counter.

    Returns CPU% where 100% = 1 full CPU core utilized.
    Multi-core jobs can exceed 100% (e.g., 400% = 4 cores fully utilized).
    """
    counter = get_job_cpu_counter(job_id, pids)
    if counter is None:
        _prev_cpu_times.pop(job_id, None)
        if job_id in _cpu_counter_warned:
            logger.debug("Still no readable CPU cgroup counter for job %s", job_id)
        else:
            _cpu_counter_warned.add(job_id)
            logger.warning("No readable CPU cgroup counter for job %s; cpu_util stays empty", job_id)
        return None
    _cpu_counter_warned.discard(job_id)

    identity, current_cpu_seconds = counter
    current_time = time.monotonic()
    previous = _prev_cpu_times.get(job_id)
    _prev_cpu_times[job_id] = (identity, current_cpu_seconds, current_time)
    if previous is None:
        return None
    prev_identity, prev_cpu, prev_time = previous
    elapsed = current_time - prev_time
    if identity != prev_identity or current_cpu_seconds < prev_cpu or elapsed <= 0:
        return None
    return round((current_cpu_seconds - prev_cpu) / elapsed * 100, 1)


def get_memory_percent(mem_bytes):
    """Calculate memory utilization as percentage of total system memory.

    Three decimals, because one is below the noise floor on multi-TB nodes: a
    1 GB job on a 2 TB node is 0.05% and would otherwise round to zero.
    """
    if TOTAL_MEMORY > 0:
        return round((mem_bytes / TOTAL_MEMORY) * 100, 3)
    return 0.0


def get_process_memory_bytes(pid):
    """Get RSS memory in bytes for a process."""
    try:
        proc = psutil.Process(pid)
        return proc.memory_info().rss
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return 0


def cleanup_stale_jobs(active_job_ids):
    """Remove tracking data for jobs that are no longer running."""
    global _prev_cpu_times
    stale_jobs = set(_prev_cpu_times.keys()) - set(active_job_ids)
    for job_id in stale_jobs:
        del _prev_cpu_times[job_id]
    _cpu_counter_warned.intersection_update(active_job_ids)
    if stale_jobs:
        logger.debug(f"Cleaned up {len(stale_jobs)} stale job entries")


def highest_reading(*values):
    """Highest measured value, ignoring readings NVML could not provide."""
    measured = [value for value in values if value is not None]
    return max(measured) if measured else None


def get_gpu_metrics(handle, pid):
    """Get GPU metrics for a process. Returns (gpu_util, gpu_mem_util).

    Returns (None, None) when NVML cannot answer, so an unavailable measurement
    is stored as empty instead of being reported as an idle GPU.
    """
    try:
        stats = pynvml.nvmlDeviceGetAccountingStats(handle, pid)
        meminfo = pynvml.nvmlDeviceGetMemoryInfo(handle)
        gpu_mem_util = max(
            round((stats.maxMemoryUsage / meminfo.total) * 100),
            stats.memoryUtilization
        )
        return stats.gpuUtilization, gpu_mem_util
    except pynvml.NVMLError as error:
        gpu_metric_errors_total.labels(cluster_name=cluster_name, hostname=hostname).inc()
        logger.debug(f"NVML GPU metrics unavailable for pid {pid}: {error}")
        return None, None


def collect_utilization_sample(samples, job_id, gpu_idx, gpu_percent, gpu_mem_percent,
                               cpu_percent, mem_bytes, mem_percent, gpu_vendor, timestamp=None):
    """Keep this collection's rows in memory until hardware discovery completes.

    One collection is one observation, so every row it emits shares a timestamp.
    """
    if job_id == "none":
        return
    observed_at = timestamp if timestamp is not None else datetime.now()
    samples.append((job_id, observed_at.isoformat(), hostname, gpu_idx, gpu_vendor,
                    gpu_percent, gpu_mem_percent, cpu_percent, mem_bytes, mem_percent))


def flush_utilization_samples(samples):
    """Write at most 500 rows per statement, reusing one connection for the cycle."""
    written = 0
    batch_size = 500
    try:
        for offset in range(0, len(samples), batch_size):
            batch = samples[offset:offset + batch_size]
            db_adapter.executemany("""
                INSERT INTO job_utilization
                (job_id, timestamp, hostname, gpu_index, gpu_vendor, gpu_util, gpu_mem_util, cpu_util, mem_util_bytes, mem_util_percent)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, batch).close()
            written += len(batch)
            db_writes_total.labels(cluster_name=cluster_name, hostname=hostname).inc(len(batch))
        return True
    except Exception as e:
        logger.warning(f"Database batch failed; unconfirmed samples discarded until next collection: {e}")
        db_write_errors_total.labels(cluster_name=cluster_name, hostname=hostname).inc(len(samples) - written)
        return False


def export_metrics_gpu(samples):
    """Export metrics for NVIDIA GPU nodes."""
    observed_at = datetime.now()
    try:
        device_count = pynvml.nvmlDeviceGetCount()
    except pynvml.NVMLError as e:
        logger.error(f"Failed to get GPU device count for job accounting: {e}")
        return

    # Track metrics per job
    # Structure: {job_id: {
    #   'gpus': {gpu_idx: (gpu_util, gpu_mem_util)},
    #   'pids_seen': set()
    # }}
    job_metrics = {}
    # A process using several devices is one Slurm lookup, not one per device.
    job_ids_by_pid = {}

    for gpu_idx in range(device_count):
        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(gpu_idx)
            processes = pynvml.nvmlDeviceGetComputeRunningProcesses(handle)
        except pynvml.NVMLError:
            continue

        logger.debug(f"GPU {gpu_idx} has {len(processes)} compute processes")

        for proc_info in processes:
            pid = proc_info.pid
            if pid not in job_ids_by_pid:
                job_ids_by_pid[pid] = get_slurm_job_id_from_scontrol(pid)
            job_id = job_ids_by_pid[pid]
            if job_id == "none":
                logger.debug(f"PID {pid} is not associated with a Slurm job")
                continue

            gpu_util, gpu_mem_util = get_gpu_metrics(handle, pid)

            if job_id not in job_metrics:
                job_metrics[job_id] = {
                    'gpus': {},
                    'pids_seen': set()
                }

            previous_reading = job_metrics[job_id]['gpus'].get(gpu_idx)
            job_metrics[job_id]['gpus'][gpu_idx] = (
                highest_reading(
                    previous_reading[0] if previous_reading else None,
                    gpu_util),
                highest_reading(
                    previous_reading[1] if previous_reading else None,
                    gpu_mem_util),
            )

            job_metrics[job_id]['pids_seen'].add(pid)

    job_pids = discover_job_pids()
    for job_id, data in job_metrics.items():
        pids = data['pids_seen'] | set(job_pids.get(job_id, []))
        total_mem_bytes = sum(get_process_memory_bytes(pid) for pid in pids)
        cpu_percent = get_job_cpu_percent(job_id, pids)
        mem_percent = get_memory_percent(total_mem_bytes)

        for gpu_idx, (gpu_util, gpu_mem_util) in data['gpus'].items():
            collect_utilization_sample(
                samples, job_id, gpu_idx, gpu_util, gpu_mem_util,
                cpu_percent, total_mem_bytes, mem_percent, GPU_VENDOR_NVIDIA, observed_at
            )

    for job_id, pids in job_pids.items():
        if job_id in job_metrics:
            continue

        total_mem_bytes = 0
        for pid in pids:
            total_mem_bytes += get_process_memory_bytes(pid)

        cpu_percent = get_job_cpu_percent(job_id, pids)
        mem_percent = get_memory_percent(total_mem_bytes)
        collect_utilization_sample(
            samples, job_id, -1, 0, 0,
            cpu_percent, total_mem_bytes, mem_percent, GPU_VENDOR_CPU_ONLY, observed_at
        )

    cleanup_stale_jobs(set(job_metrics.keys()) | set(job_pids.keys()))


def export_metrics_cpu_only(samples):
    """Export CPU/memory metrics for AMD/CPU-only nodes."""
    observed_at = datetime.now()
    job_pids = discover_job_pids()

    if not job_pids:
        logger.debug("No SLURM jobs found on this node")
        cleanup_stale_jobs([])
        return

    total_pids = sum(len(pids) for pids in job_pids.values())
    logger.debug(f"Found {len(job_pids)} jobs with {total_pids} total PIDs")

    for job_id, pids in job_pids.items():
        # Aggregate metrics across all PIDs for this job
        total_mem_bytes = 0
        for pid in pids:
            total_mem_bytes += get_process_memory_bytes(pid)

        # Calculate percentages
        cpu_percent = get_job_cpu_percent(job_id, pids)
        mem_percent = get_memory_percent(total_mem_bytes)

        # Write one row per job (gpu_idx=-1 for CPU-only)
        collect_utilization_sample(samples, job_id, -1, 0, 0, cpu_percent, total_mem_bytes,
                                   mem_percent, GPU_VENDOR_CPU_ONLY, observed_at)

    # Cleanup tracking for jobs no longer running
    cleanup_stale_jobs(job_pids.keys())


def export_metrics():
    """Collect locally, then briefly connect to write the collection in batches."""
    samples = []
    start_time = time.monotonic()
    try:
        if CPU_ONLY_MODE:
            export_metrics_cpu_only(samples)
        else:
            export_metrics_gpu(samples)
        return flush_utilization_samples(samples)
    finally:
        samples.clear()
        db_adapter.close()
        duration = time.monotonic() - start_time
        collection_duration_seconds.labels(cluster_name=cluster_name, hostname=hostname).set(duration)


def next_collection_time(initial=False):
    """Spread starts across the full interval and jitter every later collection."""
    if initial:
        delay = random.uniform(0, DB_WRITE_INTERVAL)
    else:
        delay = DB_WRITE_INTERVAL + random.uniform(0, DB_WRITE_INTERVAL * 0.1)
    return time.monotonic() + delay


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    cluster_name = get_cluster_name()
    logger.info(f"Cluster name: {cluster_name}")
    logger.info(f"Hostname: {hostname}")

    logger.info(f"Starting metrics server on port {METRICS_PORT}")
    start_http_server(METRICS_PORT)

    if not CPU_ONLY_MODE and NVML_AVAILABLE:
        try:
            pynvml.nvmlInit()
            logger.info("NVML initialized successfully")
        except pynvml.NVMLError as e:
            logger.error(f"Failed to initialize NVML: {e}")
            logger.info("Falling back to CPU_ONLY_MODE")
            CPU_ONLY_MODE = True

    # The endpoint is already available while waiting for this node's first write.
    next_db_write = next_collection_time(initial=True)

    try:
        while True:
            if time.monotonic() >= next_db_write:
                try:
                    if export_metrics():
                        logger.debug("Wrote utilization samples to database")
                except Exception as e:
                    logger.error(f"Error exporting metrics: {e}")
                finally:
                    # Schedule after success or failure; never retry in a tight loop.
                    next_db_write = next_collection_time()
            time.sleep(min(SCRAPE_INTERVAL, max(0, next_db_write - time.monotonic())))
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        signal_handler(None, None)
