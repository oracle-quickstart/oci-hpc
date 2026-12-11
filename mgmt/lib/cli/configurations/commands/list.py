import click
from lib.cli.configurations.entries import ConfigurationEntry
from lib.cli.configurations.selection import configuration_selection
from lib.cli.output import table_output


@click.command()
@table_output(ConfigurationEntry)
@configuration_selection
def list(configurations):
    """List configurations using shared table and machine-readable formats."""
    yield [ConfigurationEntry.from_configuration(configuration) for configuration in configurations]
