"""mvm-client — a dependency-free Python client for the mvm REST API.

    >>> from mvm_client import MvmClient
    >>> mvm = MvmClient(base_url="http://192.168.11.9:8787", token="...")
    >>> mvm.api_version
    '4.0.0'
    >>> [i.name for i in mvm.instances.list()]
    ['dsh']
"""

from .client import MvmClient
from .errors import (
    MvmError,
    MvmTransportError,
    MvmUnsupportedError,
    MvmVersionError,
)
from .models import (
    ExecResult,
    Exposure,
    Gpu,
    Health,
    Instance,
    NameEntry,
    Node,
    Operation,
    Profile,
    Template,
    Token,
    Volume,
    VolumeAttachment,
)

__version__ = "0.10.0"

__all__ = [
    "MvmClient",
    "MvmError",
    "MvmTransportError",
    "MvmVersionError",
    "MvmUnsupportedError",
    "ExecResult", "Exposure", "Gpu", "Health", "Instance",
    "NameEntry", "Node", "Operation", "Profile", "Template", "Token",
    "Volume", "VolumeAttachment",
]
