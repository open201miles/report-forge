"""Contract, facade, confirmation and Word template port; invented data only."""
from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest

from report_forge.host.contract import (
    PROVIDER_REASON_CODES,
    SCHEMA,
    PreparedRun,
    ProviderCapabilities,
    ReportContractError,
    ReportRequest,
    ReportResult,
    WatcherConfig,
)
from report_forge.host.ports import OperatorConfirmationPort, ReportHostPortError, WordTemplatePort
from report_forge.host.provider import ReportProviderAdapter
from report_forge.services.word_template_service import WordTemplateService


_SUBJECT_REF = "sub_" + "1" * 48


_SOURCE_REF = "src_" + "2" * 48


_SOURCE_REVISION = hashlib.sha256(b"synthetic source bytes").hexdigest()


_TEMPLATE_REVISION = "template_revision_1"


_DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


_CAPABILITIES = {
    "schema": SCHEMA,
    "available": True,
    "modes": ["local"],
    "watcher_available": True,
    "mode_statuses": {
        "local": {"available": True},
        "cloud": {"available": False, "reason_code": "cloud_consent_unavailable"},
        "hybrid": {"available": False, "reason_code": "hybrid_policy_unavailable"},
    },
}


def _request_wire():
    from datetime import datetime, timedelta, timezone

    stable = {
        "schema": SCHEMA,
        "request_id": "request-opaque-1",
        "subject_ref": _SUBJECT_REF,
        "source_refs": [_SOURCE_REF],
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "mode": "local",
        "template_id": "template-opaque-1",
    }
    digest = hashlib.sha256(
        json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        **stable,
        "mode_consent": {
            "mode": "local",
            "consent_ref": "consent-opaque-1",
            "request_id": stable["request_id"],
            "request_digest": digest,
            "approved": True,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        },
    }


async def test_goal_source_binding_round_trips_and_requires_a_matching_prepared_echo():
    from datetime import datetime, timedelta, timezone

    original = _request_wire()
    request = dict(original)
    goal_source = {"source_ref": _SOURCE_REF, "source_revision": _SOURCE_REVISION}
    request["goal_source"] = goal_source
    with pytest.raises(ReportContractError, match="consent_request_digest_mismatch"):
        ReportRequest.from_wire(request)
    stable = {key: value for key, value in request.items() if key != "mode_consent"}
    digest = hashlib.sha256(
        json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    request["mode_consent"] = {**original["mode_consent"], "request_digest": digest}
    assert ReportRequest.from_wire(original).to_wire() == original
    assert ReportRequest.from_wire(request).to_wire() == request
    with pytest.raises(ReportContractError, match="invalid_goal_source"):
        ReportRequest.from_wire({**request, "goal_source": {**goal_source, "source_ref": "src_" + "a" * 48}})

    async def prepare(incoming):
        assert incoming == request
        return {
            "schema": SCHEMA, "run_id": "run_fixture", "status": "prepared", "preview_ref": "preview_fixture",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            "request_digest": digest, "source_revision": _SOURCE_REVISION, "template_revision": _TEMPLATE_REVISION,
            "source_count": 1, "reason_code": None, **echo,
        }

    echo = {}
    adapter = ReportProviderAdapter(SimpleNamespace(prepare=prepare))
    with pytest.raises(ReportContractError, match="goal_source_preview_mismatch"):
        await adapter.prepare(request)
    echo["goal_source"] = goal_source
    assert (await adapter.prepare(request))["goal_source"] == goal_source


def _watcher_wire(*, enabled=True, subject_refs=None):
    from datetime import datetime, timedelta, timezone

    return {
        "schema": SCHEMA,
        "enabled": enabled,
        "auto_finish": False,
        "subject_refs": [_SUBJECT_REF] if subject_refs is None and enabled else (subject_refs or []),
        "mode": "local",
        "template_id": "template-opaque-1",
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "consent_ref": "consent-opaque-1",
        "consent_expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
    }


def test_capabilities_wire_keeps_per_mode_availability_and_neutral_reasons():
    parsed = ProviderCapabilities.from_wire(_CAPABILITIES)

    assert parsed.to_wire() == {
        **_CAPABILITIES,
        "modes": ["local"],
    }


def test_provider_reason_vocabulary_matches_the_normalized_facade_set():
    assert PROVIDER_REASON_CODES == frozenset({
        "prepared", "draft_created", "cleanup_completed", "watcher_configured",
        "watcher_state_read", "watcher_tick_completed", "provider_configured",
        "provider_not_configured", "provider_unavailable", "provider_invalid_request",
        "provider_consent_denied", "provider_consent_expired", "provider_source_unavailable",
        "provider_source_changed", "provider_template_unavailable", "provider_template_changed",
        "provider_run_store_unavailable", "provider_run_conflict", "provider_finish_denied",
        "provider_route_unverified", "provider_anonymization_unsupported",
        "provider_anonymization_receipt_invalid", "provider_hybrid_schema_invalid",
        "provider_report_schema_invalid", "provider_render_unavailable", "provider_effect_unknown",
        "provider_cleanup_denied", "provider_cleanup_unavailable", "provider_cleanup_partial",
        "provider_run_not_found", "provider_watcher_disabled", "provider_watcher_unavailable",
        "provider_watcher_consent_denied",
    })


@pytest.mark.parametrize("update", [
    {"mode_statuses": None},
    {"modes": ["local", "cloud"]},
    {"modes": ["local", "local"]},
    {"available": False},
    {"private_prompt": "must not enter public capabilities"},
    {"mode_statuses": {
        "local": {"available": True},
        "cloud": {"available": False, "reason_code": "private/path"},
        "hybrid": {"available": False, "reason_code": "hybrid_policy_unavailable"},
    }},
    {"mode_statuses": {
        "local": {"available": True},
        "cloud": {"available": False, "reason_code": "provider.source_unavailable"},
        "hybrid": {"available": False, "reason_code": "hybrid_policy_unavailable"},
    }},
])
def test_capabilities_reject_mismatched_or_private_projection(update):
    payload = {**_CAPABILITIES, **update}
    with pytest.raises(ReportContractError):
        ProviderCapabilities.from_wire(payload)


async def test_unavailable_capabilities_preserve_reason_for_each_mode():
    result = await ReportProviderAdapter.unavailable("provider_missing").capabilities()
    parsed = ProviderCapabilities.from_wire(result)

    assert parsed.available is False
    assert parsed.modes == ()
    assert parsed.reason_code == "provider_missing"
    assert all(
        parsed.mode_statuses[mode]["reason_code"] == "provider_missing"
        for mode in ("local", "cloud", "hybrid")
    )


@pytest.mark.parametrize("subject_refs", [
    [],
    [_SUBJECT_REF, _SUBJECT_REF],
    ["private-person-name"],
    ["sub_" + "a" * 47],
    ["sub_" + format(index, "048x") for index in range(201)],
])
def test_enabled_watcher_requires_bounded_unique_opaque_subject_scope(subject_refs):
    with pytest.raises(ReportContractError):
        WatcherConfig.from_wire(_watcher_wire(subject_refs=subject_refs))


def test_disabled_watcher_can_be_configured_with_empty_subject_scope():
    config = WatcherConfig.from_wire(_watcher_wire(enabled=False, subject_refs=[]))

    assert config.enabled is False
    assert config.subject_refs == ()
    assert config.to_wire()["subject_refs"] == []
    assert config.to_wire()["schema"] == SCHEMA


def test_watcher_rejects_wrong_or_missing_schema():
    for payload in (
        {key: value for key, value in _watcher_wire().items() if key != "schema"},
        {**_watcher_wire(), "schema": "example.report.v1"},
    ):
        with pytest.raises(ReportContractError, match="invalid_watcher_schema"):
            WatcherConfig.from_wire(payload)


def test_prepared_run_source_count_matches_request_bound():
    valid = {
        "schema": SCHEMA,
        "run_id": "run-opaque-200",
        "status": "prepared",
        "preview_ref": "preview-opaque-200",
        "expires_at": "2099-01-01T00:00:00+00:00",
        "request_digest": hashlib.sha256(b"request").hexdigest(),
        "source_revision": hashlib.sha256(b"sources").hexdigest(),
        "template_revision": "template_revision_1",
        "source_count": 200,
        "reason_code": None,
    }
    assert PreparedRun.from_wire(valid).source_count == 200
    with pytest.raises(ReportContractError, match="invalid_source_count"):
        PreparedRun.from_wire({**valid, "source_count": 201})


def test_prepared_run_rejects_non_neutral_reason_code():
    blocked = {
        "schema": SCHEMA,
        "run_id": None,
        "status": "blocked",
        "preview_ref": None,
        "expires_at": None,
        "request_digest": hashlib.sha256(b"request").hexdigest(),
        "source_revision": None,
        "template_revision": None,
        "source_count": 0,
        "reason_code": "provider_source_unavailable",
    }
    assert PreparedRun.from_wire(blocked).reason_code == "provider_source_unavailable"
    with pytest.raises(ReportContractError, match="invalid_reason_code"):
        PreparedRun.from_wire({**blocked, "reason_code": "private_directory_name"})
    with pytest.raises(ReportContractError, match="invalid_reason_code"):
        PreparedRun.from_wire({**blocked, "reason_code": "provider.source_unavailable"})


def test_report_result_rejects_non_neutral_reason_code():
    draft = {
        "schema": SCHEMA,
        "run_id": "run-opaque-1",
        "status": "draft",
        "effect": "completed",
        "reason_code": "draft_created",
        "artifact_refs": ["artifact-opaque-1"],
        "review_required": True,
    }
    assert ReportResult.from_wire(draft).reason_code == "draft_created"
    assert ReportResult.from_wire({
        **draft,
        "reason_code": "provider_source_unavailable",
        "status": "blocked",
        "effect": "none",
        "artifact_refs": [],
    }).reason_code == "provider_source_unavailable"
    with pytest.raises(ReportContractError, match="invalid_reason_code"):
        ReportResult.from_wire({**draft, "reason_code": "private_directory_name"})
    with pytest.raises(ReportContractError, match="invalid_reason_code"):
        ReportResult.from_wire({**draft, "reason_code": "provider.source_unavailable"})


class _SourceProvider:
    def __init__(self, payload):
        self.payload = payload

    async def list_sources(self, subject_ref):
        assert subject_ref == _SUBJECT_REF
        return self.payload


async def test_list_sources_projects_only_complete_opaque_metadata():
    provider = _SourceProvider({
        "schema": SCHEMA,
        "complete": True,
        "sources": [{
            "source_ref": _SOURCE_REF,
            "source_revision": _SOURCE_REVISION,
            "media_type": "text/plain",
        }],
    })

    result = await ReportProviderAdapter(provider).list_sources(_SUBJECT_REF)

    assert result == {
        "schema": SCHEMA,
        "complete": True,
        "sources": [{
            "source_ref": _SOURCE_REF,
            "source_revision": _SOURCE_REVISION,
            "media_type": "text/plain",
        }],
    }


@pytest.mark.parametrize("payload", [
    {"schema": SCHEMA, "complete": False, "sources": []},
    {"schema": SCHEMA, "complete": False, "sources": [{
        "source_ref": _SOURCE_REF,
        "source_revision": _SOURCE_REVISION,
        "media_type": "text/plain",
    }]},
    {"schema": SCHEMA, "complete": True, "sources": [{
        "source_ref": _SOURCE_REF,
        "source_revision": _SOURCE_REVISION,
        "media_type": "text/plain",
    }] * 201},
    {"schema": SCHEMA, "complete": True, "sources": [{
        "source_ref": "private-file-name.docx",
        "source_revision": _SOURCE_REVISION,
        "media_type": _DOCX_MEDIA,
    }]},
    {"schema": SCHEMA, "complete": True, "sources": [{
        "source_ref": _SOURCE_REF,
        "source_revision": _SOURCE_REVISION,
        "media_type": "text/plain",
        "display_name": "private name.docx",
    }]},
    {"schema": SCHEMA, "complete": True, "sources": [{
        "source_ref": _SOURCE_REF,
        "source_revision": _SOURCE_REVISION,
        "media_type": "text/plain",
        "reason_code": "private_directory_name",
    }]},
    {"schema": SCHEMA, "complete": True, "sources": [{
        "source_ref": _SOURCE_REF,
        "source_revision": "A" * 64,
        "media_type": "text/plain",
    }]},
])
async def test_list_sources_fails_closed_on_incomplete_or_unprojectable_data(payload):
    result = await ReportProviderAdapter(_SourceProvider(payload)).list_sources(_SUBJECT_REF)
    assert result == {"schema": SCHEMA, "complete": False, "sources": []}


async def test_missing_source_listing_is_not_reported_as_an_empty_inventory():
    class NoCatalog:
        pass

    result = await ReportProviderAdapter(NoCatalog()).list_sources(_SUBJECT_REF)
    assert result == {"schema": SCHEMA, "complete": False, "sources": []}


def test_request_source_reference_bound_matches_private_catalog_bound():
    with pytest.raises(ReportContractError, match="invalid_source_refs"):
        ReportRequest.from_wire({
            "schema": SCHEMA,
            "request_id": "request-opaque-1",
            "subject_ref": _SUBJECT_REF,
            "source_refs": [_SOURCE_REF] * 201,
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "mode": "local",
            "template_id": "template-opaque-1",
            "mode_consent": {},
        })


class _FileArtifactStore:
    """Small persistent test store; it never reads caller-selected paths."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _directory(self, run_id: str) -> Path:
        digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
        directory = self.root / digest
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return directory

    def put(self, run_id: str, content: bytes, media_type: str):
        artifact_ref = "art_" + secrets.token_hex(24)
        path = self._directory(run_id) / (artifact_ref + ".bin")
        path.write_bytes(content)
        return {"artifact_ref": artifact_ref, "content_sha256": hashlib.sha256(content).hexdigest()}

    def read(self, run_id: str, artifact_ref: str) -> bytes:
        return (self._directory(run_id) / (artifact_ref + ".bin")).read_bytes()

    def delete(self, run_id: str, artifact_ref: str) -> bool:
        path = self._directory(run_id) / (artifact_ref + ".bin")
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False


def _declare_image_size(path, width=None, height=None, extra_names=()):
    """Rewrite the declared /Width x /Height of the page's image XObject (and add more names for the same image)."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, NumberObject

    writer = PdfWriter(clone_from=PdfReader(str(path)))
    xobjects = writer.pages[0]["/Resources"]["/XObject"]
    name, reference = next(iter(xobjects.items()))
    if width:
        reference.get_object()[NameObject("/Width")] = NumberObject(width)
        reference.get_object()[NameObject("/Height")] = NumberObject(height)
    for extra in extra_names:
        xobjects[NameObject(extra)] = reference
    with path.open("wb") as target:
        writer.write(target)
    return path


def _watch_decoding(monkeypatch):
    from pypdf import PageObject

    decoded = []
    monkeypatch.setattr(PageObject, "_get_image", lambda *args, **kwargs: decoded.append(args))
    return decoded


def _real_pdf(path, kind, depth=1):
    """Small real PDFs (no mocks): a text page whose image / inline image sits in a Form XObject, or a Link with /AP."""
    pytest.importorskip("PIL")
    from io import BytesIO

    from PIL import Image
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject,
                               NumberObject)

    Image.init()
    buffer = BytesIO()
    Image.new("RGB", (40, 40), "white").save(buffer, "PDF")
    image_object = next(iter(PdfReader(BytesIO(buffer.getvalue())).pages[0]["/Resources"]["/XObject"].values()))
    writer = PdfWriter()
    name_of = NameObject

    def form(resources, operations):
        stream = DecodedStreamObject()
        stream.update({
            name_of("/Type"): name_of("/XObject"), name_of("/Subtype"): name_of("/Form"),
            name_of("/BBox"): ArrayObject([FloatObject(0), FloatObject(0), FloatObject(200), FloatObject(100)]),
            name_of("/Resources"): resources,
        })
        stream.set_data(operations)
        return writer._add_object(stream)

    def xobjects(**entries):
        return DictionaryObject({name_of("/XObject"): DictionaryObject({name_of("/" + k): v for k, v in entries.items()})})

    def text_page(resources_extra, operations):
        page = writer.add_blank_page(200, 100)
        font = DictionaryObject({name_of("/Type"): name_of("/Font"), name_of("/Subtype"): name_of("/Type1"),
                                 name_of("/BaseFont"): name_of("/Helvetica")})
        resources = DictionaryObject({name_of("/Font"): DictionaryObject({name_of("/F1"): writer._add_object(font)})})
        resources.update(resources_extra)
        page[name_of("/Resources")] = resources
        content = DecodedStreamObject()
        content.set_data(b"BT /F1 12 Tf 10 50 Td (Probe Text) Tj ET " + operations)
        page[name_of("/Contents")] = writer._add_object(content)
        return page

    image = writer._add_object(image_object.get_object())
    draw = b"q 40 0 0 40 0 0 cm /Im0 Do Q"
    if kind == "form_image":
        inner = form(xobjects(Im0=image), draw)
        for level in range(depth - 1):  # forms nested `depth` levels deep
            inner = form(xobjects(Fm0=inner), b"/Fm0 Do")
        text_page(xobjects(Fm0=inner), b"/Fm0 Do")
    elif kind == "form_inline":
        inner = form(DictionaryObject(), b"q 40 0 0 40 0 0 cm BI /W 2 /H 2 /CS /G /BPC 8 ID " + bytes([0, 255, 255, 0])
                     + b" EI Q")
        text_page(xobjects(Fm0=inner), b"/Fm0 Do")
    elif kind == "link_ap":
        page = text_page(DictionaryObject(), b"")
        appearance = form(xobjects(Im0=image), draw)
        link = DictionaryObject({
            name_of("/Type"): name_of("/Annot"), name_of("/Subtype"): name_of("/Link"),
            name_of("/Rect"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(200), NumberObject(100)]),
            name_of("/AP"): DictionaryObject({name_of("/N"): appearance}),
        })
        page[name_of("/Annots")] = ArrayObject([writer._add_object(link)])
    with path.open("wb") as target:
        writer.write(target)
    return path


async def test_word_template_port_uses_real_service_and_bound_resolver(tmp_path):
    from docx import Document

    template_path = tmp_path / "template.docx"
    document = Document()
    document.add_paragraph("{{REPORT_TITLE}}")
    document.save(template_path)
    template_bytes = template_path.read_bytes()
    store = _FileArtifactStore(tmp_path / "artifacts")

    class Resolver:
        def resolve(self, template_id, *, expected_revision):
            assert template_id == "template-public"
            assert expected_revision == _TEMPLATE_REVISION
            return {
                "available": True,
                "revision": _TEMPLATE_REVISION,
                "media_type": _DOCX_MEDIA,
                "content": template_bytes,
            }

    port = WordTemplatePort(store, service=WordTemplateService())
    port.bind_resolver(Resolver())
    rendered = await port.render_draft(
        "example.report.v1",
        {"REPORT_TITLE": "Synthetic report"},
        "template-public",
        _TEMPLATE_REVISION,
        run_id="run-test",
    )
    content = store.read("run-test", rendered["artifact_ref"])
    output_path = tmp_path / "rendered.docx"
    output_path.write_bytes(content)
    result_doc = Document(output_path)

    assert rendered["template_revision"] == _TEMPLATE_REVISION
    assert "Synthetic report" in "\n".join(paragraph.text for paragraph in result_doc.paragraphs)


async def test_word_template_port_fills_nested_report_fields_by_dotted_path(tmp_path):
    """Fields of a nested report are addressable by their dotted path."""
    from docx import Document

    template_path = tmp_path / "template.docx"
    document = Document()
    document.add_heading("Header", 1)
    document.add_paragraph("Name: {{header.name}}")
    document.add_paragraph("Period: {{header.period}}")
    document.add_paragraph("Note: {{note}}")
    document.add_paragraph("Entries: {{entries}}")
    document.save(template_path)
    template_bytes = template_path.read_bytes()
    store = _FileArtifactStore(tmp_path / "artifacts")

    class Resolver:
        def resolve(self, template_id, *, expected_revision):
            return {
                "available": True,
                "revision": _TEMPLATE_REVISION,
                "media_type": _DOCX_MEDIA,
                "content": template_bytes,
            }

    port = WordTemplatePort(store, service=WordTemplateService())
    port.bind_resolver(Resolver())
    rendered = await port.render_draft(
        "example.report.v1",
        {
            "header": {"name": "Synthetic Entry", "period": "2026-01-01 to 2026-06-30"},
            "note": "Water on Fridays",
            "entries": [{"code": "x1", "text": "Planting", "done": False}],
        },
        "template-public",
        _TEMPLATE_REVISION,
        run_id="run-test",
    )
    output_path = tmp_path / "rendered.docx"
    output_path.write_bytes(store.read("run-test", rendered["artifact_ref"]))
    body = "\n".join(p.text for p in Document(output_path).paragraphs)

    assert "Name: Synthetic Entry" in body
    assert "Period: 2026-01-01 to 2026-06-30" in body
    assert "Note: Water on Fridays" in body
    assert "text: Planting" in body and "done: Nein" in body  # lists as text, not as JSON
    assert "{{" not in body and "{" not in body


async def test_capabilities_invalid_projection_fails_closed_without_private_details():
    class Provider:
        async def capabilities(self):
            return {
                **_CAPABILITIES,
                "mode_statuses": {
                    "local": {"available": True},
                    "cloud": {"available": False, "reason_code": "private_directory_name"},
                    "hybrid": {"available": False, "reason_code": "hybrid_policy_unavailable"},
                },
            }

    result = await ReportProviderAdapter(Provider()).capabilities()

    assert result["available"] is False
    assert result["modes"] == []
    assert result["reason_code"] == "provider_unavailable"
    assert all(not status["available"] for status in result["mode_statuses"].values())
    assert "private_directory_name" not in json.dumps(result)


async def test_non_neutral_reason_codes_are_redacted_for_finish_status_cleanup_and_watcher():
    class Provider:
        async def finish(self, run_id, approval):
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "blocked",
                "effect": "none",
                "reason_code": "private_directory_name",
                "artifact_refs": [],
                "review_required": True,
            }

        async def status(self, run_id):
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "prepared",
                "review_required": True,
                "reason_code": "private_directory_name",
            }

        async def cleanup(self, run_id, approval):
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "cleaned",
                "sources_retained": True,
                "reason_code": "private_directory_name",
            }

        async def watcher_status(self):
            return {
                "schema": SCHEMA,
                "status": "disabled",
                "enabled": False,
                "reason_code": "private_directory_name",
            }

    adapter = ReportProviderAdapter(Provider())
    run_id = "run-opaque-1"
    with pytest.raises(ReportContractError, match="invalid_reason_code"):
        await adapter.finish(run_id, {
            "approved": True,
            "preview_ref": "preview-opaque-1",
            "consent_ref": "consent-opaque-1",
        })
    status = await adapter.status(run_id)
    cleanup = await adapter.cleanup(run_id, {
        "run_id": run_id,
        "consent_ref": "consent-opaque-1",
        "approved": True,
        "delete_sources": False,
    })
    watcher = await adapter.watcher_status()

    assert status["reason_code"] == "provider_unavailable"
    assert cleanup["reason_code"] == "cleanup_failed"
    assert cleanup["sources_retained"] is True
    assert watcher["reason_code"] == "watcher_unavailable"
    assert "private_directory_name" not in json.dumps({"status": status, "cleanup": cleanup, "watcher": watcher})


async def test_exact_private_facade_reason_codes_survive_each_response_projection():
    class Provider:
        async def capabilities(self):
            return {
                **_CAPABILITIES,
                "mode_statuses": {
                    "local": {"available": False, "reason_code": "provider_route_unverified"},
                    "cloud": {"available": False, "reason_code": "provider_consent_denied"},
                    "hybrid": {"available": False, "reason_code": "provider_hybrid_schema_invalid"},
                },
                "modes": [],
                "available": False,
                "reason_code": "provider_not_configured",
            }

        async def prepare(self, request):
            return {
                "schema": SCHEMA,
                "run_id": None,
                "status": "blocked",
                "preview_ref": None,
                "expires_at": None,
                "request_digest": request["mode_consent"]["request_digest"],
                "source_revision": None,
                "template_revision": None,
                "source_count": 0,
                "reason_code": "provider_source_unavailable",
            }

        async def finish(self, run_id, approval):
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "blocked",
                "effect": "none",
                "reason_code": "provider_finish_denied",
                "artifact_refs": [],
                "review_required": True,
            }

        async def status(self, run_id):
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "blocked",
                "review_required": True,
                "reason_code": "provider_run_not_found",
            }

        async def cleanup(self, run_id, approval):
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "cleanup_failed",
                "sources_retained": True,
                "reason_code": "provider_cleanup_partial",
            }

        async def watcher_status(self):
            return {
                "schema": SCHEMA,
                "status": "disabled",
                "enabled": False,
                "reason_code": "provider_watcher_disabled",
            }

    adapter = ReportProviderAdapter(Provider())
    capabilities = await adapter.capabilities()
    assert capabilities["reason_code"] == "provider_not_configured"
    assert capabilities["mode_statuses"]["local"]["reason_code"] == "provider_route_unverified"

    prepared = await adapter.prepare(_request_wire())
    assert prepared["reason_code"] == "provider_source_unavailable"
    finished = await adapter.finish("run-opaque-1", {
        "approved": True,
        "preview_ref": "preview-opaque-1",
        "consent_ref": "consent-opaque-1",
    })
    assert finished["reason_code"] == "provider_finish_denied"
    assert (await adapter.status("run-opaque-1"))["reason_code"] == "provider_run_not_found"
    assert (await adapter.cleanup("run-opaque-1", {
        "run_id": "run-opaque-1", "consent_ref": "consent-opaque-1", "approved": True,
    }))["reason_code"] == "provider_cleanup_partial"
    assert (await adapter.watcher_status())["reason_code"] == "provider_watcher_disabled"


async def test_watcher_config_projects_explicit_subject_scope_only():
    class Provider:
        def __init__(self):
            self.config = None

        async def watcher_configure(self, config):
            self.config = config
            return {"schema": SCHEMA, "status": "disabled", "enabled": False}

    provider = Provider()
    adapter = ReportProviderAdapter(provider)
    config = _watcher_wire(subject_refs=[_SUBJECT_REF])

    response = await adapter.watcher_configure(config)

    assert provider.config["subject_refs"] == [_SUBJECT_REF]
    assert provider.config == WatcherConfig.from_wire(config).to_wire()
    assert provider.config["schema"] == SCHEMA
    assert response == {"schema": SCHEMA, "status": "disabled", "enabled": False}


async def test_watcher_rejects_empty_enabled_scope_before_private_call():
    class Provider:
        def __init__(self):
            self.called = False

        async def watcher_configure(self, config):
            self.called = True
            return {"schema": SCHEMA, "status": "enabled", "enabled": True}

    provider = Provider()
    with pytest.raises(ReportContractError, match="invalid_watcher_subject_refs"):
        await ReportProviderAdapter(provider).watcher_configure(
            _watcher_wire(enabled=True, subject_refs=[])
        )
    assert provider.called is False


async def test_cleanup_source_deletion_is_blocked_before_private_effects():
    class Provider:
        def __init__(self):
            self.called = False

        async def cleanup(self, run_id, approval):
            self.called = True
            raise AssertionError("source deletion must be blocked at the public boundary")

    provider = Provider()
    result = await ReportProviderAdapter(provider).cleanup(
        "run-opaque-1",
        {
            "run_id": "run-opaque-1",
            "consent_ref": "consent-opaque-1",
            "approved": True,
            "delete_sources": True,
        },
    )

    assert result == {
        "schema": SCHEMA,
        "run_id": "run-opaque-1",
        "status": "blocked",
        "reason_code": "source_deletion_unsupported",
        "sources_retained": True,
    }
    assert provider.called is False


async def test_cleanup_preserves_partial_failure_and_retention_status():
    class Provider:
        async def cleanup(self, run_id, approval):
            assert approval["delete_sources"] is False
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "cleanup_failed",
                "reason_code": "artifact_cleanup_partial",
                "sources_retained": False,
            }

    result = await ReportProviderAdapter(Provider()).cleanup(
        "run-opaque-2",
        {
            "run_id": "run-opaque-2",
            "consent_ref": "consent-opaque-2",
            "approved": True,
            "delete_sources": False,
        },
    )

    assert result["status"] == "cleanup_failed"
    assert result["sources_retained"] is False
    assert result["reason_code"] == "artifact_cleanup_partial"


async def test_status_cleanup_and_watcher_reject_extra_private_fields():
    class Provider:
        async def status(self, run_id):
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "prepared",
                "review_required": True,
                "private_path": "not-for-wire",
            }

        async def cleanup(self, run_id, approval):
            return {
                "schema": SCHEMA,
                "run_id": run_id,
                "status": "cleaned",
                "sources_retained": True,
                "private_template": "not-for-wire",
            }

        async def watcher_status(self):
            return {
                "schema": SCHEMA,
                "status": "disabled",
                "enabled": False,
                "private_root": "not-for-wire",
            }

    adapter = ReportProviderAdapter(Provider())
    run_id = "run-opaque-3"
    status = await adapter.status(run_id)
    cleanup = await adapter.cleanup(run_id, {
        "run_id": run_id,
        "consent_ref": "consent-opaque-3",
        "approved": True,
    })
    watcher = await adapter.watcher_status()

    assert status["status"] == "unknown"
    assert cleanup["status"] == "unknown"
    assert watcher["status"] == "unknown"
    assert "not-for-wire" not in json.dumps({"status": status, "cleanup": cleanup, "watcher": watcher})


async def test_operator_confirmation_is_verification_only_and_binding_exact():
    import hashlib
    from datetime import datetime, timedelta, timezone

    request_expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    proof_expiry = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
    binding = {
        "action": "report.mode_consent",
        "request_id": "request-opaque-1",
        "request_digest": hashlib.sha256(b"stable request").hexdigest(),
        "subject_ref": _SUBJECT_REF,
        "mode": "local",
        "template_id": "template-opaque-1",
        "expires_at": request_expiry,
    }

    class Verifier:
        def __init__(self):
            self.calls = []

        async def verify_confirmation(self, confirmation_ref, expected_binding):
            self.calls.append((confirmation_ref, expected_binding))
            return {
                "verified": True,
                "operator_confirmed": True,
                "binding": expected_binding,
                "proof_ref": "proof-opaque-1",
                "expires_at": proof_expiry,
            }

    verifier = Verifier()
    port = OperatorConfirmationPort(verifier)
    proof = await port.verify_confirmation("confirmation-opaque-1", binding)

    assert proof["verified"] is True
    assert proof["operator_confirmed"] is True
    assert proof["binding"]["expires_at"].endswith("Z")
    assert proof["expires_at"].endswith("Z")
    assert verifier.calls[0][0] == "confirmation-opaque-1"
    assert not hasattr(port, "issue_consent")


@pytest.mark.parametrize("proof_update", [
    {"operator_confirmed": False},
    {"binding": {"action": "report.finish"}},
    {"expires_at": "2099-01-01T00:00:00"},
])
async def test_operator_confirmation_rejects_untrusted_or_malformed_proofs(proof_update):
    from datetime import datetime, timedelta, timezone

    expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    binding = {
        "action": "report.watcher.configure",
        "config_digest": "a" * 64,
        "expires_at": expiry,
    }

    class Verifier:
        async def verify_confirmation(self, confirmation_ref, expected_binding):
            return {
                "verified": True,
                "operator_confirmed": True,
                "binding": expected_binding,
                "proof_ref": "proof-opaque-2",
                "expires_at": expiry,
                **proof_update,
            }

    with pytest.raises(ReportHostPortError):
        await OperatorConfirmationPort(Verifier()).verify_confirmation("confirmation-opaque-2", binding)
