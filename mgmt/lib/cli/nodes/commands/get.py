
import click
from lib.cli import completion
from lib.cli.nodes.entries import NodeEntry
from lib.cli.output import table_output
from lib.database import get_nodes_by_id, get_nodes_by_serial, get_nodes_by_name, get_nodes_by_ip, get_nodes_by_any
class DefaultCommandGroup(click.Group):
    def parse_args(self, ctx, args):
        # Try to resolve the command name early
        try:
            # Try to get the command to validate it exists
            cmd = self.get_command(ctx, args[0])
        except IndexError:
            cmd = None

        if cmd is None:
            # If the first argument is not a valid command, treat it as an argument to 'any'
            if args:
                if args[0] == "--help":
                    return super().parse_args(ctx, args)
            args.insert(0, 'any')
        return super().parse_args(ctx, args)

@click.group(cls=DefaultCommandGroup)
def get():
    """Get information about nodes. Any is the default"""
    pass

@get.command()
@click.argument('serials', required=True, shell_complete=completion.complete_node_identifiers)
@table_output(NodeEntry, detail=True)
def serials(serials):
    """Get nodes by serial number."""
    yield [NodeEntry.from_node(node) for node in get_nodes_by_serial(serials)]


@get.command()
@click.argument('names', required=True, shell_complete=completion.complete_node_identifiers)
@table_output(NodeEntry, detail=True)
def names(names):
    """Get nodes by hostname."""
    yield [NodeEntry.from_node(node) for node in get_nodes_by_name(names)]


@get.command()
@click.argument('ids', required=True, shell_complete=completion.complete_node_identifiers)
@table_output(NodeEntry, detail=True)
def ids(ids):
    """Get nodes by OCID."""
    yield [NodeEntry.from_node(node) for node in get_nodes_by_id(ids)]


@get.command()
@click.argument('ips', required=True, shell_complete=completion.complete_node_identifiers)
@table_output(NodeEntry, detail=True)
def ips(ips):
    """Get nodes by IP address."""
    yield [NodeEntry.from_node(node) for node in get_nodes_by_ip(ips)]


@get.command(name='any')
@click.argument('identifiers', shell_complete=completion.complete_node_identifiers)
@table_output(NodeEntry, detail=True)
def any_cmd(identifiers):
    """Get nodes by serial, IP, OCID, hostname, or OCI name (the default)."""
    try:
        nodes = get_nodes_by_any(identifiers)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint='identifiers') from exc
    yield [NodeEntry.from_node(node) for node in nodes]
