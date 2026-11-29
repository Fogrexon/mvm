"""Resource classes attached to :class:`mvm_client.MvmClient`."""

from ._base import Resource
from .cpu import CpuResource
from .exposes import ExposesResource
from .gpus import GpusResource
from .health import HealthResource
from .instances import InstancesResource
from .names import NamesResource
from .nodes import GuestsResource, IpPoolResource, NodesResource, ProvidersResource
from .operations import OperationsResource
from .profiles import ProfilesResource
from .sessions import SessionsResource
from .tokens import TokensResource
from .update import UpdateResource
from .volumes import VolumesResource

__all__ = [
    "Resource", "HealthResource", "InstancesResource", "VolumesResource",
    "NodesResource", "GuestsResource", "IpPoolResource", "ProvidersResource",
    "GpusResource", "CpuResource", "ProfilesResource", "TokensResource",
    "ExposesResource", "NamesResource", "SessionsResource",
    "OperationsResource", "UpdateResource",
]
