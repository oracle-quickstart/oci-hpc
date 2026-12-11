import click
import os
import re
import subprocess
from lib.cli import NodeSelectionMode, click_filter_nodes
from lib.database import get_recommendation_node_groups, join_nodes_lists
from lib.functions import get_slurm_state, run_configure, scan_host_api_logic, run_reset_gpus
from lib.ociwrap import list_instance_maintenance_events, run_reboot, run_terminate, run_tag, run_enable_instance_rdma_plugins
from lib.cli.recommendations.entries import RecommendationEntry, MaintenanceRecommendationEntry
from lib.cli.output import TableEntries, table_output


from datetime import datetime, timedelta, timezone

from ClusterShell.NodeSet import NodeSet

# ------------------------
# Click Commands
# ------------------------

@click.group()
def recom():
    """Get information about nodes."""
    pass


def _unique_nodes(nodes):
    """Keep one row per node while preserving the input order."""
    return [node for node in {node.ocid or node.hostname: node for node in nodes}.values()]


def _utc_datetime(value):
    """Parse stored HC and OCI timestamps as UTC for freshness comparisons."""
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def _maintenance_blocks_values(recommendation, state, window, now):
    """Apply the list policy to an IME, whether read from mgmt or live OCI."""
    if recommendation == "TERMINATE":
        return True
    if recommendation not in ("DOWNTIME_REPAIR", "LIVE_REPAIR"):
        return False
    if state in ("STARTED", "PROCESSING"):
        return True
    if state != "SCHEDULED":
        return False
    window_start = _utc_datetime(window)
    return window_start is None or window_start <= now + timedelta(minutes=5)


def _maintenance_blocks_actions(node, now):
    """Check whether the IME stored on a mgmt node currently holds actions."""
    return _maintenance_blocks_values(
        node.ime_recommendation,
        node.maintenance_event_lifecycle_state,
        node.maintenance_event_time_window_start,
        now,
    )


def _selected_candidates(groups, unreachable, unconfigured, healthcheck):
    """Select action candidates for the same mode flags in list and run."""
    all_modes = not (unreachable or unconfigured or healthcheck)
    unreachable_nodes = groups["unreachable"] if all_modes or unreachable else []
    unconfigured_nodes = (
        join_nodes_lists(groups["failing_to_start"], groups["slurm_unconfigured"])
        if all_modes or unconfigured else []
    )
    return {
        "ime_terminate": groups["ime_terminate"] if all_modes else [],
        "reboot": _unique_nodes(unreachable_nodes + (groups["reboot"] if all_modes or healthcheck else [])),
        "reset_gpus": groups["reset_gpus"] if all_modes or healthcheck else [],
        "terminate": groups["terminate"] if all_modes or healthcheck else [],
        "enable_rdma": groups["enable_instance_rdma_plugins"] if all_modes or healthcheck else [],
        "reconfigure": _unique_nodes(unconfigured_nodes),
    }


def _filter_groups(groups, ocids):
    """Apply the node selector to every recommendation category, including reconfigure."""
    if ocids is None:
        return groups
    return {name: [node for node in nodes if node.ocid in ocids] for name, nodes in groups.items()}


_HC_ACTIONS = {
    "reboot": "Reboot",
    "reset_gpus": "Reset_GPU",
    "terminate": "Terminate",
    "enable_rdma": "Enable_Instance_RDMA_Plugins",
}


def _event_recommendation(event):
    """Map a live active OCI event to the recommendation used by list."""
    if event.lifecycle_state not in ("SCHEDULED", "STARTED", "PROCESSING"):
        return None
    return {
        "TERMINATE": "TERMINATE",
        "DOWNTIME_HOST_MAINTENANCE": "DOWNTIME_REPAIR",
        "LIVE_HOST_MAINTENANCE": "LIVE_REPAIR",
    }.get(event.display_name)


def _hold_reason(node, action, now, events):
    """Explain why an action must wait for OCI or a post-maintenance HC."""
    if action == "ime_terminate":
        if not any(_event_recommendation(event) == "TERMINATE" for event in events):
            return "OCI TERMINATE event is no longer active"
        return None

    if _maintenance_blocks_actions(node, now):
        return f"stored OCI {node.ime_recommendation} event is {node.maintenance_event_lifecycle_state}"

    for event in events:
        recommendation = _event_recommendation(event)
        if _maintenance_blocks_values(
            recommendation, event.lifecycle_state, event.time_window_start, now
        ):
            return f"OCI {recommendation} event is {event.lifecycle_state}"

    if node.passive_healthcheck_recommendation != _HC_ACTIONS.get(action):
        return None
    checked = _utc_datetime(node.passive_healthcheck_last_time)
    finished_times = []
    if node.maintenance_event_lifecycle_state == "SUCCEEDED":
        finished_times.append(_utc_datetime(node.maintenance_event_time_finished))
    finished_times.extend(
        _utc_datetime(event.time_finished)
        for event in events
        if event.lifecycle_state == "SUCCEEDED"
        and event.display_name in ("DOWNTIME_HOST_MAINTENANCE", "LIVE_HOST_MAINTENANCE")
    )
    if any(finished and (checked is None or checked <= finished) for finished in finished_times):
        return "passive healthcheck predates completed OCI maintenance"
    return None


def _partition_actions(candidates, reason_for):
    """Choose one action per node and split actionable nodes from held nodes."""
    available = {action: [] for action in candidates}
    held = {}
    selected = set()
    # A node must not be rebooted and terminated in the same run.
    for action in ("ime_terminate", "terminate", "reboot", "reset_gpus", "enable_rdma", "reconfigure"):
        for node in _unique_nodes(candidates[action]):
            node_id = node.ocid or node.hostname
            if node_id in selected:
                continue
            selected.add(node_id)
            reason = reason_for(node, action)
            if reason:
                held[node_id] = (node, action, reason)
            else:
                available[action].append(node)
    return available, held


def _live_events_for(nodes):
    """Read all OCI events for candidate compartments, failing before mutations."""
    nodes = _unique_nodes(nodes)
    if not nodes:
        return {}
    if any(not node.compartment_id or not node.ocid for node in nodes):
        raise click.ClickException("Cannot verify OCI maintenance events for a node without compartment or instance ID")
    wanted = {node.ocid for node in nodes}
    events_by_ocid = {}
    for compartment_id in sorted({node.compartment_id for node in nodes}):
        try:
            events = list_instance_maintenance_events(compartment_id, strict=True)
        except Exception as exc:
            raise click.ClickException(f"OCI maintenance event lookup failed: {exc}") from exc
        for event in events:
            if event.instance_id in wanted:
                events_by_ocid.setdefault(event.instance_id, []).append(event)
    return events_by_ocid


def _slurm_allows_action(node, state=None, drained_only=False):
    """Require IDLE+DRAIN for an IME, or drained/down for other actions."""
    state = node.slurm_state if state is None else state
    components = {part.strip().lower() for part in re.split(r"[+,]", state or "")}
    allowed = (
        {"idle", "drain"} <= components
        if drained_only else bool(components & {"drain", "down"})
    )
    return allowed and not bool(
        components & {"allocated", "mixed", "completing", "comp"}
    )


def _ime_jobs_hold_reason(node):
    """Fail closed when Slurm cannot confirm that the node has no jobs."""
    try:
        result = subprocess.run(
            ["squeue", "--all", "-h", "-w", node.hostname, "-o", "%i"],
            capture_output=True, text=True, check=True,
            env={key: value for key, value in os.environ.items() if not key.startswith("SQUEUE_")},
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        return f"cannot verify Slurm jobs: {exc}"
    jobs = result.stdout.split()
    if jobs:
        return f"Slurm still lists jobs on the node: {', '.join(jobs)}"
    return None


@recom.command()
@table_output(RecommendationEntry, MaintenanceRecommendationEntry)
@click.option('--healthcheck', is_flag=True, help='Show Healthcheck Recommendations with OCI maintenance holds.', default=False)
@click.option('--unreachable', is_flag=True, help='Only show the unreachable nodes.', default=False)
@click.option('--unconfigured', is_flag=True, help='Only show the nodes failing to start.', default=False)
@click.option('--unreachable_timeout', type=int, help='Timeout in minutes before a node is considered unreachable.', default=30)
@click.option('--unconfigured_timeout', type=int, help='Timeout in minutes before a node is considered unreachable.', default=60)
def list(unreachable, unconfigured, healthcheck, unreachable_timeout, unconfigured_timeout):
    """List all the nodes with recommendations."""
    groups = get_recommendation_node_groups(
        timedelta(minutes=unreachable_timeout),
        timedelta(minutes=unconfigured_timeout),
    )
    all_recommendations = not (unreachable or unconfigured or healthcheck)
    candidates = _selected_candidates(groups, unreachable, unconfigured, healthcheck)
    selected_nodes = _unique_nodes([node for nodes in candidates.values() for node in nodes])
    selected_ocids = {node.ocid for node in selected_nodes}
    ime_repair_nodes = groups["ime_repair"]
    ime_terminate_nodes = groups["ime_terminate"]
    if not all_recommendations:
        ime_repair_nodes = [node for node in ime_repair_nodes if node.ocid in selected_ocids]
        ime_terminate_nodes = [node for node in ime_terminate_nodes if node.ocid in selected_ocids]

    now = datetime.now(timezone.utc)
    held_nodes = [node for node in ime_repair_nodes if _maintenance_blocks_actions(node, now)]
    scheduled_nodes = [node for node in ime_repair_nodes if not _maintenance_blocks_actions(node, now)]

    def cached_hold_reason(node, action):
        if action == "ime_terminate":
            # The stored TERMINATE event is what put this node in the list.
            return None
        return _hold_reason(node, action, now, ())

    available, held_actions = _partition_actions(candidates, cached_hold_reason)
    recheck_nodes = _unique_nodes([
        node for node, _, reason in held_actions.values()
        if reason == "passive healthcheck predates completed OCI maintenance"
    ])
    for title, nodes, entry_type in (
        ("Nodes to Reboot", available["reboot"], RecommendationEntry),
        ("Nodes to Reset GPUs", available["reset_gpus"], RecommendationEntry),
        ("Nodes to Terminate", available["terminate"], RecommendationEntry),
        ("OCI TERMINATE maintenance events", ime_terminate_nodes, MaintenanceRecommendationEntry),
        ("Nodes to Enable Instance RDMA Plugins", available["enable_rdma"], RecommendationEntry),
        ("Nodes to Reconfigure", available["reconfigure"], RecommendationEntry),
        ("Awaiting post-maintenance passive healthcheck", recheck_nodes, RecommendationEntry),
        ("OCI maintenance active or imminent", held_nodes, MaintenanceRecommendationEntry),
        ("OCI maintenance scheduled", scheduled_nodes, MaintenanceRecommendationEntry),
    ):
        if nodes:
            yield TableEntries([entry_type.from_node(node) for node in nodes], title=title)
            hostnames = NodeSet.fromlist(node.hostname for node in nodes if node.hostname)
            if hostnames:
                click.echo(f"{title}: {hostnames}", err=True)
    for actions, label in (
        (("reboot", "reset_gpus"), "Reboot or GPU reset"),
        (("ime_terminate", "terminate"), "Termination"),
        (("enable_rdma",), "Instance RDMA Plugin enablement"),
        (("reconfigure",), "Reconfiguration"),
    ):
        if not any(available[action] for action in actions):
            if any(action in actions for _, action, _ in held_actions.values()):
                click.echo(f"{label}: waiting for OCI maintenance or a fresh passive healthcheck.", err=True)
            else:
                click.echo(f"{label}: no recommendations.", err=True)
    if ime_terminate_nodes:
        if all_recommendations:
            click.echo(
                "For OCI TERMINATE events, mgmt recommendations run tags and terminates a node "
                "only after confirming a live event, IDLE+DRAIN state, and no Slurm jobs.",
                err=True,
            )
        else:
            click.echo("OCI TERMINATE events are informational in this filtered mode.", err=True)
    elif held_nodes or scheduled_nodes:
        click.echo("mgmt recommendations run rechecks OCI maintenance before acting.", err=True)
    available_nodes = scan_host_api_logic()
    if not available_nodes:
        click.echo("There are no available nodes in the dedicated pool.", err=True)
    for shape, count in available_nodes.items():
        click.echo(f"There are {count} available nodes of shape {shape} in your pool; recommendations do not add nodes.", err=True)


@recom.command()
@click.pass_obj
@click_filter_nodes(mode=NodeSelectionMode.OPTIONAL)
@click.option('--healthcheck', is_flag=True, help='', default=False)
@click.option('--unreachable', is_flag=True, help='Get full information about the nodes.', default=False)
@click.option('--unconfigured', is_flag=True, help='Get full information about the nodes.', default=False)
@click.option('--unreachable_timeout', type=int, help='Timeout in minutes before a node is considered unreachable.', default=30)
@click.option('--unconfigured_timeout', type=int, help='Timeout in minutes before a node is considered unreachable.', default=60)
@click.option('--dry-run', is_flag=True, help='Show actions and skips without changing nodes or OCI resources.')
def run(cfg, unreachable, unconfigured, healthcheck, nodes, unreachable_timeout, unconfigured_timeout, dry_run):
    """Apply recommendations to eligible nodes after a live OCI maintenance check.

    Use either --nodes or --fields to limit the run.
    """
    groups = get_recommendation_node_groups(
        timedelta(minutes=unreachable_timeout),
        timedelta(minutes=unconfigured_timeout),
    )
    if nodes:
        groups = _filter_groups(groups, {node.ocid for node in nodes})
    candidates = _selected_candidates(groups, unreachable, unconfigured, healthcheck)
    candidate_nodes = _unique_nodes([node for items in candidates.values() for node in items])
    if not candidate_nodes:
        click.echo("No recommendations match the selected arguments.")
        return

    # Verify every candidate before planning; a failed OCI lookup aborts the run.
    live_events = _live_events_for(candidate_nodes)
    now = datetime.now(timezone.utc)
    available, held = _partition_actions(
        candidates,
        lambda node, action: _hold_reason(node, action, now, live_events.get(node.ocid, ())),
    )
    live_slurm = get_slurm_state() if available["ime_terminate"] else {}
    for action, action_nodes in available.items():
        if action == "reconfigure":
            continue
        for node in action_nodes[:]:
            state = (
                live_slurm.get(node.hostname, {}).get("state", "unknown")
                if action == "ime_terminate" else node.slurm_state
            )
            if not _slurm_allows_action(node, state, drained_only=action == "ime_terminate"):
                action_nodes.remove(node)
                requirement = "fully drained" if action == "ime_terminate" else "drained or down"
                held[node.ocid or node.hostname] = (
                    node, action, f"Slurm state {state!r} is not {requirement}"
                )
            elif action == "ime_terminate" and (reason := _ime_jobs_hold_reason(node)):
                action_nodes.remove(node)
                held[node.ocid or node.hostname] = (node, action, reason)

    for node, action, reason in held.values():
        click.echo(f"Skipping {node.hostname} ({action}): {reason}")

    labels = {
        "ime_terminate": "tag and terminate (OCI IME)",
        "terminate": "tag and terminate",
        "reboot": "reboot",
        "reset_gpus": "reset GPUs",
        "enable_rdma": "enable instance RDMA plugins",
        "reconfigure": "reconfigure",
    }
    for action in ("ime_terminate", "terminate", "reboot", "reset_gpus", "enable_rdma", "reconfigure"):
        action_nodes = available[action]
        if action_nodes:
            verb = "Would" if dry_run else "Will"
            click.echo(f"{verb} {labels[action]}: {NodeSet(','.join(node.hostname for node in action_nodes))}")
    if dry_run:
        return

    def ready(node, action):
        """Recheck OCI and, for disruptive actions, live Slurm before acting."""
        try:
            events = _live_events_for([node]).get(node.ocid, ())
        except click.ClickException as exc:
            click.echo(f"Skipping {node.hostname} ({action}): {exc}")
            return False
        reason = _hold_reason(node, action, datetime.now(timezone.utc), events)
        if reason:
            click.echo(f"Skipping {node.hostname} ({action}): {reason}")
            return False
        if action != "reconfigure":
            live_state = get_slurm_state().get(node.hostname, {}).get("state")
            if not _slurm_allows_action(
                node, live_state or "unknown", drained_only=action == "ime_terminate"
            ):
                click.echo(
                    f"Skipping {node.hostname} ({action}): live Slurm state "
                    f"{live_state or 'unknown'!r} is not safe for this action"
                )
                return False
            if action == "ime_terminate" and (reason := _ime_jobs_hold_reason(node)):
                click.echo(f"Skipping {node.hostname} ({action}): {reason}")
                return False
        return True

    failed_tags = []
    for action in ("ime_terminate", "terminate"):
        for node in available[action]:
            if not ready(node, action):
                continue
            if not run_tag(node):
                click.echo(f"Skipping termination of {node.hostname}: host-status-tag prerequisite failed.")
                failed_tags.append(node.hostname)
                continue
            if action == "ime_terminate" and not ready(node, action):
                click.echo(f"Tagged {node.hostname}; termination skipped after the final safety check.")
                continue
            run_terminate(node)
    for node in available["reboot"]:
        if ready(node, "reboot"):
            run_reboot(node, False)
    for node in available["reset_gpus"]:
        if ready(node, "reset_gpus"):
            run_reset_gpus(node, clush_parallel_executions=cfg["clush_parallel_executions"])
    for node in available["enable_rdma"]:
        if ready(node, "enable_rdma"):
            run_enable_instance_rdma_plugins(node)
    ready_to_configure = [node for node in available["reconfigure"] if ready(node, "reconfigure")]
    if ready_to_configure:
        run_configure(ready_to_configure, clush_parallel_executions=cfg["clush_parallel_executions"])

    available_nodes = scan_host_api_logic()
    for shape, count in available_nodes.items():
        click.echo(f"There are {count} available nodes of shape {shape} in your pool.")
    if failed_tags:
        raise click.ClickException(
            f"Host-status tagging failed; termination skipped for: {', '.join(failed_tags)}. "
            "Use mgmt nodes tag-and-terminate --force --nodes <nodes> to bypass the "
            "host-status-tag prerequisite and terminate nodes that may be untagged."
        )
