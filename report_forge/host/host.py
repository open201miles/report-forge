"""The host an application talks to: one provider, a fixed set of operations.

The application supplies trusted host dependencies and the configured provider
name. Request data never reaches discovery or port construction.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping

from .contract import ReportContractError, ReportRequest, WatcherConfig, _opaque
from .ports import PORT_NAMES, SUPPORTED_PORTS, ReportHostPortError, build_report_host_ports
from .provider import ReportProviderAdapter, load_report_provider

log = logging.getLogger(__name__)

_OPERATIONS = frozenset({
    "capabilities", "sources", "prepare", "finish", "status", "cleanup",
    "watcher_status", "watcher_configure", "watcher_tick",
})
_NO_PAYLOAD = ("capabilities", "watcher_status", "watcher_tick")


class ReportProviderRpcError(ValueError):
    """Safe rejection with an HTTP status and a neutral code."""

    def __init__(self, status_code: int, reason_code: str) -> None:
        self.status_code = status_code
        self.reason_code = reason_code
        super().__init__(reason_code)


def _object(value: Any, reason: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ReportProviderRpcError(422, reason)
    return dict(value)


class ReportProviderHost:
    """Validate one operation, hand it to the provider and return its public result.

    ``missing_ports`` names every port the provider did not get, so an application
    can say what is not set up instead of guessing from a provider result.
    """

    def __init__(self, adapter: ReportProviderAdapter, *, missing_ports: tuple[str, ...] = PORT_NAMES) -> None:
        self._adapter = adapter
        self.missing_ports = tuple(missing_ports)

    async def dispatch(self, operation: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if operation not in _OPERATIONS:
            raise ReportProviderRpcError(404, "report_operation_unknown")
        data = _object({} if payload is None else payload, "invalid_report_request")
        expected = {
            "sources": {"subject_ref"},
            "status": {"run_id"},
            "finish": {"run_id", "approval"},
            "cleanup": {"run_id", "approval"},
        }.get(operation, set() if operation in _NO_PAYLOAD else None)
        if expected is not None and set(data) != expected:
            raise ReportProviderRpcError(422, "invalid_report_request")
        adapter = self._adapter
        try:
            if operation in _NO_PAYLOAD:
                return await getattr(adapter, operation)()
            if operation == "sources":
                return await adapter.list_sources(_opaque(data["subject_ref"], "subject_ref"))
            if operation == "prepare":
                ReportRequest.from_wire(data)
                return await adapter.prepare(data)
            if operation == "watcher_configure":
                WatcherConfig.from_wire(data)
                return await adapter.watcher_configure(data)
            run_id = _opaque(data["run_id"], "run_id")
            if operation == "status":
                return await adapter.status(run_id)
            approval = _object(data["approval"], "invalid_report_approval")
            return await getattr(adapter, operation)(run_id, approval)
        except ReportContractError:
            raise ReportProviderRpcError(422, "invalid_report_request") from None


def create_report_provider_host(
    *,
    host_dependencies: Mapping[str, Any] | None,
    provider_name: str,
) -> ReportProviderHost:
    """Build the supported ports and load the configured provider.

    A dependency for a port this package cannot build yet is left out and named in
    ``missing_ports``; an unknown key or a broken configuration makes the host
    unavailable.
    """
    try:
        configured = dict(host_dependencies or {})
        if set(configured) - set(PORT_NAMES):
            raise ReportHostPortError("provider_unavailable")
        ignored = sorted(set(configured) - set(SUPPORTED_PORTS))
        if ignored:
            log.warning("report host: not supported yet, port left out: %s", ", ".join(ignored))
        ports = build_report_host_ports(
            **{name: configured.get(name) for name in SUPPORTED_PORTS}
        )
    except Exception as exc:
        log.warning("report host: port configuration rejected (%s)", type(exc).__name__)
        return ReportProviderHost(ReportProviderAdapter.unavailable("host_port_unavailable"))
    return ReportProviderHost(
        load_report_provider(ports, provider_name=provider_name),
        missing_ports=tuple(name for name in PORT_NAMES if name not in ports),
    )
