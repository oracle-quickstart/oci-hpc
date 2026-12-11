
import click
from lib.cli import click_filter_nodes
from lib.ociwrap import run_tag, run_terminate

import lib.database as db
from lib.database import get_controller_node
from lib.functions import update_hosts_on_cluster
from lib.logger import logger


def is_controller_node(node):
    controller = get_controller_node()
    if controller is None:
        return False

    return node.ocid and node.ocid == controller.ocid

@click.command()
@click_filter_nodes
@click.option(
    '--preserve-boot-volume',
    is_flag=True,
    default=False,
    help='Preserve the boot volume when terminating each node.',
)
@click.pass_context
@click.option(
    '--force',
    is_flag=True,
    default=False,
    help='Bypass the host-status-tag prerequisite on failure; may terminate an untagged node.',
)
def tag_and_terminate(ctx, nodes, force, preserve_boot_volume):
    """Tag and Terminate nodes."""
    failed = []
    for node in nodes:
        if is_controller_node(node):
            logger.error(f"Refusing to tag and terminate controller node: {node.hostname}")
            continue
        if not run_tag(node):
            if not force:
                logger.error(f"Skipping termination of {node.hostname}: host-status-tag prerequisite failed.")
                failed.append(node.hostname)
                continue
            logger.warning(
                f"--force bypasses the host-status-tag prerequisite for {node.hostname}; "
                "terminating a node that may be untagged."
            )
        try:
            if run_terminate(node, preserve_boot_volume=preserve_boot_volume):
                db.db_update_node(node, status="terminating", controller_status="terminating")
        except Exception as exc:
            raise click.ClickException(f"Failed to terminate {node.ocid}: {exc}") from exc

    cfg = ctx.find_object(dict) or {}
    if cfg.get("manage_hosts"):
        update_hosts_on_cluster(manage_hosts=True, clush_parallel_executions=cfg.get("clush_parallel_executions",10))
    if failed:
        raise click.ClickException(
            f"Host-status tagging failed; termination skipped for: {', '.join(failed)}. "
            "Use --force to bypass the host-status-tag prerequisite and terminate nodes that may be untagged."
        )
