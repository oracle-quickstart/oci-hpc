"""Explicit node output schema and derived health assessment."""

from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import ClassVar

from lib.cli.output import ColumnGroup, grouped_column


@dataclass
class NodeEntry:
    default_sort: ClassVar[tuple[str, ...]] = ("cluster_name", "network_block_id", "rail_id", "hostname")
    hostname: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    assessment: str | None = grouped_column(ColumnGroup.SIMPLE)
    healthcheck_recommendation: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    status: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    compute_status: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    cluster_name: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    memory_cluster_id: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    ocid: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    serial: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    ip_address: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    shape: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    alternate_hostname: str | None = grouped_column(ColumnGroup.HC, ColumnGroup.SIMPLE)
    controller_status: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    started_time: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    availability_domain: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    first_time_reachable: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    compartment_id: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    tenancy_id: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    controller_name: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    fss_mount: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    gpu_memory_fabric: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    hpc_island: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    image_id: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    instance_type: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    last_time_reachable: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    oci_name: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    rack_id: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    rack_index: int | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    rail_id: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    network_block_id: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    role: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    terminated_time: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    update_count: int | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    slurm_state: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    slurm_partition: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    slurm_reservation: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    slurm_up_time: int | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    oci_host_id: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    oci_impacted_component_details: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    maintenance_event_display_name: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    maintenance_event_error_code: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    maintenance_event_id: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    maintenance_event_lifecycle_state: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    maintenance_event_time_started: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    maintenance_event_time_finished: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    maintenance_event_time_window_start: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)
    active_healthcheck_status: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    active_healthcheck_logs: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC)
    active_healthcheck_recommendation: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    active_healthcheck_last_time: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    active_healthcheck_associated_node: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    passive_healthcheck_status: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    passive_healthcheck_logs: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC)
    passive_healthcheck_recommendation: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    passive_healthcheck_last_time: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    passive_healthcheck_associated_node: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    multi_node_healthcheck_status: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    multi_node_healthcheck_logs: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC)
    multi_node_healthcheck_recommendation: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    multi_node_healthcheck_last_time: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    multi_node_healthcheck_associated_node: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC, ColumnGroup.SIMPLE)
    ime_recommendation: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.SIMPLE)

    @classmethod
    def from_node(cls, node):
        entry = cls(**{column.name: getattr(node, column.name, None) for column in fields(cls)})
        entry.assessment = _node_assessment(entry)
        return entry


def _utc_datetime(value):
    """Return a stored timestamp in UTC, or None when it cannot be parsed."""
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def _selected_healthcheck_time(node):
    """Time of the healthcheck selected by healthcheck_recommendation."""
    passive = node.passive_healthcheck_recommendation
    if passive is not None and passive != "Healthy":
        return _utc_datetime(node.passive_healthcheck_last_time)
    for check in ("active", "multi_node"):
        recommendation = getattr(node, f"{check}_healthcheck_recommendation")
        if recommendation not in (None, "", "Healthy"):
            return _utc_datetime(getattr(node, f"{check}_healthcheck_last_time"))
    return _utc_datetime(node.passive_healthcheck_last_time)


def _node_assessment(node):
    """Summarize the latest HC and selected OCI event for the default node table."""
    healthcheck = node.healthcheck_recommendation
    ime = getattr(node, "ime_recommendation", None)
    if ime:
        event = {
            "TERMINATE": "OCI terminate",
            "DOWNTIME_REPAIR": "OCI downtime",
            "LIVE_REPAIR": "OCI live repair",
        }[ime]
        summary = f"{event} ({node.maintenance_event_lifecycle_state.lower()})"
        if healthcheck and healthcheck != "Healthy":
            summary += f"\nHC: {healthcheck}"
        return summary

    if node.status == "unreachable":
        summary = "Unreachable"
        if healthcheck and healthcheck != "Healthy":
            summary += f"\nHC: {healthcheck}"
        return summary

    if node.maintenance_event_lifecycle_state == "SUCCEEDED":
        finished = _utc_datetime(node.maintenance_event_time_finished)
        check_time = _selected_healthcheck_time(node)
        if finished and (check_time is None or check_time <= finished):
            summary = "Recheck after OCI maintenance"
            if healthcheck and healthcheck != "Healthy":
                summary += f"\nPrior HC: {healthcheck}"
            return summary

    return f"HC: {healthcheck}" if healthcheck else ""


