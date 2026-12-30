"""Entry-point discovery and a validating facade for report providers.

This module imports no concrete report package. Providers are discovered through
``ellmos.report_providers`` and receive only the trusted host ports supplied by
the caller. All lifecycle methods are async.
"""
from __future__ import annotations

import importlib.metadata
import re
from typing import Any, Mapping

from .contract import (
    SCHEMA,
    CleanupApproval,
    PreparedRun,
    ProviderCapabilities,
    ReportApproval,
    ReportContractError,
    ReportRequest,
    ReportResult,
    WatcherConfig,
    _opaque,
    _wire,
    is_neutral_reason_code,
)
from .ports import _artifact_ref_list, _reason, _resolve

ENTRY_POINT_GROUP = "ellmos.report_providers"
HOST_DEPENDENCIES_GROUP = "ellmos.report_host_dependencies"

_SOURCE_MEDIA_TYPES = frozenset({
    "text/plain",
    "text/markdown",
    "application/msword",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "message/rfc822",
    "application/vnd.ms-outlook",
})
_SAFE_STATES = frozenset({
    "disabled", "enabled", "queued", "prepared", "running", "draft", "blocked",
    "unavailable", "unknown", "cleaned", "cleanup_failed",
})


class UnavailableReportProvider:
    """Safe result when no uniquely selected provider is installed."""

    def __init__(self, reason_code: str = "provider_missing") -> None:
        self._reason_code = _reason(reason_code, "provider_missing")

    async def capabilities(self) -> dict[str, Any]:
        mode_statuses = {
            mode: {"available": False, "reason_code": self._reason_code}
            for mode in ("local", "cloud", "hybrid")
        }
        return {
            "schema": SCHEMA,
            "available": False,
            "modes": [],
            "watcher_available": False,
            "mode_statuses": mode_statuses,
            "reason_code": self._reason_code,
        }

    async def prepare(self, request: Mapping[str, Any]) -> dict[str, Any]:
        parsed = ReportRequest.from_wire(request)
        return PreparedRun(
            run_id=None,
            status="unavailable",
            preview_ref=None,
            expires_at=None,
            request_digest=parsed.digest,
            source_revision=None,
            template_revision=None,
            source_count=0,
            reason_code=self._reason_code,
        ).to_wire()

    async def finish(self, run_id: str, approval: Mapping[str, Any]) -> dict[str, Any]:
        safe_run_id = _opaque(run_id, "run_id")
        return ReportResult(
            safe_run_id, "unavailable", "none", self._reason_code, ()
        ).to_wire()

    async def status(self, run_id: str) -> dict[str, Any]:
        safe_run_id = _opaque(run_id, "run_id")
        return {
            "schema": SCHEMA,
            "run_id": safe_run_id,
            "status": "unavailable",
            "reason_code": self._reason_code,
            "review_required": True,
        }

    async def cleanup(self, run_id: str, approval: Mapping[str, Any]) -> dict[str, Any]:
        safe_run_id = _opaque(run_id, "run_id")
        return {
            "schema": SCHEMA,
            "run_id": safe_run_id,
            "status": "unavailable",
            "reason_code": self._reason_code,
            "sources_retained": True,
        }

    async def watcher_status(self) -> dict[str, Any]:
        return {"schema": SCHEMA, "status": "disabled", "enabled": False}


class ReportProviderAdapter:
    """Validate and privacy-project calls to a structurally compatible provider."""

    def __init__(self, provider: Any) -> None:
        self._provider = provider

    @classmethod
    def unavailable(cls, reason_code: str) -> "ReportProviderAdapter":
        return cls(UnavailableReportProvider(reason_code))

    async def capabilities(self) -> dict[str, Any]:
        try:
            raw = await _resolve(self._provider.capabilities())
            return ProviderCapabilities.from_wire(raw).to_wire()
        except Exception:
            return await UnavailableReportProvider("provider_unavailable").capabilities()

    async def list_sources(self, subject_ref: str) -> dict[str, Any]:
        """Project a complete provider catalog into opaque metadata only."""
        safe_subject_ref = _opaque(subject_ref, "subject_ref")
        unavailable = {"schema": SCHEMA, "complete": False, "sources": []}
        if re.fullmatch(r"sub_[0-9a-f]{48}", safe_subject_ref) is None:
            raise ReportContractError("invalid_subject_ref")
        method = getattr(self._provider, "list_sources", None)
        if not callable(method):
            return unavailable
        try:
            data = _wire(await _resolve(method(safe_subject_ref)))
            if (set(data) != {"schema", "complete", "sources"} or data.get("schema") != SCHEMA
                    or type(data.get("complete")) is not bool):
                return unavailable
            raw_sources = data.get("sources")
            if not isinstance(raw_sources, (list, tuple)) or len(raw_sources) > 200:
                return unavailable
            if data["complete"] is False:
                # A partial result must not look like an empty inventory.
                return unavailable
            sources: list[dict[str, str]] = []
            seen_refs: set[str] = set()
            for raw_source in raw_sources:
                source = _wire(raw_source)
                if set(source) != {"source_ref", "source_revision", "media_type"}:
                    return unavailable
                source_ref = _opaque(source.get("source_ref"), "source_ref")
                if re.fullmatch(r"src_[0-9a-f]{48}", source_ref) is None or source_ref in seen_refs:
                    return unavailable
                revision = source.get("source_revision")
                media_type = source.get("media_type")
                if (not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{64}", revision) is None
                        or not isinstance(media_type, str) or media_type not in _SOURCE_MEDIA_TYPES):
                    return unavailable
                seen_refs.add(source_ref)
                sources.append({
                    "source_ref": source_ref,
                    "source_revision": revision,
                    "media_type": media_type,
                })
            return {"schema": SCHEMA, "complete": True, "sources": sources}
        except Exception:
            return unavailable

    async def prepare(self, request: Any) -> dict[str, Any]:
        parsed = ReportRequest.from_wire(request)
        try:
            raw = await _resolve(self._provider.prepare(parsed.to_wire()))
            prepared = PreparedRun.from_wire(raw, expected_digest=parsed.digest)
            if prepared.status == "prepared" and prepared.goal_source != parsed.goal_source:
                raise ReportContractError("goal_source_preview_mismatch")
            return prepared.to_wire()
        except ReportContractError:
            raise
        except Exception:
            return PreparedRun(
                run_id=None,
                status="unavailable",
                preview_ref=None,
                expires_at=None,
                request_digest=parsed.digest,
                source_revision=None,
                template_revision=None,
                source_count=0,
                reason_code="provider_unavailable",
            ).to_wire()

    async def finish(self, run_id: str, approval: Any) -> dict[str, Any]:
        safe_run_id = _opaque(run_id, "run_id")
        parsed_approval = ReportApproval.from_wire(approval)
        try:
            raw = await _resolve(self._provider.finish(safe_run_id, parsed_approval.to_wire()))
            return ReportResult.from_wire(raw, expected_run_id=safe_run_id).to_wire()
        except ReportContractError:
            raise
        except Exception:
            return ReportResult(
                safe_run_id, "unavailable", "unknown", "provider_unavailable", ()
            ).to_wire()

    async def status(self, run_id: str) -> dict[str, Any]:
        safe_run_id = _opaque(run_id, "run_id")
        try:
            data = _wire(await _resolve(self._provider.status(safe_run_id)))
            required = {"schema", "run_id", "status", "review_required"}
            # artifact_refs (opaque refs of the finished draft) are allowed only for a draft: a client that lost the finish answer
            # (timeout) reads them from here.
            allowed = required | {"reason_code"} | ({"artifact_refs"} if data.get("status") == "draft" else set())
            if not required <= set(data) <= allowed:
                raise ReportContractError("invalid_status_shape")
            if (data.get("schema") != SCHEMA or data.get("run_id") != safe_run_id
                    or data.get("review_required") is not True):
                raise ReportContractError("invalid_status")
            status = data.get("status")
            if status not in _SAFE_STATES:
                raise ReportContractError("invalid_status")
            if "reason_code" in data and (
                not is_neutral_reason_code(data["reason_code"])
            ):
                raise ReportContractError("invalid_status_reason")
            result: dict[str, Any] = {
                "schema": SCHEMA,
                "run_id": safe_run_id,
                "status": status,
                "review_required": True,
            }
            if "reason_code" in data:
                result["reason_code"] = _reason(data["reason_code"], "provider_unavailable")
            if "artifact_refs" in data:
                result["artifact_refs"] = list(_artifact_ref_list(data["artifact_refs"]))
            return result
        except Exception:
            return {
                "schema": SCHEMA,
                "run_id": safe_run_id,
                "status": "unknown",
                "reason_code": "provider_unavailable",
                "review_required": True,
            }

    async def cleanup(self, run_id: str, approval: Any) -> dict[str, Any]:
        safe_run_id = _opaque(run_id, "run_id")
        consent = CleanupApproval.from_wire(approval, expected_run_id=safe_run_id)
        if consent.delete_sources:
            # Source deletion is intentionally unsupported until the neutral
            # result can represent partial or unknown retention honestly.
            return {
                "schema": SCHEMA,
                "run_id": safe_run_id,
                "status": "blocked",
                "reason_code": "source_deletion_unsupported",
                "sources_retained": True,
            }
        try:
            data = _wire(await _resolve(self._provider.cleanup(safe_run_id, consent.to_wire())))
            required = {"schema", "run_id", "status", "sources_retained"}
            if frozenset(data) not in {frozenset(required), frozenset(required | {"reason_code"})}:
                raise ReportContractError("invalid_cleanup_shape")
            if data.get("schema") != SCHEMA or data.get("run_id") != safe_run_id:
                raise ReportContractError("invalid_cleanup")
            status = data.get("status")
            if status not in {"cleaned", "blocked", "cleanup_failed", "unavailable", "unknown"}:
                raise ReportContractError("invalid_cleanup")
            retained = data.get("sources_retained")
            if type(retained) is not bool:
                raise ReportContractError("invalid_cleanup")
            if "reason_code" in data and (
                not is_neutral_reason_code(data["reason_code"])
            ):
                raise ReportContractError("invalid_cleanup_reason")
            result = {
                "schema": SCHEMA,
                "run_id": safe_run_id,
                "status": status,
                "sources_retained": retained,
            }
            if "reason_code" in data:
                result["reason_code"] = _reason(data["reason_code"], "cleanup_failed")
            return result
        except Exception:
            return {
                "schema": SCHEMA,
                "run_id": safe_run_id,
                "status": "unknown",
                "reason_code": "cleanup_failed",
                "sources_retained": True,
            }

    async def watcher_configure(self, config: Any) -> dict[str, Any]:
        parsed = WatcherConfig.from_wire(config)
        return await self._watcher_call("watcher_configure", parsed.to_wire())

    async def watcher_status(self) -> dict[str, Any]:
        if not callable(getattr(self._provider, "watcher_status", None)):
            return {"schema": SCHEMA, "status": "disabled", "enabled": False}
        return await self._watcher_call("watcher_status")

    async def watcher_tick(self, now: str | None = None) -> dict[str, Any]:
        return await self._watcher_call("watcher_tick", now)

    async def _watcher_call(self, method_name: str, *args: Any) -> dict[str, Any]:
        method = getattr(self._provider, method_name, None)
        if not callable(method):
            return {"schema": SCHEMA, "status": "disabled", "enabled": False}
        try:
            raw = await _resolve(method(*args))
            data = _wire(raw)
            required = {"schema", "status", "enabled"}
            if frozenset(data) not in {frozenset(required), frozenset(required | {"reason_code"})}:
                raise ReportContractError("invalid_watcher_response_shape")
            status = data.get("status")
            enabled = data.get("enabled")
            if data.get("schema") != SCHEMA or status not in _SAFE_STATES or type(enabled) is not bool:
                raise ReportContractError("invalid_watcher_response")
            if "reason_code" in data and (
                not is_neutral_reason_code(data["reason_code"])
            ):
                raise ReportContractError("invalid_watcher_reason")
            result = {"schema": SCHEMA, "status": status, "enabled": enabled}
            if "reason_code" in data:
                result["reason_code"] = _reason(data["reason_code"], "watcher_unavailable")
            return result
        except Exception:
            return {
                "schema": SCHEMA,
                "status": "unknown",
                "enabled": False,
                "reason_code": "watcher_unavailable",
            }


def _entry_points(group: str) -> list[Any]:
    return list(importlib.metadata.entry_points(group=group))


def load_report_host_dependencies(provider_name: str) -> dict[str, Any] | None:
    """Call the one installed host-dependency factory of ``provider_name``, with no fallback.

    ``provider_name`` is trusted application configuration. The factory resolves
    its own configuration; plugin errors and paths are never passed on.
    """
    if not isinstance(provider_name, str) or re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", provider_name) is None:
        return None
    try:
        matches = [entry for entry in _entry_points(HOST_DEPENDENCIES_GROUP) if entry.name == provider_name]
        if len(matches) != 1:
            return None
        dependencies = matches[0].load()()
        return dependencies if type(dependencies) is dict else None
    except Exception:
        return None


def load_report_provider(
    host_ports: Mapping[str, Any] | None = None,
    *,
    provider_name: str | None = None,
) -> ReportProviderAdapter:
    """Load one optional installed entry point without installing or starting it.

    ``provider_name`` is trusted application configuration, never request data.
    Ambiguous registries fail closed rather than selecting an arbitrary provider.
    """
    try:
        entries = _entry_points(ENTRY_POINT_GROUP)
        if provider_name is not None:
            entries = [entry for entry in entries if entry.name == provider_name]
        if not entries:
            return ReportProviderAdapter.unavailable("provider_missing")
        if len(entries) != 1:
            return ReportProviderAdapter.unavailable("provider_ambiguous")
        factory = entries[0].load()
        if not callable(factory):
            return ReportProviderAdapter.unavailable("provider_invalid")
        provider = factory(dict(host_ports or {}))
        if not all(callable(getattr(provider, name, None)) for name in ("capabilities", "prepare", "finish", "status", "cleanup")):
            return ReportProviderAdapter.unavailable("provider_invalid")
        return ReportProviderAdapter(provider)
    except Exception:
        return ReportProviderAdapter.unavailable("provider_unavailable")


def report_result_for_error(run_id: str, reason_code: str, *, effect: str = "none") -> dict[str, Any]:
    """Create a safe, content-free failure result for callers."""
    safe_run_id = _opaque(run_id, "run_id")
    if effect not in {"none", "unknown"}:
        effect = "none"
    return ReportResult(
        safe_run_id, "blocked", effect, _reason(reason_code, "request_blocked"), ()
    ).to_wire()
