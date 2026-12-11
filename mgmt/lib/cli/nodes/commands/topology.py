import click
from lib.cli import NodeSelectionMode, click_filter_nodes
from lib.cli.nodes.topology import display_nodes_as_topology


@click.command()
@click.option("--mode", type=click.Choice(["compact", "status", "full"]), default="compact", show_default=True)
@click_filter_nodes(mode=NodeSelectionMode.LISTING)
def topology(nodes, mode):
    """Display the RDMA topology tree for the selected nodes."""
    if nodes:
        display_nodes_as_topology(nodes, mode=mode)
