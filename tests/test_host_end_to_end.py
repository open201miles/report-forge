"""The whole path without a model and without a network: invented data in, a Word file out."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from docx import Document

from examples import example_report_provider as example
from report_forge.host import (
    SCHEMA,
    ReportProviderRpcError,
    ReportRequest,
    create_report_provider_host,
    load_report_host_dependencies,
)
from report_forge.host import provider as provider_module


class _Entry:
    def __init__(self, name, target):
        self.name = name
        self._target = target

    def load(self):
        return self._target


@pytest.fixture
def installed(monkeypatch, tmp_path):
    """Make the example look like an installed package."""
    dependencies = example.create_host_dependencies(tmp_path)
    groups = {
        "ellmos.report_providers": [_Entry("example", example.create_provider)],
        "ellmos.report_host_dependencies": [_Entry("example", lambda: dependencies)],
    }
    monkeypatch.setattr(provider_module, "_entry_points", lambda group: groups[group])
    return dependencies


def _request(confirmations):
    request = {
        "schema": SCHEMA, "request_id": "request-1", "subject_ref": "sub_" + "b" * 48,
        "source_refs": [example.SOURCE_REF], "period_start": "2026-01-01", "period_end": "2026-06-30",
        "mode": "local", "template_id": example.TEMPLATE_ID,
    }
    probe = ReportRequest(
        "request-1", request["subject_ref"], (example.SOURCE_REF,), "2026-01-01", "2026-06-30",
        "local", example.TEMPLATE_ID, {},
    )
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    consent_ref = confirmations.confirm({"action": "report.mode_consent", "request_digest": probe.digest})
    request["mode_consent"] = {
        "mode": "local", "consent_ref": consent_ref, "request_id": "request-1",
        "request_digest": probe.digest, "approved": True, "expires_at": expires_at,
    }
    return request


async def test_prepare_status_finish_cleanup_write_and_remove_a_word_file(installed, tmp_path):
    host = create_report_provider_host(
        host_dependencies=load_report_host_dependencies("example"), provider_name="example"
    )
    confirmations = installed["operator_confirmation"]
    assert set(host.missing_ports) == {"document_reader", "anonymizer", "local_model", "cloud_model"}
    assert (await host.dispatch("capabilities"))["modes"] == ["local"]

    prepared = await host.dispatch("prepare", _request(confirmations))
    assert prepared["status"] == "prepared"
    run_id = prepared["run_id"]
    assert (await host.dispatch("status", {"run_id": run_id}))["status"] == "prepared"

    approval = {
        "approved": True, "preview_ref": prepared["preview_ref"],
        "consent_ref": confirmations.confirm({"action": "report.finish", "run_id": run_id}),
    }
    finished = await host.dispatch("finish", {"run_id": run_id, "approval": approval})
    assert finished["status"] == "draft", finished
    path = installed["word_template"]["artifact_store"].path(finished["artifact_refs"][0])
    text = "\n".join(paragraph.text for paragraph in Document(path).paragraphs)
    assert "Period: 2026-01-01 to 2026-06-30" in text
    assert example.SOURCE_TEXT in text
    assert "{{" not in text

    status = await host.dispatch("status", {"run_id": run_id})
    assert status["status"] == "draft" and status["artifact_refs"] == finished["artifact_refs"]

    cleaned = await host.dispatch("cleanup", {"run_id": run_id, "approval": {
        "run_id": run_id, "approved": True,
        "consent_ref": confirmations.confirm({"action": "report.cleanup", "run_id": run_id}),
    }})
    assert cleaned["status"] == "cleaned", cleaned
    assert not path.exists() and not list(tmp_path.iterdir())


async def test_finish_without_the_operator_confirmation_writes_nothing(installed, tmp_path):
    host = create_report_provider_host(host_dependencies=installed, provider_name="example")
    prepared = await host.dispatch("prepare", _request(installed["operator_confirmation"]))

    result = await host.dispatch("finish", {"run_id": prepared["run_id"], "approval": {
        "approved": True, "preview_ref": prepared["preview_ref"], "consent_ref": "made-up",
    }})

    assert result["status"] == "blocked" and result["artifact_refs"] == []
    assert not list(tmp_path.iterdir())


async def test_missing_ports_are_named_and_the_provider_says_it_is_not_set_up(installed):
    host = create_report_provider_host(host_dependencies={}, provider_name="example")

    capabilities = await host.dispatch("capabilities")

    assert {"word_template", "operator_confirmation"} <= set(host.missing_ports)
    assert capabilities["available"] is False
    assert capabilities["mode_statuses"]["local"]["reason_code"] == "provider_not_configured"


async def test_a_dependency_the_host_cannot_build_is_reported_not_faked(installed, caplog):
    host = create_report_provider_host(
        host_dependencies={**installed, "anonymizer": {"service": object()}}, provider_name="example"
    )

    assert "anonymizer" in host.missing_ports
    assert "anonymizer" in caplog.text


@pytest.mark.parametrize("dependencies", [{"surprise": 1}, {"word_template": {"path": "x"}}])
async def test_a_broken_configuration_makes_the_host_unavailable(installed, dependencies):
    host = create_report_provider_host(host_dependencies=dependencies, provider_name="example")

    assert (await host.dispatch("capabilities"))["reason_code"] == "host_port_unavailable"


async def test_no_installed_provider_is_an_answer_not_an_error(monkeypatch):
    monkeypatch.setattr(provider_module, "_entry_points", lambda group: [])

    host = create_report_provider_host(host_dependencies=None, provider_name="example")

    assert load_report_host_dependencies("example") is None
    assert (await host.dispatch("capabilities"))["reason_code"] == "provider_missing"


@pytest.mark.parametrize(("operation", "payload", "status"), [
    ("start_worker", {}, 404),
    ("watcher_tick", {"now": "client-controlled"}, 422),
    ("status", {"run_id": "../x"}, 422),
    ("finish", {"run_id": "run-1", "approval": {"approved": False}}, 422),
    ("prepare", {"mode": "local"}, 422),
])
async def test_dispatch_rejects_what_is_not_a_report_operation(installed, operation, payload, status):
    host = create_report_provider_host(host_dependencies=installed, provider_name="example")

    with pytest.raises(ReportProviderRpcError) as error:
        await host.dispatch(operation, payload)

    assert error.value.status_code == status
