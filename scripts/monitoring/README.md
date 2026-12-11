# Monitoring scripts

Tools for monitoring service usage, capacity sizing, and exporter validation.

- `service_usage_stats.sh` samples CPU and memory for one or more systemd services; use `--help` for options.
- `controller_baseline_sizing.py` estimates controller capacity from service usage CSV data.
- `monitoring_node_sizing.py` estimates monitoring capacity from Prometheus and Grafana metrics.
- `exporter_usage_stats.sh <service_name> <output.csv>` records systemd CPU and memory usage for a service over 24 hours.
- `ping.sh <host>` checks RDMA interface reachability for a remote host.
- `prometheus_usage_stats.sh` prints local Prometheus TSDB size, ingestion, and growth information.
- `test_slurm_exporters.sh` creates Slurm accounting, job, user, and reservation data for exporter testing.

`prometheus_usage_stats.sh` assumes Prometheus is reachable at `http://localhost:9090`. `test_slurm_exporters.sh` changes Slurm state by creating test objects and jobs, so run it only in an approved test environment.

Legacy workload submissions record job identities and created reservations in
`~/.slurm-exporter-tests/legacy` (override with `SLURM_EXPORTER_TEST_STATE_DIR`).
Use the same state directory and user for a later `--cleanup` or `--undo-setup`.
Cleanup verifies the recorded job or reservation identity before acting; jobs
created by older versions without records are left untouched. Generated scripts,
shared Slurm accounts, and user associations are retained for manual review.
`--undo-setup` performs the same safe cleanup and does not delete shared accounts.

## GPU workload tests

Keep `test_slurm_exporters.sh` and `slurm_exporter_checks.py` together on the
controller. Live GPU checks support NVIDIA GPUs only. GPU stress workloads require
CUDA-enabled PyTorch in batch `python3`.

For a single-GPU shape such as `VM.GPU.A100.80G.1`:

```bash
scripts/monitoring/test_slurm_exporters.sh --partition compute --show-resources
scripts/monitoring/test_slurm_exporters.sh --partition compute --gpus-per-node 1 --cpus-per-task 1 --mem-mb 1024 --create-scripts
scripts/monitoring/test_slurm_exporters.sh --partition compute --gpus-per-node 1 --job-seconds 90 --submit-gpu-jobs
```

Defaults: one CPU, 1024 MiB and detected GPU count. CPU and memory requests must
also fit the partition to avoid `PartitionConfig`. Submissions use
`sbatch --test-only`; two-node workloads are skipped on single-node partitions.
Use `--help` for account/user setup and other workload actions.

For accounting acceptance, see `test_slurm_exporters.sh --help` for `--accounting-tests`.
