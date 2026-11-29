"""Resource classes attached to :class:`mvm_client.MvmClient`."""

from ._base import Resource
from .exposes import ExposesResource
from .gpus import GpusResource
from .health import HealthResource
from .instances import InstancesResource
from .names import NamesResource
from .nodes import GuestsResource, IpPoolResource, NodesResource
from .operations import OperationsResource
from .profiles import ProfilesResource
from .tokens import TokensResource
from .volumes import VolumesResource

__all__ = [
    "Resource", "HealthResource", "InstancesResource", "VolumesResource",
    "NodesResource", "GuestsResource", "IpPoolResource",
    "GpusResource", "ProfilesResource", "TokensResource",
    "ExposesResource", "NamesResource", "OperationsResource",
]
