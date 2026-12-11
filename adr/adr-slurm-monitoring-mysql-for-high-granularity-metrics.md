# Use MySQL for detailed Slurm monitoring

## Context

Operators need to investigate individual Slurm jobs by job ID, user, account,
state, node, and resource usage. Grafana needs both recent utilization samples
and enough history to explain how a job ended.

Prometheus works well for node health, exporter health, and aggregate job counts.
Per-job history is different: every new job ID creates new time series, and a
job that runs on several nodes can create a series for each job and node pair.
For example, 50,000 jobs per day would create 50,000 series for a single
per-job metric. If every job touched all nodes, that could rise to 400,000 series
on an eight-node cluster or 50 million on a 1,000-node cluster. These are
illustrative upper bounds, not expected counts. Multiple metrics and additional
labels can increase the total further.

## Options considered

1. **Store detailed job data in Prometheus.** This keeps data in one monitoring
   system, but job IDs and array tasks create considerable series churn and
   increase retention and query costs.
2. **Store detailed job data in MySQL.** Grafana can filter and aggregate job
   records with SQL, while Prometheus continues to serve operational metrics.
   This adds a database to operate and requires retention and query tuning.
3. **Keep only aggregate metrics.** This has the lowest storage cost, but it
   cannot answer questions about a particular job or attempt.

We also considered alternatives for *collecting* the data. These do not require
changing the storage decision:

- [DCGM with Slurm job mappings](https://github.com/NVIDIA/dcgm-exporter/blob/4.8.4/internal/pkg/transformation/hpc.go)
  can associate GPU metrics with allocations. When jobs share a device, the same
  device sample can be attributed to each job rather than isolated per job.
  Using it here would require a reliable mapping lifecycle and MySQL ingestion.
- [Cgroup-based collection](https://github.com/treydock/cgroup_exporter/blob/master/README.md)
  can supply CPU and memory measurements. It would need validation across cgroup
  versions and Slurm job and step layouts. Publishing a separate Prometheus
  series for every job would still have the cardinality cost described above.
- [NVML per-process utilization samples](https://docs.nvidia.com/deploy/nvml-api/latest/api/group__nvmlDeviceQueries.html)
  are a promising alternative for NVIDIA GPU activity over time. The current
  collector uses process-lifetime accounting averages, which can remain high
  after a process becomes idle. In a live active-then-idle test, the recent
  utilization API fell to zero while the accounting average remained elevated.
  Adopting it would require choosing a polling and aggregation interval, handling
  missing or unsupported samples and short-lived processes, and defining how to
  combine processes that share a GPU. GPU memory activity and allocated GPU
  memory also need separate definitions.

## Decision

Store detailed job records and utilization samples in MySQL, and query them from
Grafana. Keep Prometheus for node and service telemetry and aggregate job metrics.
This preserves per-job investigation without making every job ID a Prometheus
label. The current MySQL-backed GPU collector uses NVML and supports NVIDIA GPUs.

Collection and storage remain separate choices. For example, the existing
[AMD prolog](../playbooks/roles/slurm/files/amd_prolog.sh) and
[epilog](../playbooks/roles/slurm/files/amd_epilog.sh) maintain GPU-to-job mapping
files; an AMD exporter uses those mappings to label its Prometheus metrics. That
path does not populate the MySQL GPU utilization table. A future collector could
use DCGM or cgroups while retaining MySQL for detailed history.

The related [accounting ADR](./adr-slurm-monitoring-accounting.md) explains how
array tasks, requeues, database connections, and retention are handled.

## Consequences and limits

- MySQL provides indexed job-history queries, but sample volume, query plans,
  database capacity, and compaction need monitoring as a cluster grows.
- Managed MySQL adds a deployment and operational dependency. The original
  deployment estimate was an additional 15–20 minutes without Slurm HA; actual
  time depends on the environment.
- The compute exporter normally discovers job processes with `squeue` and
  `scontrol listpids`. Its cgroup fallback can map `job_<id>` directories, but
  not the SLUID-named cgroup layout observed on the validation cluster. If the
  Slurm lookup fails for a job on that layout, some or all of its samples can be
  missed. A warning identifies the unsupported fallback layout.
- The exporter uses a job cgroup CPU counter when it can locate that cgroup.
  Missing process discovery can also prevent the counter from being located; it
  should not be assumed that CPU measurements are always available in that case.
- The deployed NVIDIA path has been exercised with positive job-level GPU samples.
  Representative multi-node workloads and production-scale database performance
  still need validation.
