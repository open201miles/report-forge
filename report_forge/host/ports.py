"""Generic host ports a report provider receives: operator confirmation and Word template.

Ports for a document reader, an anonymizer and a model route are not part of this
package yet. They stay absent, so a provider that needs them reports unavailable.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..services.word_template_service import WordTemplateService
from .contract import ReportContractError, _opaque, _wire, is_neutral_reason_code
from .render_plan import RENDER_PLAN_SCHEMA, RenderPlanError, execute_render_plan

PORT_NAMES = (
    "word_template", "operator_confirmation", "document_reader", "anonymizer",
    "local_model", "cloud_model",
)
SUPPORTED_PORTS = ("word_template", "operator_confirmation")

def _reason(value: Any, fallback: str) -> str:
    if is_neutral_reason_code(value):
        return value
    return fallback if is_neutral_reason_code(fallback) else "provider_unavailable"

async def _resolve(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value

class ReportHostPortError(RuntimeError):
    """Redacted failure from an explicitly configured host port."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = _reason(reason_code, "host_port_unavailable")
        super().__init__(self.reason_code)

class OperatorConfirmationPort:
    """Verify host-issued confirmation receipts; this port cannot issue consent."""

    _BINDINGS = {
        "report.mode_consent": {
            "action", "request_id", "request_digest", "subject_ref", "mode", "template_id", "expires_at",
        },
        "report.finish": {"action", "run_id", "preview_ref", "request_digest", "mode"},
        "report.cleanup": {"action", "run_id", "request_digest", "delete_sources"},
        "report.watcher.configure": {"action", "config_digest", "expires_at"},
    }

    def __init__(self, verifier: Any) -> None:
        self._verifier = verifier

    @staticmethod
    def _expiry(value: Any) -> str:
        if not isinstance(value, str):
            raise ReportHostPortError("operator_confirmation_invalid")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ReportHostPortError("operator_confirmation_invalid") from None
        if parsed.tzinfo is None:
            raise ReportHostPortError("operator_confirmation_invalid")
        normalized = parsed.astimezone(timezone.utc)
        if normalized <= datetime.now(timezone.utc):
            raise ReportHostPortError("operator_confirmation_expired")
        return normalized.isoformat().replace("+00:00", "Z")

    @classmethod
    def _binding(cls, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, Mapping) or any(not isinstance(k, str) for k in raw):
            raise ReportHostPortError("operator_confirmation_invalid")
        binding = dict(raw)
        action = binding.get("action")
        if not isinstance(action, str) or action not in cls._BINDINGS or set(binding) != cls._BINDINGS[action]:
            raise ReportHostPortError("operator_confirmation_invalid")
        digest_key = "config_digest" if action == "report.watcher.configure" else "request_digest"
        if not isinstance(binding.get(digest_key), str) or re.fullmatch(r"[0-9a-f]{64}", binding[digest_key]) is None:
            raise ReportHostPortError("operator_confirmation_invalid")
        if action in {"report.mode_consent", "report.finish"}:
            if binding.get("mode") not in {"local", "cloud", "hybrid"}:
                raise ReportHostPortError("operator_confirmation_invalid")
        if action == "report.mode_consent":
            if (not isinstance(binding.get("subject_ref"), str)
                    or re.fullmatch(r"sub_[0-9a-f]{48}", binding["subject_ref"]) is None):
                raise ReportHostPortError("operator_confirmation_invalid")
            _opaque(binding.get("request_id"), "request_id")
            _opaque(binding.get("template_id"), "template_id")
        if action == "report.finish":
            _opaque(binding.get("run_id"), "run_id")
            _opaque(binding.get("preview_ref"), "preview_ref")
        if action == "report.cleanup":
            _opaque(binding.get("run_id"), "run_id")
            if type(binding.get("delete_sources")) is not bool:
                raise ReportHostPortError("operator_confirmation_invalid")
        if "expires_at" in binding:
            binding["expires_at"] = cls._expiry(binding["expires_at"])
        return binding

    async def verify_confirmation(self, confirmation: str, expected_binding: Any) -> dict[str, Any]:
        confirmation_ref = _opaque(confirmation, "confirmation_ref")
        binding = self._binding(expected_binding)
        verifier = _require_port_method(self._verifier, "verify_confirmation")
        try:
            data = _wire(await _resolve(verifier(confirmation_ref, binding)))
            required = {"verified", "operator_confirmed", "binding", "proof_ref", "expires_at"}
            if set(data) != required or data.get("verified") is not True or data.get("operator_confirmed") is not True:
                raise ReportHostPortError("operator_confirmation_invalid")
            verified_binding = self._binding(data.get("binding"))
            if verified_binding != binding:
                raise ReportHostPortError("operator_confirmation_binding_mismatch")
            proof_ref = _opaque(data.get("proof_ref"), "proof_ref")
            expiry = self._expiry(data.get("expires_at"))
            if "expires_at" in binding:
                bound_expiry = datetime.fromisoformat(binding["expires_at"].replace("Z", "+00:00"))
                proof_expiry = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                if proof_expiry < bound_expiry:
                    raise ReportHostPortError("operator_confirmation_binding_mismatch")
            return {
                "verified": True,
                "operator_confirmed": True,
                "binding": binding,
                "proof_ref": proof_ref,
                "expires_at": expiry,
            }
        except ReportHostPortError:
            raise
        except Exception:
            raise ReportHostPortError("operator_confirmation_unavailable") from None

def _require_port_method(port: Any, name: str) -> Any:
    method = getattr(port, name, None)
    if not callable(method):
        raise ReportHostPortError("host_port_unavailable")
    return method


def _json_value(value: Any) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ReportHostPortError("invalid_report_data") from None
    if len(encoded.encode("utf-8")) > 2_000_000:
        raise ReportHostPortError("report_data_too_large")
    return encoded


def _readable_value(value: Any) -> str:
    """Placeholder text for Word: lists and fields line by line, never as a JSON block."""
    _json_value(value)  # validation and size limit
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "Ja" if value else "Nein"
    if isinstance(value, Mapping):
        return "\n".join(
            f"{k}: {_readable_value(v)}" for k, v in value.items() if v not in ("", None, [], {})
        )
    if isinstance(value, (list, tuple)):
        return "\n".join(_readable_value(v) for v in value)
    return "" if value is None else str(value)


def _artifact_ref_list(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)) or len(raw) > 256:
        raise ReportContractError("invalid_artifact_refs")
    refs = tuple(_opaque(item, "artifact_ref") for item in raw)
    if len(set(refs)) != len(refs):
        raise ReportContractError("duplicate_artifact_ref")
    return refs


async def _delete_run_artifacts(store: Any, run_id: str, refs: tuple[str, ...]) -> dict[str, Any]:
    if not refs:
        return {"complete": True, "deleted_count": 0}
    delete = getattr(store, "delete", None)
    if not callable(delete):
        return {"complete": False, "deleted_count": 0}
    deleted = 0
    for ref in refs:
        try:
            result = await _resolve(delete(run_id, ref))
            if result is True or (isinstance(result, Mapping) and dict(result) == {"deleted": True}):
                deleted += 1
        except Exception:
            continue
    return {"complete": deleted == len(refs), "deleted_count": deleted}

class WordTemplatePort:
    """Render a generic mapping through WordTemplateService and opaque storage.

    The provider binds its own trusted resolver once. It returns only
    bytes, media type, and a revision; no template path crosses this adapter.
    """

    def __init__(
        self,
        artifact_store: Any,
        *,
        service: Any = None,
    ) -> None:
        if service is None:
            service = WordTemplateService()
        self._service = service
        self._template_resolver = None
        self._artifact_store = artifact_store

    def bind_resolver(self, resolver: Any) -> None:
        """Bind exactly one registry resolver of the provider; never accept a request path."""
        if self._template_resolver is not None:
            raise ReportHostPortError("template_resolver_already_bound")
        if not callable(getattr(resolver, "resolve", None)):
            raise ReportHostPortError("template_resolver_unavailable")
        self._template_resolver = resolver

    async def _template_snapshot(self, template_id: str, expected_revision: str) -> tuple[bytes, str, str]:
        if self._template_resolver is None:
            raise ReportHostPortError("template_unavailable")
        resolver = _require_port_method(self._template_resolver, "resolve")
        try:
            raw = await _resolve(resolver(template_id, expected_revision=expected_revision))
            data = _wire(raw)
            if set(data) != {"available", "content", "revision", "media_type"}:
                raise ReportHostPortError("template_unavailable")
            if data.get("available") is not True:
                raise ReportHostPortError("template_unavailable")
            revision = _opaque(data.get("revision"), "template_revision")
            content = data.get("content")
            if not isinstance(content, bytes) or not content or len(content) > 32_000_000:
                raise ReportHostPortError("template_unavailable")
            if data.get("media_type") != "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
                raise ReportHostPortError("template_unavailable")
            if revision != expected_revision:
                raise ReportHostPortError("template_revision_changed")
            return content, revision, hashlib.sha256(content).hexdigest()
        except ReportHostPortError:
            raise
        except Exception:
            raise ReportHostPortError("template_unavailable") from None

    async def render_draft(
        self,
        schema_version: str,
        report: Mapping[str, Any],
        template_id: str,
        expected_revision: str,
        *,
        run_id: str,
    ) -> dict[str, str]:
        _opaque(run_id, "run_id")
        _opaque(template_id, "template_id")
        _opaque(expected_revision, "template_revision")
        if not isinstance(schema_version, str) or not schema_version or len(schema_version) > 128:
            raise ReportHostPortError("invalid_report_schema")
        if not isinstance(report, Mapping) or len(report) > 512 or any(not isinstance(k, str) for k in report):
            raise ReportHostPortError("invalid_report_data")
        content, revision, content_sha = await self._template_snapshot(template_id, expected_revision)
        placeholders: dict[str, str] = {}

        def collect(mapping: Mapping[str, Any], prefix: str) -> None:
            # Nested fields are also addressable as {{header.name}}.
            for key, value in mapping.items():
                if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
                    raise ReportHostPortError("invalid_report_data")
                path = prefix + key
                placeholders["{{" + path + "}}"] = _readable_value(value)
                if isinstance(value, Mapping):
                    collect(value, path + ".")
                if len(placeholders) > 512:
                    raise ReportHostPortError("invalid_report_data")

        if schema_version != RENDER_PLAN_SCHEMA:
            collect(report, "")

        try:
            with tempfile.TemporaryDirectory(prefix="report-render-") as directory:
                template_copy = Path(directory) / "template.docx"
                output_path = Path(directory) / "draft.docx"
                template_copy.write_bytes(content)
                document = self._service.load_template(str(template_copy))
                if schema_version == RENDER_PLAN_SCHEMA:
                    # The provider's own render plan: markers, values and generic operations, carried out as a whole.
                    try:
                        execute_render_plan(self._service, document, report)
                    except RenderPlanError as exc:
                        raise ReportHostPortError(str(exc)) from None
                else:
                    self._service.replace_placeholders(document, placeholders)
                self._service.save(document, str(output_path))
                output = output_path.read_bytes()
            if len(output) > 32_000_000:
                raise ReportHostPortError("rendered_artifact_too_large")
            # Re-read the trusted registry and the source hash immediately before
            # storing the artifact; edits during rendering invalidate this draft.
            current_content, current_revision, current_sha = await self._template_snapshot(
                template_id, expected_revision
            )
            if (current_revision != revision or current_sha != content_sha
                    or hashlib.sha256(current_content).hexdigest() != content_sha):
                raise ReportHostPortError("template_revision_changed")
            put = _require_port_method(self._artifact_store, "put")
            output_sha = hashlib.sha256(output).hexdigest()
            stored = await _resolve(put(run_id, output, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"))
            result = _wire(stored)
            if set(result) != {"artifact_ref", "content_sha256"}:
                raise ReportHostPortError("artifact_store_unavailable")
            artifact_ref = _opaque(result.get("artifact_ref"), "artifact_ref")
            if result.get("content_sha256") != output_sha:
                raise ReportHostPortError("artifact_store_unavailable")
            return {"artifact_ref": artifact_ref, "template_revision": revision}
        except ReportHostPortError:
            raise
        except Exception:
            raise ReportHostPortError("template_render_failed") from None

    async def delete_run_artifacts(self, run_id: str, artifact_refs: Any) -> dict[str, Any]:
        safe_run_id = _opaque(run_id, "run_id")
        refs = _artifact_ref_list(artifact_refs)
        return await _delete_run_artifacts(self._artifact_store, safe_run_id, refs)

def _trusted_config(raw: Any, allowed: set[str], field: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or any(not isinstance(key, str) for key in raw):
        raise ReportHostPortError(f"invalid_{field}_configuration")
    data = dict(raw)
    if not set(data) <= allowed:
        raise ReportHostPortError(f"invalid_{field}_configuration")
    return data

def build_report_host_ports(
    *,
    word_template: Mapping[str, Any] | None = None,
    operator_confirmation: Any = None,
) -> dict[str, Any]:
    """Build the configured ports from trusted host settings, never from request fields.

    Missing ports stay absent, so an installed provider can report ``unavailable``
    without guessing a path, a service or a consent.
    """
    ports: dict[str, Any] = {}
    word = _trusted_config(word_template, {"artifact_store", "service"}, "word_template")
    if word is not None:
        if "artifact_store" not in word:
            raise ReportHostPortError("incomplete_word_template_configuration")
        _require_port_method(word["artifact_store"], "put")
        ports["word_template"] = WordTemplatePort(word["artifact_store"], service=word.get("service"))
    if operator_confirmation is not None:
        if not callable(getattr(operator_confirmation, "verify_confirmation", None)):
            raise ReportHostPortError("operator_confirmation_unavailable")
        ports["operator_confirmation"] = OperatorConfirmationPort(operator_confirmation)
    return ports
