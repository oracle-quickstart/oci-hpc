"""Image columns shared by table and machine-readable output."""

from dataclasses import dataclass, field


@dataclass
class ImageEntry:
    name: str
    ocid: str
    state: str
    nodes: list[str] = field(default_factory=list, metadata={"hosts": True})
