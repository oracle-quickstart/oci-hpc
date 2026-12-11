"""Separate output schemas for node actions and OCI maintenance recommendations."""

from dataclasses import dataclass, fields

from lib.cli.output import ColumnGroup, grouped_column


@dataclass
class RecommendationEntry:
    hostname: str | None = None
    status: str | None = None
    compute_status: str | None = None
    passive_healthcheck_recommendation: str | None = grouped_column(ColumnGroup.HC)
    cluster_name: str | None = None
    memory_cluster_id: str | None = None
    ocid: str | None = None
    serial: str | None = None
    ip_address: str | None = None
    shape: str | None = None

    @classmethod
    def from_node(cls, node):
        values = {column.name: getattr(node, column.name, None) for column in fields(cls)}
        return cls(**values)


@dataclass
class MaintenanceRecommendationEntry:
    hostname: str | None = None
    ime_recommendation: str | None = None
    maintenance_event_lifecycle_state: str | None = None
    maintenance_event_error_code: str | None = None
    passive_healthcheck_recommendation: str | None = grouped_column(ColumnGroup.HC)
    maintenance_event_time_window_start: str | None = None

    @classmethod
    def from_node(cls, node):
        values = {column.name: getattr(node, column.name, None) for column in fields(cls)}
        return cls(**values)
