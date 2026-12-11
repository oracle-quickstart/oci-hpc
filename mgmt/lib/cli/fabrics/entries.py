"""Named fabric columns; OCI and Host API state stay in domain code."""

from dataclasses import dataclass, field, fields

import oci

from lib.cli.output import ColumnGroup, grouped_column


@dataclass
class FabricEntry:
    id: str | None = None
    lifecycle_state: str | None = None
    fabric_health: str | None = None
    compute_local_block_id: str | None = None
    compartment_id: str | None = grouped_column(ColumnGroup.HIDDEN)
    compute_hpc_island_id: str | None = grouped_column(ColumnGroup.HIDDEN)
    compute_network_block_id: str | None = grouped_column(ColumnGroup.HIDDEN)
    compute_gpu_memory_clusters: list[str] | None = grouped_column(ColumnGroup.HIDDEN)
    additional_data: dict | None = grouped_column(ColumnGroup.HIDDEN)
    healthy_host_count: int | None = grouped_column(ColumnGroup.HIDDEN)
    available_host_count: int | None = grouped_column(ColumnGroup.HIDDEN)
    total_host_count: int | None = grouped_column(ColumnGroup.HIDDEN)
    host_platform_name: str | None = grouped_column(ColumnGroup.HIDDEN)
    switch_platform_name: str | None = grouped_column(ColumnGroup.HIDDEN)
    current_firmware_bundle_id: str | None = grouped_column(ColumnGroup.HIDDEN)
    target_firmware_bundle_id: str | None = grouped_column(ColumnGroup.HIDDEN)
    firmware_update_state: str | None = grouped_column(ColumnGroup.HIDDEN)
    firmware_update_reason: str | None = grouped_column(ColumnGroup.HIDDEN)
    memory_fabric_preferences: dict | None = grouped_column(ColumnGroup.HIDDEN)
    time_created: str | None = grouped_column(ColumnGroup.HIDDEN)
    defined_tags: dict | None = grouped_column(ColumnGroup.HIDDEN)
    freeform_tags: dict | None = grouped_column(ColumnGroup.HIDDEN)
    system_tags: dict | None = grouped_column(ColumnGroup.HIDDEN)
    display_name: str | None = grouped_column(ColumnGroup.HIDDEN)
    size: int = field(default=0, metadata={"tags": (ColumnGroup.HIDDEN,)})
    gpu_memory_clusters: dict[str, str] = field(default_factory=dict)
    host_counts: dict[str, int] = field(default_factory=dict)
    available_shape_counts: dict[str, int] = field(default_factory=dict, metadata={"tags": (ColumnGroup.HIDDEN,)})

    @classmethod
    def from_fabric(cls, item):
        fabric, size, clusters, host_counts, shape_counts = item
        data = oci.util.to_dict(fabric)
        values = {column.name: data[column.name] for column in fields(cls) if column.name in data}
        return cls(**values, size=size, gpu_memory_clusters=dict(clusters),
                   host_counts=dict(host_counts), available_shape_counts=dict(shape_counts))
