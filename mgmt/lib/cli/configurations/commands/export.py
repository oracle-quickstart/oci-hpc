"""Export configurations in the existing importable queues document format."""

import json
from collections import defaultdict

import click
import yaml
from lib.cli.configurations.selection import configuration_selection


@click.command()
@click.option('--format', 'output_format', type=click.Choice(['yaml', 'json']), default='yaml', show_default=True)
@click.option('--output_file', type=click.File('w'), default='-', help='Export destination; defaults to stdout.')
@configuration_selection
def export(configurations, output_format, output_file):
    """Export an importable queues document for configurations create from-file."""
    queues = defaultdict(list)

    for config in configurations:
        instance_type = {
            "name": config.name,
            "role": config.role,
            "default": False,  # we'll update this below
            "shape": config.shape,
            "change_hostname": config.change_hostname,  # fallback logic
            "hostname_convention": config.hostname_convention,  # fallback logic
            "permanent": config.permanent,
            "rdma_enabled": config.rdma_enabled,
            "stand_alone": config.stand_alone,
            "max_number_nodes": config.max_number_nodes,
            "max_cluster_size": 50,
            "max_cluster_count": 1000,
            "region": config.region,
            "availability_domain": config.availability_domain,
            "private_subnet": config.private_subnet_cidr,
            "private_subnet_id": config.private_subnet_id,
            "image_id": config.image_id,
            "target_compartment_id": config.target_compartment_id,
            "boot_volume_size": config.boot_volume_size,
            "use_marketplace_image": config.use_marketplace_image,
            "use_compute_agent": True,
            "instance_pool_ocpus": config.instance_pool_ocpus,
            "instance_pool_memory": config.instance_pool_memory,
            "instance_pool_custom_memory": config.instance_pool_custom_memory,
            "marketplace_listing": config.marketplace_listing,
            "hyperthreading": config.hyperthreading,
            "preemptible": config.preemptible
        }
        queues[config.partition].append(instance_type)
    yaml_queues = []
    for idx, (partition, instances) in enumerate(queues.items()):
        for i, inst in enumerate(instances):
            inst["default"] = (i == 0)
        yaml_queues.append({
            "name": partition,
            "default": (idx == 0),
            "instance_types": instances
        })

    final_yaml = {"queues": yaml_queues}

    if output_format == 'yaml':
        yaml.safe_dump(final_yaml, output_file, sort_keys=False)
    else:
        json.dump(final_yaml, output_file, indent=2)
        output_file.write('\n')
