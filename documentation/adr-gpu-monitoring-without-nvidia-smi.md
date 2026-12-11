# Use DCGM and NVML instead of nvidia-smi for GPU monitoring

## Context and Problem Statement

Our monitoring services regularly run nvidia-smi while training jobs are running.
`nvidia-smi -q -x` takes roughly 500 ms and can hold driver locks that delay CUDA
operations such as `cuMemCreate`. In a distributed training job, a delay on one
worker can slow down the whole job, even when monitoring calls are infrequent.

NVIDIA recommended DCGM for metrics it already provides and a long-running NVML
process for missing metrics, instead of repeatedly starting nvidia-smi. It also
recommended collecting data outside training nodes where possible.

How should we collect GPU metrics without repeatedly launching nvidia-smi,
while keeping the per-link NVLink measurements used by our dashboards?

## Considered Options

* Keep nvidia-smi, reduce how often it runs and reuse its results
* Use DCGM for all GPU metrics after confirming it provides the required per-link measurements
* Use DCGM for standard GPU metrics and NVML for the existing NVLink exporter

## Decision Outcome

Chosen option: "Use DCGM for standard GPU metrics and NVML for the existing
NVLink exporter", because it removes repeated nvidia-smi calls while preserving
the per-link measurements used by our dashboards.

The NVLink exporter will initialize NVML once when it starts, read counters at
a configured interval and serve saved results to Prometheus. Existing traffic
metric names and units will stay the same. The exporter will add GPU UUID labels,
link state, traffic-counter support and collection status. It will collect traffic
fields for all active links in one request per GPU. Unsupported, failed
or outdated measurements will be left out rather than reported as zero.

DCGM will provide aggregate NVLink error counters. The NVLink exporter will not
poll hardware error counters separately or expose per-link error counts.

DCGM-backed Prometheus rules will replace custom nvidia-smi GPU count, ECC and
row-remap metrics. The expected GPU count will still come from the instance
shape. Dashboards and alerts will be updated with these changes, and retired
metric files will be removed.

The PCIe exporter will identify GPUs through Linux sysfs. The NVLink exporter
will use the existing centralized `nvidia-ml-py` dependency. Its per-link queries
follow the documented
[NVML field definitions](https://docs.nvidia.com/deploy/nvml-api/api/group__nvmlFieldValueEnums.html)
and [NVLink API](https://docs.nvidia.com/deploy/nvml-api/api/group__NvLink.html).

Healthchecks, Slurm job monitoring, node setup and manual diagnostic tools remain
unchanged.

### Consequences

* Good, because the updated monitoring services no longer repeatedly launch nvidia-smi.
* Good, because standard GPU metrics come from DCGM while per-link NVLink traffic remains available on supported hardware.
* Good, because Prometheus requests use saved results without making extra driver calls.
* Good, because missing measurements are not reported as healthy zero values.
* Bad, because GPU count, ECC and row-remap monitoring now depend on DCGM providing those measurements.
* Bad, because collectors, Prometheus rules, dashboards and alerts must be deployed or rolled back together.
* Bad, because external queries may need updates for GPU UUID labels and PCI-address device labels.
* Bad, because GPU and driver support varies, so the change needs testing on representative nodes. NVML and DCGM still use the driver, and the effect on training performance must be measured.
