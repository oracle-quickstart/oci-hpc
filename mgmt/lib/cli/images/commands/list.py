import click
from lib.ociwrap import list_custom_images
from lib.cli.images.entries import ImageEntry
from lib.cli.output import table_output
from lib.database import get_controller_node, get_used_image_hosts

@click.command('list')
@table_output(ImageEntry)
@click.option('--used', is_flag=True, default=False, show_default=True, help='Only show currently used images.')
@click.option('--compartment', required=False, help='Specify compartment OCID if not controller compartment')
def list_images(used, compartment):
    """List custom images, optionally restricted to images used by nodes."""
    if not compartment:
        controller = get_controller_node()
        compartment = controller.compartment_id
    custom_images=list_custom_images(compartment)
    used_custom_images=[]
    if used:
        nodes_per_image = get_used_image_hosts()
        unique_used_image_ids = set(nodes_per_image)
        for image in custom_images:
            if image.id in unique_used_image_ids:
                used_custom_images.append(image)
    else:
        used_custom_images=custom_images
        nodes_per_image=None
    yield [
        ImageEntry(image.display_name, image.id, image.lifecycle_state,
                   nodes_per_image.get(image.id, []) if nodes_per_image else [])
        for image in used_custom_images
    ]
