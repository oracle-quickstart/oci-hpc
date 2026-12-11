import click
from lib.cli import completion
from lib.cli.configurations.entries import ConfigurationEntry
from lib.cli.output import table_output
from lib.database import get_config_by_name


@click.command()
@click.option('--name', required=True, shell_complete=completion.complete_configurations_all)
@table_output(ConfigurationEntry, detail=True)
def get(name):
    """Get information about a configuration."""
    configuration = get_config_by_name(name)
    if configuration is None:
        click.echo('Configuration not found.', err=True)
        yield []
        return
    yield [ConfigurationEntry.from_configuration(configuration)]
