"""Host side of the ``ellmos.report-provider.v1`` contract.

An application loads one installed report provider through this package and calls
it with ``await host.dispatch(operation, payload)``. See
``examples/example_report_provider.py`` for a small provider with invented data.
"""
from .contract import SCHEMA, ReportContractError, ReportRequest
from .host import ReportProviderHost, ReportProviderRpcError, create_report_provider_host
from .ports import PORT_NAMES, SUPPORTED_PORTS, ReportHostPortError
from .provider import (
    ENTRY_POINT_GROUP,
    HOST_DEPENDENCIES_GROUP,
    load_report_host_dependencies,
    load_report_provider,
)

__all__ = [
    "ENTRY_POINT_GROUP",
    "HOST_DEPENDENCIES_GROUP",
    "PORT_NAMES",
    "SCHEMA",
    "SUPPORTED_PORTS",
    "ReportContractError",
    "ReportHostPortError",
    "ReportProviderHost",
    "ReportProviderRpcError",
    "ReportRequest",
    "create_report_provider_host",
    "load_report_host_dependencies",
    "load_report_provider",
]
