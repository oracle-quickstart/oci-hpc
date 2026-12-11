import click
from ClusterShell.NodeSet import NodeSet
from lib.cli import NodeSelectionMode, click_filter_nodes
from lib.cli.nodes.entries import NodeEntry
from lib.cli.output import table_output


def _topology_replacement(ctx, param, value):
    if value is None or ctx.resilient_parsing:
        return
    click.echo(f"--topology has been replaced. Use: mgmt nodes topology --mode {value}", err=True)
    ctx.exit()


@click.command("list")
@click.option(
    "--topology",
    is_flag=False,
    flag_value="compact",
    type=click.Choice(["full", "compact", "status"], case_sensitive=False),
    is_eager=True,
    expose_value=False,
    callback=_topology_replacement,
    help="Show the replacement command and exit.",
)
@click.option(
    "--one-line",
    is_flag=True,
    help="Share the hostnames list in one line"
)
@table_output(NodeEntry)
@click_filter_nodes(mode=NodeSelectionMode.LISTING)
def list_cmd(nodes, one_line=False):
    """List nodes with filters, selectable columns, and shared output formats."""
    if one_line:
        if click.get_current_context().params["output_format"] in ("json", "yaml", "csv"):
            raise click.UsageError("--one-line cannot be combined with JSON, YAML, or CSV output.")
        click.echo(NodeSet.fromlist(node.hostname for node in nodes if node.hostname))
    else:
        yield [NodeEntry.from_node(node) for node in nodes]
