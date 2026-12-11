"""Explicit configuration output schema."""

from dataclasses import dataclass, fields

from lib.cli.output import ColumnGroup, grouped_column


@dataclass
class ConfigurationEntry:
    name: str | None = None
    role: str | None = None
    partition: str | None = None
    default_partition: bool | None = None
    shape: str | None = None
    hostname_convention: str | None = None
    permanent: bool | None = None
    rdma_enabled: bool | None = None
    stand_alone: bool | None = None
    max_number_nodes: int | None = None
    region: str | None = None
    availability_domain: str | None = None
    private_subnet_cidr: str | None = None
    private_subnet_id: str | None = None
    target_compartment_id: str | None = None
    image_id: str | None = None
    boot_volume_size: int | None = None
    instance_pool_ocpus: int | None = None
    instance_pool_memory: int | None = None
    hyperthreading: bool | None = None
    preemptible: bool | None = None
    change_hostname: bool | None = grouped_column(ColumnGroup.HIDDEN)
    use_marketplace_image: bool | None = grouped_column(ColumnGroup.HIDDEN)
    instance_pool_custom_memory: bool | None = grouped_column(ColumnGroup.HIDDEN)
    marketplace_listing: str | None = grouped_column(ColumnGroup.HIDDEN)

    @classmethod
    def from_configuration(cls, configuration):
        return cls(**{column.name: getattr(configuration, column.name) for column in fields(cls)})
