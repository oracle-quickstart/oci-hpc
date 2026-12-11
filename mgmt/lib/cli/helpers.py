"""Utility functions to offload shared behavior.
"""
from enum import StrEnum, auto
from functools import wraps

import click
from ClusterShell.NodeSet import NodeSetParseError

import lib.database as db
from lib.cli import completion


class NodeSelectionMode(StrEnum):
    REQUIRED = auto()
    OPTIONAL = auto()
    LISTING = auto()


def _filter_nodes_impl(query, nodes, fields, selector_fields):
    field_dict = {}
    for specification in fields.split(",") if fields else ():
        key, separator, value = specification.partition("=")
        if not separator:
            raise click.BadParameter(f"Expected field=value: {specification}", param_hint="--fields")
        field_dict[key] = value.lower() == "true" if value.lower() in ("true", "false") else value
    field_dict.update({key: value for key, value in selector_fields.items() if value is not None})

    try:
        query = db.get_query_by_fields(query, field_dict)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--fields") from exc
    if nodes:
        try:
            query = db.get_query_by_identifiers(query, nodes)
        except NodeSetParseError as exc:
            raise click.BadParameter(str(exc), param_hint="--nodes") from exc
    return query.all()


def click_filter_nodes(command=None, *, mode: NodeSelectionMode = NodeSelectionMode.REQUIRED, local_block=False):
    """Pass selected node records to a command.

    The default mode requires one selector and at least one matching node.
    Optional mode passes None when the user omits all selectors.
    Listing mode accepts combined selectors and can query terminated nodes.

    Commands with `local_block` enabled also receive the selected local block ID.
    """
    listing = mode == NodeSelectionMode.LISTING
    optional = mode == NodeSelectionMode.OPTIONAL

    def decorator(command):
        @click.option(
            "--nodes",
            shell_complete=completion.complete_node_identifiers,
            help=(
                "Comma-separated node identifiers (IP, hostname, OCID, serial or OCI name). "
                "Supports Slurm ranges."
            ),
        )
        @click.option(
            "--fields",
            metavar="FIELD=VALUE,...",
            shell_complete=completion.complete_node_fields,
            help="Filter nodes by field=value pairs (e.g. role=compute,status=running).",
        )
        @wraps(command)
        def wrapper(*args, nodes, fields, **kwargs):
            terminated = False
            terminated_delay = None
            if listing:
                selector_fields = {
                    "cluster_name": kwargs.pop("cluster"),
                    "memory_cluster_id": kwargs.pop("memory_cluster"),
                }
                terminated = kwargs.pop("terminated")
                terminated_delay = kwargs.pop("terminated_delay")
            else:
                local_block_id = kwargs.get("compute_local_block_id")
                selectors = (nodes, fields, local_block_id)
                if optional and all(selector is None for selector in selectors):
                    return command(*args, nodes=None, **kwargs)
                if sum(map(bool, selectors)) != 1:
                    ctx = click.get_current_context()
                    message = (
                        "Use either --nodes or --fields with a value"
                        if optional
                        else "You must specify exactly one node selector"
                    )
                    click.echo(f"Error: {message}")
                    click.echo()
                    click.echo(ctx.get_help())
                    ctx.exit(1)
                selector_fields = {"rail_id": local_block_id or None}

            query = (
                db.get_terminated_nodes_with_latest_healthchecks(delay=terminated_delay)
                if terminated else db.get_nodes_with_latest_healthchecks()
            )
            try:
                filtered_nodes = _filter_nodes_impl(query, nodes, fields, selector_fields)
            finally:
                query.session.close()

            if not filtered_nodes:
                if listing:
                    click.echo("No nodes found.", err=True)
                else:
                    click.echo("No matching nodes found.")
                    click.get_current_context().exit(1)
            return command(*args, nodes=filtered_nodes, **kwargs)

        if listing:
            for option in (
                click.option(
                    "--terminated_delay", metavar="MINUTES", type=int,
                    help="Select nodes terminated in the last N minutes.",
                ),
                click.option(
                    "--terminated", is_flag=True, help="Select terminated nodes instead of active nodes.",
                ),
                click.option(
                    "--memory-cluster", metavar="MEMORY_CLUSTER", shell_complete=completion.complete_memory_clusters,
                    help="Select nodes in this memory cluster.",
                ),
                click.option(
                    "--cluster", metavar="CLUSTER", shell_complete=completion.complete_clusters,
                    help="Select nodes in this cluster.",
                ),
            ):
                wrapper = option(wrapper)

        if local_block:
            wrapper = click.option(
                "--compute-local-block-id",
                "--local-block-id",
                "--local-block",
                "--localblock",
                "compute_local_block_id",
                required=False,
                help="Filter all nodes in this compute local block.",
            )(wrapper)

        return wrapper
    return decorator(command) if command else decorator
