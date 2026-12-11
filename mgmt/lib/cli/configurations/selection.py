"""Configuration selection shared by listings and importable export."""

from functools import wraps

import click
from lib.cli import completion
from lib.database import get_all_configs, get_config_by_partition, get_config_by_shape, get_config_by_shape_and_partition


def configuration_selection(command):
    @click.option('--partition', shell_complete=completion.complete_configuration_partitions, help='Select this partition.')
    @click.option('--role', type=click.Choice(['compute', 'login', 'all']), default='all', show_default=True)
    @click.option('--shape', help='Select this shape.')
    @wraps(command)
    def wrapper(*args, partition, role, shape, **kwargs):
        if partition and shape:
            configurations = get_config_by_shape_and_partition(shape, partition, role)
        elif partition:
            configurations = get_config_by_partition(partition, role)
        elif shape:
            configurations = get_config_by_shape(shape, role)
        else:
            configurations = get_all_configs(role)
        return command(*args, configurations=configurations, **kwargs)
    return wrapper
