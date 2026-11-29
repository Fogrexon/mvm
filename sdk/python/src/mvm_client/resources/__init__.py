"""Resource classes attached to :class:`mvm_client.MvmClient`."""

from ._base import Resource
from .exposes import ExposesResource
from .gpus import GpusResource
from .health import HealthResource
from .instances import InstancesResource
from .names import NamesResource
from .nodes import IpPoolResource, NodesResource
from .operations import OperationsResource
from .operators import OperatorsResource
from .profiles import ProfilesResource
from .templates import TemplatesResource
from .tokens import TokensResource
from .volumes import VolumesResource

__all__ = [
    "Resource", "HealthResource", "InstancesResource", "VolumesResource",
    "NodesResource", "IpPoolResource", "GpusResource", "ProfilesResource",
    "TemplatesResource", "OperatorsResource", "TokensResource",
    "ExposesResource", "NamesResource", "OperationsResource",
]
