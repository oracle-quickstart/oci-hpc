import click
from lib.database import get_controller_node
from lib.ociwrap import get_memory_fabrics
from lib.cli.fabrics.entries import FabricEntry
from lib.cli.output import table_output


def _full_replacement(ctx, param, value):
    if not value or ctx.resilient_parsing:
        return
    click.echo("--full has been replaced. Use: mgmt fabrics list --columns ALL --format node", err=True)
    ctx.exit()


@click.command()
@click.option(
    '--full',
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_full_replacement,
    help='Show the replacement command and exit.',
)
@table_output(FabricEntry)
@click.option(
    '--rack-state',
    '--filter',
    'rack_state',
    type=click.Choice(['AVAILABLE', 'UNAVAILABLE', 'OCCUPIED'], case_sensitive=False),
    help='Only show fabrics with racks in this state.',
)
def list(rack_state):
    """List all fabrics for nodes."""

    controller = get_controller_node()
    fabric_list=get_memory_fabrics(controller.tenancy_id, controller.compartment_id)
    if rack_state:
        rack_state = rack_state.upper()
        fabric_list = [
            fabric for fabric in fabric_list
            if int(fabric[3].get(rack_state, 0) or 0) > 0
        ]
    yield [FabricEntry.from_fabric(fabric) for fabric in fabric_list]
