# GPUEXP-792: Preserve Slurm job history and release database connections

## Context

The job exporter needs to report array tasks and the state of each job attempt.
An array task is displayed as a value such as `123_4`, but utilization samples
use a numeric Slurm allocation ID. Requeues add another complication: the same
task can have multiple attempts, each with its own outcome.

Compute-node exporters also need to write samples without holding a database
connection open between collections. A connection per idle exporter can exhaust
the connection limit on a large cluster.

## Decision

Keep detailed job history and samples in MySQL, and use Prometheus for service
health and aggregate metrics. The storage alternatives are described in the
[MySQL monitoring ADR](./adr-slurm-monitoring-mysql-for-high-granularity-metrics.md).
This design targets fresh deployments.

### Job identity and history

The `jobs` table represents the latest known attempt for a numeric allocation
ID. It also stores the display ID so an array task can be identified by its
`array_task` name. `job_accounting_history` retains ended attempts separately,
including the Slurm accounting DBIndex, display ID, user, account, state, exit
code, and timestamps. Full state names preserve outcomes such as `PREEMPTED` and
`NODE_FAIL` when Slurm reports them.

An array task that never receives an allocation has no numeric allocation ID of
its own. It appears in the queue while observed and can be stored in accounting
history with a `NULL` allocation ID; it does not need a `jobs` row. Several such
siblings can share an accounting record, so history uses both DBIndex and display
ID to distinguish them.

A time-windowed `sacct` query can omit cancelled array tasks that never started.
Before replacing the queue snapshot, the exporter adds each vanished array
task's identity to a reconciliation backlog. It then checks a bounded
batch of entries, starting with those tried the fewest times. For tasks still
missing terminal history, it queries `sacct` by array parent ID.

A failed lookup counts as an attempt. The affected entries stay queued for
retry, and the exporter continues writing the accounting records it already
collected. It removes entries once history confirms the attempt and prunes
unresolved entries after seven days, with a warning and a counter.

This is not a guarantee of complete history. An array submitted and cancelled
while the exporter is down may disappear from Slurm's queue before it is ever
observed. The exporter also cannot recover records already removed from Slurm
accounting. Attempts that share an allocation ID and the same second-resolution
submission time are not always distinguishable by the current reconciliation key.

### Utilization and database connections

Compute exporters collect samples in memory, then open a database connection
only when there are rows to write. They write batches of up to 500 rows and close
the connection after each collection, including on failure. Writes are staggered
and use jitter to spread load, but there is no cluster-wide connection limit or
durable sample buffer. A failed write can therefore leave gaps in utilization.
The controller exporter likewise closes its connection after each cycle. Other
services that use the same database account manage their own connections.

Completed-job summaries use samples within the attempt's start and end times.
The exporter tracks a sample watermark so late inserts can update a summary.
CPU and memory values repeated on multiple GPU rows are deduplicated by host and
timestamp. Unavailable CPU counter and NVML accounting readings are kept empty
rather than treated as zero.
One-second timestamps cannot perfectly separate attempts that overlap within the
same second; changing old samples in place requires resetting the watermark.

### Queries and retention

The fresh schema includes indexes for host and timestamp queries on
`job_utilization`, end-time and reporting queries on `jobs`, and attempt and
retention queries on history. Further indexes should be driven by query plans on
representative data.

The compactor deletes old records in batches. The defaults retain jobs and
history for 90 days and utilization samples for 30 days. Table rebuilding is
disabled by default; `OPTIMIZE` requires explicit opt-in. Deleting rows makes
space available for reuse, but does not necessarily reduce the database file size.
Archives use the existing backup policy or native logical dumps and should be
verified with an isolated restore before relying on them.

## Consequences and validation

The design supports per-job investigation without creating a Prometheus series for
every job, but it adds storage and database operations. MySQL-backed GPU samples
currently cover NVIDIA devices through NVML; the CPU/memory fallback does not
measure AMD or Intel GPU utilization.

Live tests have exercised running and cancelled arrays, requeue handling, CPU
samples, schema indexes, and connection behavior on a small cluster. They do not
establish behavior at production scale or cover every Slurm failure mode.
