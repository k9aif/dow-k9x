# SPDX-License-Identifier: Apache-2.0
# K9-AIF Framework
"""DAS_MAINTENANCE_MODE=on: nothing that calls a model runs. The model check reports "maintenance", so every gate
on it refuses (demo, upload before Docling, Advance), grading and model warm-up are refused, the dispatcher takes
nothing from the queues (queued jobs and HIL-approved stages wait there), and the UI greys out its start buttons.
No Kafka, queue or model: the app is called without its startup tasks."""
import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from k9_dow.api import app as app_mod
from k9_dow.api.auth import require_admin, require_user

STATIC = Path(app_mod.__file__).resolve().parent / "static"
DEMO = "F22_Maintenance_Readiness_Assessment_Request.md"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DAS_MAINTENANCE_MODE", "on")
    app_mod._llm_cache.update(at=0, value=None)
    called = []
    monkeypatch.setattr(app_mod, "_get_sqs_client", lambda: called.append("queue"))   # the real submit path runs
    monkeypatch.setattr(app_mod, "_load_generator", lambda *a, **k: called.append("load model"))
    monkeypatch.setattr(app_mod, "_grade_job", lambda *a, **k: called.append("grade"))
    monkeypatch.setattr(app_mod, "_get_job", lambda job_id: {"job_id": job_id})
    import k9_dow.retrieval.normalize as norm
    monkeypatch.setattr(norm, "normalize_upload", lambda *a, **k: called.append("docling"))
    app_mod.app.dependency_overrides[require_user] = lambda: {"u": "demo", "r": "user"}
    app_mod.app.dependency_overrides[require_admin] = lambda: {"u": "admin", "r": "admin"}
    c = TestClient(app_mod.app)          # not as a context manager: no startup tasks (Kafka, queue)
    c.called = called
    yield c
    app_mod.app.dependency_overrides.clear()
    app_mod._llm_cache.update(at=0, value=None)


def test_the_model_check_reports_maintenance(client):
    chk = client.get("/llm").json()["check"]
    assert chk["state"] == "maintenance" and "under maintenance" in chk["message"]
    assert client.get("/health").json()["llm"]["state"] == "maintenance"


def test_no_model_work_starts(client):
    for r in (client.post(f"/jobs/demo/{DEMO}"),
              client.post("/jobs/upload", files={"file": ("x.md", b"# a document")}),
              client.post("/jobs/job-1/advance", json={}),
              client.post("/jobs/job-1/grade")):
        assert r.status_code == 503 and "under maintenance" in r.json()["detail"]
    w = client.post("/llm/warm").json()
    assert w["maintenance"] is True and w["loaded"] is None
    assert client.called == []          # no job, no Docling conversion, no model load, no grading


def test_off_means_unchanged(client, monkeypatch):
    monkeypatch.setenv("DAS_MAINTENANCE_MODE", "off")
    import k9_dow.utils.health_check as hc
    monkeypatch.setattr(hc, "check_llm", lambda base, model, configured: {
        "state": "ok", "host": "h", "model": model, "error": None, "message": "ok"})
    monkeypatch.setenv("OLLAMA_HOST", "http://h:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "m")
    assert client.get("/llm").json()["check"]["state"] == "ok"


class _Queue:
    def __init__(self):
        self.received = 0

    def receive_message(self, **kw):
        self.received += 1
        return {}


def test_dispatcher_takes_nothing_while_in_maintenance(monkeypatch):
    q = _Queue()
    monkeypatch.setattr(app_mod, "_get_sqs_client", lambda: q)
    monkeypatch.setattr(app_mod, "_get_or_create_queue_url", lambda sqs, name=None: f"q/{name}")
    app_mod._dispatch_state.update(running_job_id=None)

    async def run(seconds):
        task = asyncio.create_task(app_mod._dispatch_queue())
        await asyncio.sleep(seconds)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setenv("DAS_MAINTENANCE_MODE", "on")
    asyncio.run(run(0.3))
    assert q.received == 0              # queued jobs and approved stages stay in the queue
    monkeypatch.setenv("DAS_MAINTENANCE_MODE", "off")
    asyncio.run(run(0.3))
    assert q.received > 0


def test_ui_greys_out_its_start_buttons():
    landing = (STATIC / "landing.html").read_text()
    assert "check.state === 'maintenance'" in landing and "'startDemo', 'startAdmin'" in landing
    assert "Under maintenance mode." in landing
    app = (STATIC / "index.html").read_text()
    assert "llm.state === 'maintenance'" in app and "btn.dataset.llmGated" in app
