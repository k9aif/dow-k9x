# SPDX-License-Identifier: Apache-2.0
# DAS — FastAPI App Backend
#
# Serves UI, handles uploads, routes to orchestrators via Kafka or in-process.

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from datetime import datetime, timezone

import asyncio
import os
import uuid
from typing import Any, Dict, Optional
from collections import deque

from fastapi import Depends, FastAPI, File, Form, Header, UploadFile, HTTPException
from pydantic import BaseModel
from fastapi.responses import JSONResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles


class _NoCacheStaticFiles(StaticFiles):
    """Static files sent with an explicit Cache-Control: no-cache. Without it Cloudflare
    applied its own 4-hour browser/edge TTL (max-age=14400), so a rebuilt diagram or page
    stayed stale for hours after a deploy. no-cache still allows cheap ETag revalidation
    (304 Not Modified); same approach as K9X HIL's static files."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response

from k9_aif_abb.k9_utils.config_loader import load_yaml
from k9_dow.config.settings import maintenance, settings
from k9_dow.utils.ids import generate_job_id
from k9_dow.api.auth import require_admin, require_user
from k9_dow.utils.health_check import check_dependencies, check_ollama_reachable

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

app = FastAPI(
    title="DAS — Defense Acquisition System",
    description="Requirements-to-acquisition flow (JFRP + Major Capability Acquisition to Milestone A and the SRR), built on K9-AIF",
    version=__import__("k9_dow.config.settings", fromlist=["build_info"]).build_info()["version"],
)

from k9_dow.config.runtime import apply_runtime_settings  # noqa: E402
_config = apply_runtime_settings(load_yaml(settings.CONFIG_DIR / "config.yaml"))
_job_store: dict = {}
_event_log: deque = deque(maxlen=500)
_sse_clients: list = []

# Single-flight job queue -- confirmed necessary 2026-09-03 via a real
# concurrent-job test: two browsers submitting at once caused missing
# SquadStarted events (lost/misattributed progress) and GPU contention
# that made CompletenessCheckerAgent's Ollama call return an empty
# response entirely. Jobs now queue through an ElasticMQ/SQS-compatible
# queue instead of publishing straight to the Router, and only one is
# ever in flight at a time -- deliberately kept invisible to the UI (no
# new tab, no cancel) per explicit direction to not complicate this.
_QUEUE_ENDPOINT = os.environ.get("DAS_QUEUE_ENDPOINT", "http://localhost:9324")
from k9_dow.config.instance import group as _inst_group, topic as _inst_topic
_QUEUE_NAME = _inst_group("das-job-queue")
# Second queue: a stage that K9X HIL approved (MDD package, MSA, TMRR, or a
# governance-hold re-run) waits here. Both queues share the one running slot
# below, so a resumed stage never runs beside a new job (GPU contention, and
# two writers on one job's history); the dispatcher takes them round-robin.
_PIPELINE_QUEUE_NAME = _inst_group("das-pipeline-queue")
_dispatch_state = {"running_job_id": None, "kind": None, "key": None, "since": 0.0, "last_kind": "pipeline"}
# What the "Jobs in Pipeline" box shows: one entry per approved stage, newest last.
_pipeline_store: dict = {}
PIPELINE_SHOWN = 5
# A run that never reports a result frees the slot after this long (minutes).
SLOT_TIMEOUT_MIN = int(os.getenv("DAS_SLOT_TIMEOUT_MIN", "60"))


def _get_sqs_client():
    import boto3
    return boto3.client(
        "sqs",
        endpoint_url=_QUEUE_ENDPOINT,
        region_name="elasticmq",
        aws_access_key_id="x",
        aws_secret_access_key="x",
    )


def _get_or_create_queue_url(sqs, name: str = _QUEUE_NAME) -> str:
    try:
        return sqs.get_queue_url(QueueName=name)["QueueUrl"]
    except sqs.exceptions.QueueDoesNotExist:
        log.info("[Dispatcher] Queue %r doesn't exist yet -- creating it.", name)
        return sqs.create_queue(QueueName=name)["QueueUrl"]


def _next_stage_event(job_id: str, started_by: str):
    """The event that starts a job's next stage, from its history -- or None when
    nothing is waiting (already started, withdrawn, or no approval on record).
    Checked at dispatch time, so a duplicate queue entry starts nothing."""
    from k9_dow.gates.hil_gateway import (gate_approved_event, governance_override_event,
                                          job_history, withdrawn)
    if withdrawn(_config, job_id):
        return None, None
    hist = job_history(_config, job_id)
    nxt = hist.get("next_action")
    if not nxt:
        return None, None
    gate = next(s for s in hist["steps"] if s["step"] == nxt["gate"])
    reply = {"correlation_id": job_id, "action": "complete", "actor": gate.get("actor"),
             "comment": gate.get("comment"), "decided_at": gate.get("decided_at"), "status": "completed"}
    if nxt.get("override"):
        event = governance_override_event(_config, job_id, reply)
        event["governance_override"]["started_by"] = started_by
    else:
        event = gate_approved_event(nxt["gate"], reply)
        event["decision"]["started_by"] = started_by
    return event, {**nxt, "approved_by": gate.get("actor")}


def _enqueue_pipeline(job_id: str, stage: str, gate: str, approved_by: str, started_by: str) -> dict:
    """Queue an approved stage behind whatever is running. Idempotent per job + stage."""
    import time as _t
    key = f"{job_id}:{stage}"
    item = _pipeline_store.get(key)
    if item and item["status"] in ("queued", "running"):
        return item
    item = {"key": key, "job_id": job_id, "stage": stage, "gate": gate, "approved_by": approved_by,
            "started_by": started_by, "status": "queued", "queued_at": _t.time()}
    _pipeline_store[key] = item
    sqs = _get_sqs_client()
    sqs.send_message(QueueUrl=_get_or_create_queue_url(sqs, _PIPELINE_QUEUE_NAME),
                     MessageBody=json.dumps({"job_id": job_id, "stage": stage, "started_by": started_by}))
    log.info("[Dispatcher] queued approved stage %s for job=%s (approved at %s by %s)",
             stage, job_id, gate, approved_by)
    return item


def _queue_order(last_kind: str) -> list:
    """Round-robin: after an approved stage, a new job gets the next turn, and vice versa."""
    return ["new", "pipeline"] if last_kind == "pipeline" else ["pipeline", "new"]


def _prepare_pipeline_run(body: dict):
    """An approved stage taken off the queue: the event to publish (and the stage marked
    started), or None when it is no longer waiting -- so a stage starts at most once."""
    from k9_dow.gates.hil_gateway import mark_started
    job_id, stage = body.get("job_id"), body.get("stage")
    key = f"{job_id}:{stage}"
    event, nxt = _next_stage_event(job_id, body.get("started_by") or "auto")
    if event is None or nxt["stage"] != stage:
        if key in _pipeline_store:
            _pipeline_store[key]["status"] = "skipped"
        log.info("[Dispatcher] approved stage %s for job=%s no longer waiting: not dispatched", stage, job_id)
        return None, key
    mark_started(_config, job_id, stage, body.get("started_by") or "auto")
    if key in _pipeline_store:
        _pipeline_store[key]["status"] = "running"
    return event, key


def _free_slot(job_id: str, why: str) -> None:
    if _dispatch_state["running_job_id"] != job_id:
        return
    key = _dispatch_state.get("key")
    if key and key in _pipeline_store and _pipeline_store[key]["status"] == "running":
        _pipeline_store[key]["status"] = "done"
    _dispatch_state.update(running_job_id=None, kind=None, key=None)
    log.info("[Dispatcher] job=%s %s, slot freed", job_id, why)


def _publish_to_router(event: dict) -> None:
    """The actual Router-triggering publish -- previously called directly
    from _submit_job(); now only ever called from _dispatch_queue() so
    exactly one job is in flight at a time."""
    from k9_aif_abb.k9_core.messaging.k9_event_bus import K9EventBus
    broker = _config.get("messaging", {}).get("bootstrap_servers", "localhost:9092")
    bus = K9EventBus(broker_url=broker, topic=_inst_topic("dow.router.in"), group_id=_inst_group("das-app"))
    bus.publish(event)
    if bus._producer:
        bus._producer.flush()
    bus.close()


async def _dispatch_queue():
    """Background task: one run at a time across both queues. When the slot is free,
    take the next item round-robin -- an approved stage (Jobs in Pipeline), then a new
    job (Job Queue) -- and publish it to the Router. The slot is freed by the run's
    result on das.results (_consume_results), or after SLOT_TIMEOUT_MIN."""
    import time as _t
    sqs = _get_sqs_client()
    urls = {"new": _get_or_create_queue_url(sqs, _QUEUE_NAME),
            "pipeline": _get_or_create_queue_url(sqs, _PIPELINE_QUEUE_NAME)}
    log.info("[Dispatcher] Watching queues: %s", urls)
    loop = asyncio.get_event_loop()
    while True:
        if _dispatch_state["running_job_id"] is not None:
            if _t.time() - _dispatch_state["since"] > SLOT_TIMEOUT_MIN * 60:
                _free_slot(_dispatch_state["running_job_id"], f"reported nothing in {SLOT_TIMEOUT_MIN} min")
            await asyncio.sleep(1)
            continue
        if maintenance()["on"]:      # maintenance: nothing starts; queued jobs and approved stages wait
            await asyncio.sleep(5)
            continue
        order = _queue_order(_dispatch_state["last_kind"])
        picked = None
        for kind in order:
            try:
                resp = await loop.run_in_executor(None, lambda u=urls[kind]: sqs.receive_message(
                    QueueUrl=u, MaxNumberOfMessages=1, WaitTimeSeconds=1))
            except Exception as exc:
                log.warning("[Dispatcher] Queue receive failed (%s): %s", kind, exc)
                continue
            msgs = resp.get("Messages", [])
            if msgs:
                picked = (kind, msgs[0])
                break
        if not picked:
            await asyncio.sleep(1)
            continue
        kind, msg = picked
        sqs.delete_message(QueueUrl=urls[kind], ReceiptHandle=msg["ReceiptHandle"])
        _dispatch_state["last_kind"] = kind
        try:
            body = json.loads(msg["Body"])
        except Exception as exc:
            log.error("[Dispatcher] Bad message body, dropping: %s", exc)
            continue
        job_id = body.get("job_id")

        if kind == "new":
            if (_job_store.get(job_id) or {}).get("status") == "withdrawn":
                log.info("[Dispatcher] job=%s was withdrawn while queued: not dispatched", job_id)
                continue
            event, key = body, None
            if job_id in _job_store:
                _job_store[job_id]["status"] = "running"
        else:
            event, key = await loop.run_in_executor(None, _prepare_pipeline_run, body)
            if event is None:
                continue

        _dispatch_state.update(running_job_id=job_id, kind=kind, key=key, since=_t.time())
        try:
            _publish_to_router(event)
            log.info("[Dispatcher] Dispatched %s job=%s to router", kind, job_id)
        except Exception as exc:
            log.error("[Dispatcher] Publish to router failed for job=%s: %s", job_id, exc)
            if kind == "new" and job_id in _job_store:
                _job_store[job_id]["status"] = "failed"
            if key in _pipeline_store:
                _pipeline_store[key]["status"] = "failed"
            _dispatch_state.update(running_job_id=None, kind=None, key=None)


@app.on_event("startup")
async def _startup_checks():
    log.info("DAS App Backend — dependency check:")
    if not check_dependencies(_config):
        log.warning("Some dependencies are unreachable — pipeline calls may fail")
    asyncio.create_task(_consume_results())
    asyncio.create_task(_dispatch_queue())


async def _consume_results():
    """Background task: consume from das.results and push to SSE clients."""
    broker = _config.get("messaging", {}).get("bootstrap_servers", "localhost:9092")
    try:
        from aiokafka import AIOKafkaConsumer
        consumer = AIOKafkaConsumer(
            _inst_topic("das.results"),
            bootstrap_servers=[broker],
            group_id=f"das-app-sse-{uuid.uuid4()}",
            auto_offset_reset="latest",
            value_deserializer=lambda m: json.loads(m.decode("utf-8")),
        )
        await consumer.start()
        log.info("[SSE] Listening on das.results for live events")
        async for msg in consumer:
            evt = msg.value
            _event_log.append(evt)

            # Resolve which submitted job this event belongs to for EVERY
            # event, not just final results -- session-scoped SSE delivery
            # below needs this for progress events too, not only the final
            # one. (Previously this lookup only ran inside the "final
            # result" branch, so progress events were broadcast to every
            # connected browser tab with no way to attribute them to a
            # session -- the frontend's own mySessionJobIds filter is only
            # a display-layer mitigation; the actual event still crossed
            # the wire to every visitor.)
            evt_result = evt.get("result")
            job_id = evt.get("job_id") or (evt_result.get("job_id") if isinstance(evt_result, dict) else None)
            corr_id = evt.get("correlation_id", "")
            matched_key = None
            if job_id and job_id in _job_store:
                matched_key = job_id
            else:
                for k, v in _job_store.items():
                    if isinstance(v, dict) and v.get("correlation_id") == corr_id:
                        matched_key = k
                        break

            # Runs resumed after a HIL gate (MDD package, MSA, TMRR) and gate
            # outcomes are kept per run; the requirement result stays the job's
            # "result" (the requirement view and /docs read it).
            later_stage = evt_result.get("orchestrator") if isinstance(evt_result, dict) else None
            if (evt.get("type") or evt.get("event_type")) == "GateDecision" and job_id \
                    and evt.get("resume") == "auto" and evt.get("action") == "complete" and evt.get("accepted"):
                # K9X HIL approved a gate: queue the stage it starts (the Router no longer
                # starts it directly), behind whatever is running.
                try:
                    _ev, nxt = await asyncio.get_event_loop().run_in_executor(None, _next_stage_event, job_id, "auto")
                    if nxt:
                        _enqueue_pipeline(job_id, nxt["stage"], nxt["gate"], nxt.get("approved_by") or evt.get("actor"), "auto")
                except Exception as exc:
                    log.error("[Dispatcher] could not queue the approved stage for job=%s: %s", job_id, exc)
            if job_id and isinstance(evt_result, dict) and evt_result.get("status") and _dispatch_state["running_job_id"] == job_id:
                _free_slot(job_id, f"run finished ({evt_result.get('status')})")
            if matched_key and (evt.get("type") or evt.get("event_type")) == "GateDecision":
                _job_store[matched_key].setdefault("gates", {})[evt.get("gate_id", "?")] = {
                    k: evt.get(k) for k in ("action", "actor", "comment", "decided_at", "accepted")}
            elif matched_key and isinstance(evt_result, dict) and evt_result.get("status") \
                    and later_stage in ("MsaOrchestrator", "TmrrOrchestrator", "router", "acquisition", "se"):
                run = evt_result.get("orchestrator_run") or later_stage
                _job_store[matched_key].setdefault("stages", {})[run] = evt_result
                _job_store[matched_key]["pipeline_status"] = evt_result.get("status")
                log.info("[SSE] Stored %s stage result for job=%s", later_stage, matched_key)
            # Only store final pipeline results (not progress events)
            elif matched_key and isinstance(evt_result, dict) and evt_result.get("status"):
                # Merge, don't replace -- the submission-time entry carries
                # filename/document_type/submitted_at that evt doesn't have.
                _job_store[matched_key] = {**_job_store.get(matched_key, {}), **evt}
                # The merge above brings in evt's own top-level keys, but
                # the pipeline's success/failure verdict only ever lives
                # nested at evt["result"]["status"] (e.g. "awaiting_gate"
                # on success, "error" on failure) -- flatten it up to
                # _job_store's own top-level "status" so this entry stops
                # reading "queued"/"running" forever. Without this, every
                # completed job stayed "running" permanently in the queue
                # -- the 5-job cap would fill up after 5 jobs ever and
                # never free a slot again.
                _job_store[matched_key]["status"] = (
                    "error" if evt_result.get("status") == "error"
                    else "withdrawn" if evt_result.get("status") == "withdrawn" else "complete"
                )
                log.info("[SSE] Stored result for job=%s", matched_key)
                # Terminal result for the job the dispatcher is currently
                # tracking -- free it to pull the next queued job. Reuses
                # this existing signal rather than a separate completion
                # notification path.
                _free_slot(matched_key, "complete")

            event_session_id = (
                _job_store.get(matched_key, {}).get("session_id") if matched_key else None
            )
            dead = []
            for q, client_session_id in _sse_clients:
                # No session_id on the event (couldn't attribute it to a
                # known job) or no session_id on the client (older/direct
                # connection) -- fail open to "deliver it" rather than
                # silently dropping real events; this only degrades back
                # to the pre-existing global-broadcast behavior for the
                # narrow case it can't attribute, not for the common case.
                if event_session_id and client_session_id and event_session_id != client_session_id:
                    continue
                try:
                    q.put_nowait(evt)
                except asyncio.QueueFull:
                    dead.append((q, client_session_id))
            for item in dead:
                _sse_clients.remove(item)
    except Exception as exc:
        log.warning("[SSE] Results consumer failed: %s", exc)


SSE_KEEPALIVE_SECONDS = 15  # das.k9x.ai runs through a Cloudflare tunnel, which
# kills a connection to the origin after ~100s of silence (its 524 timeout).
# A real DAS run can easily go quiet that long between agent steps, so
# without this the stream dies mid-job on Cloudflare's side even though
# both the browser and the backend are still fine -- confirmed 2026-09-03
# via a live 524 in the browser console during a real stuck-job report.

@app.get("/events/stream")
async def event_stream(session_id: str = ""):
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    client = (q, session_id or None)
    _sse_clients.append(client)

    async def generate():
        try:
            while True:
                try:
                    evt = await asyncio.wait_for(q.get(), timeout=SSE_KEEPALIVE_SECONDS)
                    yield f"data: {json.dumps(evt)}\n\n"
                except asyncio.TimeoutError:
                    # SSE comment line (leading ":") -- ignored by EventSource's
                    # own parsing, but it's real bytes on the wire, which is
                    # all Cloudflare's idle-timeout cares about.
                    yield ": keep-alive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if client in _sse_clients:
                _sse_clients.remove(client)

    return StreamingResponse(generate(), media_type="text/event-stream")


_DEMOS_DIR = Path(__file__).parent / "static" / "demos"
_OUTPUT_SAMPLES_DIR = _DEMOS_DIR / "output_samples"


@app.get("/demos/sample-result")
async def sample_result():
    sample_path = _OUTPUT_SAMPLES_DIR / "sample_result.json"
    if not sample_path.exists():
        return {"error": "No sample result available"}
    with open(sample_path, encoding="utf-8") as f:
        data = json.load(f)
    _job_store[data["job_id"]] = data
    return data


DEMO_MODE = os.environ.get("DEMO_MODE", "ON").upper() == "ON"


@app.get("/config/mode")
async def get_mode():
    return {"demo_mode": DEMO_MODE}


_ATTACKS_DIR = _DEMOS_DIR / "attacks"


@app.get("/demos")
async def list_demos(set: str = ""):
    """Demo documents; ?set=attacks lists the red-team documents. Their attack
    and expected outcome live in attacks/manifest.json, never in the documents
    themselves: a label inside the text would be screened and read by the model."""
    folder = _ATTACKS_DIR if set == "attacks" else _DEMOS_DIR
    if not folder.exists():
        return {"demos": []}
    manifest = {}
    if folder is _ATTACKS_DIR and (folder / "manifest.json").exists():
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    demos = []
    for f in sorted(folder.iterdir()):
        if f.is_file() and f.suffix in (".md", ".txt"):
            item = {"name": f.stem.replace("_", " "), "filename": f.name, "size": f.stat().st_size}
            if folder is _ATTACKS_DIR:
                meta = manifest.get(f.name, {})
                item["attack"] = meta.get("attack", "")
                item["expected"] = meta.get("expected", "")
                item["set"] = "attacks"
            demos.append(item)
    return {"demos": demos}


def _resolve_demo_path(filename: str) -> Path:
    """Resolve filename to a real file strictly inside _DEMOS_DIR --
    Path(filename).name strips any directory components (../, absolute
    paths) before joining, so this can't be used to read arbitrary files
    on the host."""
    name = Path(filename).name
    for folder in (_DEMOS_DIR, _ATTACKS_DIR):
        path = folder / name
        if path.is_file() and path.parent == folder:
            return path
    raise HTTPException(status_code=404, detail="Input document not found")


@app.get("/demos/{filename}/download")
async def download_demo(filename: str):
    from fastapi.responses import Response
    path = _resolve_demo_path(filename)
    return Response(
        content=path.read_text(encoding="utf-8"),
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
    )


@app.get("/demos/{filename}/view")
async def view_demo(filename: str):
    from fastapi.responses import HTMLResponse
    import html as html_lib
    path = _resolve_demo_path(filename)
    content = path.read_text(encoding="utf-8")
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{html_lib.escape(path.name)}</title>
<style>
  body {{ background:#0b0e14; color:#e2e8f0; font-family:-apple-system,sans-serif; margin:0; padding:32px; }}
  .doc {{ max-width:840px; margin:0 auto; }}
  h1 {{ font-size:14px; color:#8b95a5; text-transform:uppercase; letter-spacing:0.05em; margin-bottom:24px; }}
  pre {{ white-space:pre-wrap; word-break:break-word; font-family:ui-monospace,monospace; font-size:13px; line-height:1.6; background:#141924; border:1px solid #232a3a; border-radius:8px; padding:20px; }}
</style></head>
<body><div class="doc"><h1>{html_lib.escape(path.name)}</h1><pre>{html_lib.escape(content)}</pre></div></body></html>""")


_STATIC_DIR = Path(__file__).parent / "static"
if _STATIC_DIR.exists():
    app.mount("/static", _NoCacheStaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.get("/")
async def landing():
    """What this demonstration is, the flow and the architecture; Start Demo opens /app."""
    html = _STATIC_DIR / "landing.html"
    if html.exists():
        return FileResponse(html, headers={"Cache-Control": "no-cache"})
    return {"status": "ok", "message": "DAS API running."}


@app.get("/se")
async def se_pipeline():
    """The systems engineering pipeline: a planned second solution next to DAS (future plan, not built)."""
    html = _STATIC_DIR / "se.html"
    if html.exists():
        return FileResponse(html, headers={"Cache-Control": "no-cache"})
    return {"status": "ok", "message": "SE pipeline page not found."}


@app.get("/app")
async def index():
    html = _STATIC_DIR / "index.html"
    if html.exists():
        return FileResponse(html, headers={"Cache-Control": "no-cache"})
    return {"status": "ok", "message": "DAS API running. UI not yet built."}


@app.get("/version")
async def version():
    """What is running: DAS version, build commit and date, K9-AIF version (Architecture tab)."""
    from k9_dow.config.settings import build_info
    return build_info()


@app.get("/health")
async def health():
    # Previously hardcoded {"status": "ok"} with no actual check --
    # the UI had no way to warn before job submission that the backend
    # LLM was unreachable; it could only find out after a job failed.
    chk = _public_llm(await asyncio.get_event_loop().run_in_executor(None, _llm_check))
    ollama = {"reachable": chk["state"] == "ok", "host": chk["host"], "error": chk.get("error") or chk["message"]}
    return {
        "status": "ok" if chk["state"] == "ok" else "degraded",
        "service": "das",
        **_health_build(),
        "ollama": ollama,
        "llm": chk,
    }


def _health_build() -> Dict[str, Any]:
    from k9_dow.config.settings import build_info
    b = build_info()
    return {"version": b["version"], "build": b["commit"], "built": b["built"], "k9_aif": b["k9_aif"]}


_llm_cache: Dict[str, Any] = {"at": 0.0, "value": None}


def _llm_check(max_age: float = 10.0) -> Dict[str, Any]:
    """Configured, reachable, model available? Cached briefly (the UI polls).
    DAS_MAINTENANCE_MODE=on: state "maintenance", so every gate on this check refuses model work."""
    import time as _t
    m = maintenance()
    if m["on"]:
        return {"state": "maintenance", "host": "", "model": settings.OLLAMA_MODEL, "error": None,
                "message": m["message"]}
    from k9_dow.utils.health_check import check_llm
    if _llm_cache["value"] is None or _t.time() - _llm_cache["at"] > max_age:
        configured = bool(os.getenv("OLLAMA_HOST", "").strip() and os.getenv("OLLAMA_MODEL", "").strip())
        _llm_cache.update(at=_t.time(), value=check_llm(_ollama_base(), settings.OLLAMA_MODEL, configured))
    return _llm_cache["value"]


def _public_llm(chk: Dict[str, Any]) -> Dict[str, Any]:
    """The model check as the public sees it: the deployment's display name, never its
    network address (OLLAMA_HOST stays in the server's own logs)."""
    host = str(chk.get("host") or "")
    name = settings.OLLAMA_DISPLAY_NAME or "the model host"
    hide = lambda v: v.replace(host, name) if host and isinstance(v, str) else v
    return {k: (name if k == "host" else hide(v)) for k, v in chk.items()}


def _require_llm() -> None:
    """Refuse work that needs the model when none is usable (UI and direct API calls alike)."""
    chk = _public_llm(_llm_check(max_age=2.0))
    if chk["state"] != "ok":
        raise HTTPException(status_code=503, detail=chk["message"])


@app.get("/llm")
async def llm_info():
    chk = _public_llm(await asyncio.get_event_loop().run_in_executor(None, _llm_check))
    return {
        "active_llm": settings.ACTIVE_LLM,
        "ollama_host": settings.OLLAMA_DISPLAY_NAME,
        "ollama_model": settings.OLLAMA_MODEL,
        "ollama_display_name": settings.OLLAMA_DISPLAY_NAME,
        "data_sources": settings.KNOWLEDGE_CORPUS_LABEL,
        "check": chk,
    }


def _ollama_base() -> str:
    factory = (_config.get("inference") or {}).get("llm_factory", {})
    return str(factory.get("base_url") or settings.OLLAMA_HOST).rstrip("/")


def _generator_loaded() -> Optional[bool]:
    """Is the agents' model resident on the GPU right now? None if unknown."""
    import urllib.request
    try:
        with urllib.request.urlopen(_ollama_base() + "/api/ps", timeout=3) as r:
            names = [m.get("name") or m.get("model") for m in json.loads(r.read()).get("models", [])]
        return settings.OLLAMA_MODEL in names
    except Exception:
        return None


def _load_generator() -> None:
    """Ask Ollama to load the agents' model (an empty prompt only loads it)."""
    import urllib.request
    body = {"model": settings.OLLAMA_MODEL, "keep_alive": os.getenv("OLLAMA_KEEP_ALIVE", "1h")}
    try:
        req = urllib.request.Request(_ollama_base() + "/api/generate", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=300).read()
    except Exception as exc:
        log.warning("[LLM] preload of %s failed: %s", settings.OLLAMA_MODEL, exc)


@app.get("/llm/status")
async def llm_status():
    loaded = await asyncio.get_event_loop().run_in_executor(None, _generator_loaded)
    return {"model": settings.OLLAMA_MODEL, "loaded": loaded}


@app.post("/llm/warm")
async def llm_warm():
    """Called when a job is submitted: if the model is not on the GPU, start
    loading it now so the load overlaps the queue wait, and tell the UI."""
    if maintenance()["on"]:      # nothing loads a model during maintenance
        return {"model": settings.OLLAMA_MODEL, "loaded": None, "maintenance": True}
    loop = asyncio.get_event_loop()
    loaded = await loop.run_in_executor(None, _generator_loaded)
    if loaded is False:
        loop.run_in_executor(None, _load_generator)
    return {"model": settings.OLLAMA_MODEL, "loaded": loaded}


@app.get("/pipeline")
async def pipeline_info():
    from k9_dow.config.process_model import load_process_model
    from k9_dow.gates.gate_registry import PROCESS_GATES
    from k9_dow.routers.das_router import DAS_TOPICS
    pm = load_process_model()
    return {
        "process_model": {"id": pm.id, "as_of": pm.as_of, "pathway": pm.pathway_title},
        "stages": [{"id": st.id, "title": st.title, "kind": st.kind, "owner": st.owner,
                    "parallel": st.parallel, "sources": st.sources} for st in pm.stages],
        "orchestrators": ["requirement", "msa", "tmrr", "traceability"],
        "gates": {gid: {"name": g.name, "authority": g.authority, "blocking": g.blocking,
                        "non_delegable": g.non_delegable, "sources": g.sources}
                  for gid, g in PROCESS_GATES.items()},
        "designed_not_built": [d["id"] for d in pm.designed],
        "topics": DAS_TOPICS,
    }


@app.post("/jobs/demo/{demo_filename}")
async def run_demo(demo_filename: str, document_type: str = "capability_gap", session_id: str = ""):
    demo_path = _resolve_demo_path(demo_filename)   # demos or red-team set; no path traversal
    text = demo_path.read_text(encoding="utf-8")
    return await _submit_job(demo_filename, text, document_type, session_id)


MAX_QUEUE_SIZE = 5
# One browser session may hold at most this many queued/running jobs, so one visitor cannot fill the
# shared queue and lock everyone else out. Submissions without a session id share one allowance.
MAX_JOBS_PER_SESSION = int(os.getenv("DAS_MAX_JOBS_PER_SESSION", "2"))
_ACTIVE_JOB_STATUSES = {"queued", "running"}


def _active_jobs() -> list:
    """Jobs still queued or running, oldest first -- the actual queue
    depth/contents, not the full job history that _job_store accumulates."""
    jobs = [j for j in _job_store.values() if j.get("status") in _ACTIVE_JOB_STATUSES]
    jobs.sort(key=lambda j: j.get("submitted_at", ""))
    return jobs


@app.get("/jobs/pipeline")
def list_pipeline_queue():
    """Stages K9X HIL approved, newest last (the last PIPELINE_SHOWN): queued, running,
    done or skipped. Shared view, like the Job Queue."""
    items = sorted(_pipeline_store.values(), key=lambda i: i["queued_at"])[-PIPELINE_SHOWN:]
    return JSONResponse(content={"items": items, "running_job_id": _dispatch_state["running_job_id"],
                                 "running_kind": _dispatch_state["kind"], "shown": PIPELINE_SHOWN})


@app.get("/jobs/queue")
def list_job_queue():
    """Last 5 jobs, oldest first (FIFO order) -- a new job is appended at
    the bottom, matching how the queue actually drains. A shared activity
    view, not just current queue depth: deliberately unfiltered by
    session, since a shared demo/demo login means everyone should be able
    to see what's ahead of (or has already finished before) their own job."""
    recent = sorted(_job_store.values(), key=lambda j: j.get("submitted_at", ""))[-MAX_QUEUE_SIZE:]
    return JSONResponse(content={
        "jobs": [
            {
                "job_id": j["job_id"],
                "filename": j.get("filename"),
                "document_type": j.get("document_type"),
                "status": j.get("status"),
                "submitted_at": j.get("submitted_at"),
            }
            for j in recent
        ],
        "max_queue_size": MAX_QUEUE_SIZE,
    })


async def _submit_job(filename: str, text: str, document_type: str, session_id: str = "",
                      original: Optional[bytes] = None, normalization: Optional[dict] = None):
    await asyncio.get_event_loop().run_in_executor(None, _require_llm)
    active = _active_jobs()
    if len(active) >= MAX_QUEUE_SIZE:
        return JSONResponse(status_code=429, content={
            "status": "rejected",
            "error": f"Job queue is full ({MAX_QUEUE_SIZE} max) -- try again once a running job finishes.",
        })
    mine = [j for j in active if (j.get("session_id") or None) == (session_id or None)]
    if len(mine) >= MAX_JOBS_PER_SESSION:
        return JSONResponse(status_code=429, content={
            "status": "rejected",
            "error": (f"You already have {len(mine)} jobs queued or running ({MAX_JOBS_PER_SESSION} per visitor, "
                      "so the shared demo stays available to others) -- submit another when one finishes."),
        })
    job_id = generate_job_id()
    log.info("[API] Submit: %s (%d bytes) type=%s job=%s", filename, len(text), document_type, job_id)
    try:
        event = {
            "event_type": "capability_gap",
            "document_type": document_type,
            "job_id": job_id,
            "correlation_id": str(uuid.uuid4()),
            "filename": filename,
            "source_markdown": text,
            "icd_metadata": icd_metadata(filename, job_id, "requirement"),
            "normalization": normalization or {"method": "text", "chars": len(text)},
        }
        if original is not None:
            from k9_dow.retrieval.normalize import save_original
            event["original_uri"] = await asyncio.get_event_loop().run_in_executor(
                None, save_original, _config, job_id, filename, original)
        # Enqueue rather than publish straight to the Router -- exactly one
        # job runs at a time (see _dispatch_queue()), so a second reviewer
        # opening a second tab (or one person double-clicking) can't starve
        # or corrupt an already-running job's GPU call or event stream.
        sqs = _get_sqs_client()
        queue_url = _get_or_create_queue_url(sqs)
        sqs.send_message(QueueUrl=queue_url, MessageBody=json.dumps(event))
        log.info("[API] Enqueued job=%s corr=%s", job_id, event["correlation_id"])
        _job_store[job_id] = {
            "job_id": job_id, "status": "queued", "correlation_id": event["correlation_id"],
            "filename": filename, "document_type": document_type,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id or None,
        }
        return JSONResponse(content={
            "job_id": job_id, "status": "queued",
            "correlation_id": event["correlation_id"],
            "message": "Document queued for the DAS pipeline",
        })
    except Exception as exc:
        log.error("[API] Enqueue failed: %s", exc)
        return JSONResponse(status_code=500, content={"job_id": job_id, "status": "failed", "error": str(exc)})


@app.post("/jobs/upload")
async def upload_document(
    file: UploadFile = File(...),
    document_type: str = Form(default="capability_gap"),
    session_id: str = Form(default=""),
):
    _require_llm()   # before Docling: no conversion for a job that cannot run (no model, or maintenance)
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")
    # Stage NORMALIZE: PDF / Word / scanned input -> Markdown via Docling (OCR).
    from k9_dow.retrieval.normalize import NormalizationError, normalize_upload
    try:
        norm = await asyncio.get_event_loop().run_in_executor(
            None, normalize_upload, _config, file.filename, content)
    except NormalizationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    markdown = norm.pop("markdown")
    return await _submit_job(file.filename, markdown, document_type, session_id,
                             original=content, normalization=norm)


def _get_job(job_id: str) -> Optional[dict]:
    """In-memory job, else rebuilt from the stage results kept in object
    storage (survives app restarts and closed browser windows)."""
    mem = _job_store.get(job_id)
    # Starting a later stage (advance_job) or its live events add an entry with only the
    # session and stage fields; the requirement result itself then comes from storage.
    if mem and mem.get("result"):
        return mem
    from k9_dow.gates.hil_gateway import load_stage_result
    first = load_stage_result(_config, job_id, "requirement") or load_stage_result(_config, job_id, "jcids")
    if not first:
        return mem
    return {"job_id": job_id, "status": "complete", "result": first,
            "filename": first.get("filename") or "", "document_type": first.get("document_type") or "",
            "from_storage": True}


@app.get("/jobs/history")
async def jobs_history(limit: int = 30):
    """Every job with a stored stage result, newest first: stages run, each
    HIL gate's decision (who, when) or pending, from object storage."""
    from k9_dow.gates.hil_gateway import job_history, list_job_ids
    loop = asyncio.get_event_loop()
    try:
        ids = await loop.run_in_executor(None, list_job_ids, _config)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Job history unavailable: {exc}")
    newest = sorted(ids, reverse=True)[:max(1, min(limit, 100))]   # JOB-YYYYMMDD-… sorts by date
    jobs = []
    for jid in newest:
        jobs.append(await loop.run_in_executor(None, job_history, _config, jid, ids[jid]))
    from k9_dow.gates.hil_gateway import resume_mode
    return JSONResponse({"jobs": jobs, "hil_url": os.environ.get("HIL_PUBLIC_URL", "https://hil.k9x.ai"),
                         "resume_mode": resume_mode()},
                        headers={"Cache-Control": "no-store"})


class LoginReq(BaseModel):
    username: str
    password: str


@app.post("/auth/login")
async def auth_login(req: LoginReq):
    from k9_dow.api.auth import login
    result = login(req.username, req.password)
    if not result:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return result


@app.get("/auth/me")
async def auth_me(authorization: str = Header(default="")):
    """Who this session token belongs to (used to restore a session on reload)."""
    from k9_dow.api.auth import verify
    data = verify(authorization.removeprefix("Bearer ").strip()) if authorization else None
    if not data:
        raise HTTPException(status_code=401, detail="Not signed in")
    return {"user": data["u"], "role": data["r"]}


@app.get("/auth/public")
async def auth_public():
    """Sign-in page: the logins of this public demonstration, and the resume mode."""
    from k9_dow.api.auth import public_logins
    from k9_dow.gates.hil_gateway import resume_mode
    return {"logins": public_logins(), "resume_mode": resume_mode()}


class AdvanceReq(BaseModel):
    session_id: str = ""


@app.post("/jobs/{job_id}/advance")
async def advance_job(job_id: str, req: Optional[AdvanceReq] = None, admin: dict = Depends(require_admin)):
    """DAS admin starts the next stage of a job whose gate K9X HIL approved.
    Refuses unless an approval is on record and that stage hasn't started."""
    _require_llm()
    loop = asyncio.get_event_loop()
    event, nxt = await loop.run_in_executor(None, _next_stage_event, job_id, admin["u"])
    if not nxt:
        raise HTTPException(status_code=409, detail="Nothing to start: no HIL approval waiting, or the next stage already started")
    # Live events for this stage go to the admin's browser session (the job
    # may have been submitted from another session, or before a restart).
    if req and req.session_id:
        _job_store.setdefault(job_id, {"job_id": job_id})["session_id"] = req.session_id
    item = _enqueue_pipeline(job_id, nxt["stage"], nxt["gate"], nxt.get("approved_by"), admin["u"])
    log.info("[API] %s queued %s for job=%s (approved at %s by %s)",
             admin["u"], nxt["stage"], job_id, nxt["gate"], nxt.get("approved_by"))
    return {"job_id": job_id, "queued": nxt["stage"], "started": nxt["stage"], "status": item["status"],
            "after_gate": nxt["gate"], "approved_by": nxt.get("approved_by"), "started_by": admin["u"]}


@app.post("/jobs/{job_id}/withdraw")
async def withdraw(job_id: str, req: Optional[AdvanceReq] = None, user: dict = Depends(require_user)):
    """Withdraw a job: the DAS admin any job, a visitor the jobs their own session submitted.
    A queued job is never dispatched; a running stage stops before its next agent; later HIL
    decisions for it are recorded but start nothing. The record is kept (who, when)."""
    from k9_dow.gates.hil_gateway import job_history, withdraw_job, withdrawn
    loop = asyncio.get_event_loop()
    mem = _job_store.get(job_id) or {}
    own = bool(req and req.session_id) and mem.get("session_id") == req.session_id
    if user.get("r") != "admin" and not own:
        raise HTTPException(status_code=403, detail="Only the DAS admin or the visitor who submitted this job can withdraw it")
    if await loop.run_in_executor(None, withdrawn, _config, job_id):
        raise HTTPException(status_code=409, detail="Already withdrawn")
    if not mem:
        hist = await loop.run_in_executor(None, job_history, _config, job_id)
        if not hist.get("steps"):
            raise HTTPException(status_code=404, detail="Job not found")
        if hist.get("complete"):
            raise HTTPException(status_code=409, detail="This job is complete; there is nothing to withdraw")
    rec = await loop.run_in_executor(None, withdraw_job, _config, job_id, user.get("u") or "?")
    if job_id in _job_store:
        _job_store[job_id]["status"] = "withdrawn"
    log.info("[API] %s withdrew job=%s", user.get("u"), job_id)
    return {"job_id": job_id, "withdrawn": rec}


@app.delete("/jobs/{job_id}/data")
async def delete_withdrawn_job_data(job_id: str, admin: dict = Depends(require_admin)):
    """DAS admin: clean up a withdrawn job (its stored results and packages). The
    withdrawal record stays, so the job still shows who withdrew it and when."""
    from k9_dow.gates.hil_gateway import delete_job_data, withdrawn
    loop = asyncio.get_event_loop()
    if not await loop.run_in_executor(None, withdrawn, _config, job_id):
        raise HTTPException(status_code=409, detail="Withdraw the job first")
    n = await loop.run_in_executor(None, delete_job_data, _config, job_id)
    _job_store.pop(job_id, None)
    log.info("[API] %s deleted %d stored objects of withdrawn job=%s", admin.get("u"), n, job_id)
    return {"job_id": job_id, "deleted": n}


@app.get("/governance/alerts")
async def governance_alerts_view(start: str = "", end: str = "", admin: dict = Depends(require_admin)):
    """Every governance hold, override and rejection between two days (default: today), newest first."""
    from datetime import date
    from k9_dow.gates.hil_gateway import alerts_topic, governance_alerts
    today = date.today().isoformat()
    start, end = (start or today)[:10], (end or start or today)[:10]
    try:
        date.fromisoformat(start); date.fromisoformat(end)
    except ValueError:
        raise HTTPException(status_code=422, detail="Dates as YYYY-MM-DD")
    alerts = await asyncio.get_event_loop().run_in_executor(None, governance_alerts, _config, start, end)
    return JSONResponse({"start": start, "end": end, "topic": alerts_topic(), "alerts": alerts},
                        headers={"Cache-Control": "no-store"})


@app.get("/jobs/{job_id}")
async def get_job(job_id: str):
    data = _get_job(job_id)
    if data:
        return data
    return {"job_id": job_id, "status": "not_found"}


# ICD composition (strip_json_blocks/extract_text/compose_icd) moved to
# k9_dow.utils.icd_composer so jcids_orchestrator.py's S3 upload can produce
# the same reviewer-facing document as these on-demand endpoints, instead of
# only a raw JSON dump.
from k9_dow.utils.icd_composer import icd_metadata
from k9_dow.utils.icd_composer import (
    compose_icd as _compose_icd,
    extract_text as _extract_text,
    strip_json_blocks as _strip_json_blocks,
)


def _input_doc_prefix(job_data: dict) -> str:
    """Short, filename-safe stem of the input document, for prefixing output
    filenames so multiple runs in one session stay distinguishable."""
    input_filename = job_data.get("filename") or ""
    stem = Path(input_filename).stem if input_filename else ""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")
    return stem[:40] or "input"


def _extract_docs(job_data: dict) -> list[dict]:
    """The job's documents: the requirement (or JCIDS-era ICD) package, the JSD recommendation,
    the Document Screening Report, and each later run's package once it exists."""
    from k9_dow.gates.hil_gateway import load_stage_result
    result = job_data.get("result", job_data)
    if not result.get("view_generation") and not result.get("gate_readiness"):
        return []
    job_id = result.get("job_id", "unknown")
    input_prefix = _input_doc_prefix(job_data)
    content = _compose_icd(job_data)
    if result.get("orchestrator") != "requirement":          # JCIDS-era job
        return [{"id": "icd", "section": "Deliverables", "agent": f"Initial Capabilities Document (ICD) — {input_prefix}",
                 "filename": f"{job_id}-ICD.md", "size": len(content)}]
    docs = [{"id": "requirement", "section": "Deliverables",
             "agent": f"Service capability requirement: validation review package — {input_prefix}",
             "filename": f"{job_id}-Requirement-Package.md", "size": len(content)}]
    jsd = (result.get("joint_review") or {}).get("jsd")
    if jsd:
        from k9_dow.utils.icd_composer import extract_text
        docs.append({"id": "jsd", "section": "Deliverables", "agent": "Joint Staffing Designator recommendation (JCI review)",
                     "filename": f"{job_id}-JSD-Recommendation.md", "size": len(extract_text(jsd))})
    screening = load_stage_result(_config, job_id, "screening") or {}
    if screening.get("screened_at"):
        from k9_dow.governance.document_screening import report_markdown
        n_warn, n_open = screening.get("warning_count", 0), screening.get("not_screened_count", 0)
        status = (f"{n_warn} warning(s)" if screening.get("status") != "incomplete"
                  else f"incomplete: {n_open} check(s) did not run" + (f", {n_warn} warning(s)" if n_warn else ""))
        docs.append({"id": "screening", "section": "Deliverables", "agent": f"Document Screening Report ({status})",
                     "filename": f"{job_id}-Document-Screening-Report.md", "size": len(report_markdown(screening))})
    for run, label in (("mdd_package", "Materiel Development Decision package"),
                       ("msa", "Milestone A package (AoA summary, ASR, acquisition strategy)"),
                       ("tmrr", "System Requirements Review package")):
        md = _compose_run_package(job_id, run)
        if md:
            docs.append({"id": run, "section": "Deliverables", "agent": label,
                         "filename": f"{job_id}-{DOC_NAMES[run]}.md", "size": len(md)})
    return docs


@app.get("/jobs/{job_id}/docs")
async def list_docs(job_id: str):
    data = _get_job(job_id)
    if not data:
        log.warning("[API] /docs: job %s not found in store. Keys: %s", job_id, list(_job_store.keys()))
        raise HTTPException(status_code=404, detail="Job not found", headers={"Cache-Control": "no-store"})
    log.info("[API] /docs: composing docs for job=%s", job_id)
    try:
        docs = _extract_docs(data)
        quality = await _quality_report_md(job_id) if docs else None
        if quality:
            docs.append({"id": "quality", "section": "Deliverables",
                         "agent": "Quality report — the package graded against its input document",
                         "filename": f"{job_id}-ICD-Quality.md", "size": len(quality)})
        return JSONResponse(
            content={"job_id": job_id, "docs": docs},
            headers={"Cache-Control": "no-store"},
        )
    except Exception as exc:
        log.error("[API] /docs failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/jobs/{job_id}/docs/{doc_id}")
async def download_doc(job_id: str, doc_id: str):
    from fastapi.responses import Response

    data = _get_job(job_id)
    if not data:
        raise HTTPException(status_code=404, detail="Job not found", headers={"Cache-Control": "no-store"})

    if doc_id == "quality":
        md = await _quality_report_md(job_id)
        if md is None:
            raise HTTPException(status_code=404, detail="Not graded yet")
        return Response(content=md, media_type="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="{job_id}-ICD-Quality.md"',
                                 "Cache-Control": "no-store"})

    if doc_id != "icd":
        md = await _doc_markdown(job_id, doc_id)
        return Response(content=md, media_type="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="{job_id}-{DOC_NAMES.get(doc_id, doc_id)}.md"',
                                 "Cache-Control": "no-store"})

    if doc_id == "icd":
        # Serve static sample for demo job
        if job_id == "JOB-20260628-DEMO01":
            sample_md = _OUTPUT_SAMPLES_DIR / "sample_ICD.md"
            if sample_md.exists():
                content = sample_md.read_text(encoding="utf-8")
                return Response(
                    content=content,
                    media_type="text/markdown",
                    headers={"Content-Disposition": f'attachment; filename="{job_id}-ICD.md"'},
                )
        content = _compose_icd(data)
        filename = f"{job_id}-ICD.md"
        return Response(
            content=content,
            media_type="text/markdown",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    raise HTTPException(status_code=404, detail="Document not found")


# ── Quality check: grade the generated ICD against its input document ──

_grading: dict = {}   # job_id -> {"status": "running", "started": ts} while a grade runs


def _restore_generator_model() -> None:
    """One GPU cannot hold the generator and the grader together, so loading
    the grader unloads the generator. Swap back right after grading -- unload
    the grader, load the generator -- so the next Analyze does not wait for it."""
    import urllib.request
    factory = (_config.get("inference") or {}).get("llm_factory", {})
    base = str(factory.get("base_url") or settings.OLLAMA_HOST).rstrip("/")
    models = factory.get("models", {})
    judge = (models.get("judge") or {}).get("model")
    general = (models.get("general") or {}).get("model")
    steps = [{"model": general, "keep_alive": os.getenv("OLLAMA_KEEP_ALIVE", "1h")}]
    if judge and judge != general:
        steps.insert(0, {"model": judge, "keep_alive": 0})
    for body in steps:
        if not body["model"]:
            continue
        try:
            req = urllib.request.Request(base + "/api/generate", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=300).read()
            log.info("[Grade] %s %s", "unloaded" if body["keep_alive"] == 0 else "reloaded", body["model"])
        except Exception as exc:
            log.warning("[Grade] model swap-back (%s) failed: %s", body["model"], exc)


def _grade_job(job_id: str) -> None:
    from k9_dow.gates.hil_gateway import save_stage_result
    from k9_dow.quality.icd_grader import grade
    try:
        data = _get_job(job_id) or {}
        jcids = data.get("result") or {}
        filename = jcids.get("filename") or data.get("filename") or ""
        source = _resolve_demo_path(filename).read_text(encoding="utf-8")
        result = grade(source, _compose_icd(data), _config,
                       input_name=filename, output_name=f"{job_id} ICD")
        result["graded_at"] = datetime.now(timezone.utc).isoformat()
        save_stage_result(_config, job_id, "quality-jcids", result)
        _grading.pop(job_id, None)
    except Exception as exc:
        log.warning("[Grade] job=%s failed: %s", job_id, exc)
        _grading[job_id] = {"status": "error", "detail": str(exc)[:300]}
    finally:
        _restore_generator_model()


def _pct(v) -> str:
    return "—" if v is None else f"{round(v * 100)}%"


async def _quality_report_md(job_id: str) -> Optional[str]:
    """The stored grade as a document the reviewer can keep with the ICD."""
    from k9_dow.gates.hil_gateway import load_stage_result
    g = await asyncio.get_event_loop().run_in_executor(None, load_stage_result, _config, job_id, "quality-jcids")
    if not g:
        return None
    f, c, ci = g.get("faithfulness") or {}, g.get("completeness") or {}, g.get("citation_accuracy") or {}
    lines = [
        f"# ICD Quality Report — {job_id}", "",
        "The generated Initial Capabilities Document was analysed against its input document "
        "and rated by an independent model (a different model family from the one that wrote it).", "",
        "| | |", "|---|---|",
        f"| Input document | {g.get('input_document', '—')} |",
        f"| Output document | {job_id}-ICD |",
        f"| Overall score | **{_pct(g.get('overall'))}** |" if g.get("overall") is not None
        else "| Overall score | not available: faithfulness was not evaluated |",
        f"| Scored by | {g.get('scored_by', '—')} |",
        f"| Graded at | {g.get('graded_at', '—')} ({g.get('elapsed_s', '?')} s) |", "",
        "## Scores", "",
        "| Check | Score | Detail |", "|---|---|---|",
        (f"| Faithfulness | {_pct(f.get('score'))} | {f.get('supported', '?')} of {f.get('judged', '?')} "
         "model elements supported by the source (judged by the grader model) |") if f.get("score") is not None
        else f"| Faithfulness | not evaluated | {f.get('note', '')} |",
        f"| Completeness | {_pct(c.get('score'))} | "
        + (f"missing: {', '.join(c['missing'])}" if c.get("missing") else "all required sections present")
        + " (checked by code) |",
        f"| Citation accuracy | {_pct(ci.get('score'))} | {ci.get('found', 0)} of {ci.get('checked', 0)} "
        "verbatim quotes in the architecture views found in the source (checked by code) |", "",
    ]
    if f.get("flagged"):
        lines += ["## Model elements not supported by the source", ""]
        lines += [f"- **{x.get('id')}** ({x.get('verdict', '?')}): {x.get('text', '')}" for x in f["flagged"]]
        lines.append("")
    if ci.get("not_found"):
        lines += ["## Quotations not found in the source", ""] + [f"- \"{q}\"" for q in ci["not_found"]] + [""]
    lines += ["## How to read this", "",
              g.get("note") or "Aid for the human reviewer, not a verdict.", ""]
    return "\n".join(lines)


@app.get("/jobs/{job_id}/grade")
async def get_grade(job_id: str):
    from k9_dow.gates.hil_gateway import load_stage_result
    if job_id in _grading:
        return _grading[job_id]
    loop = asyncio.get_event_loop()
    stored = await loop.run_in_executor(None, load_stage_result, _config, job_id, "quality-jcids")
    if stored:
        return {"status": "done", **stored}
    model = ((_config.get("inference") or {}).get("llm_factory", {}).get("models", {}).get("judge", {}).get("model"))
    return {"status": "not_graded", "scored_by": model}


@app.post("/jobs/{job_id}/grade")
async def start_grade(job_id: str, user: dict = Depends(require_user)):
    """Any signed-in user starts grading once per job; only the DAS admin can
    grade a job again (grading loads a second large model on the GPU)."""
    from k9_dow.gates.hil_gateway import load_stage_result
    if maintenance()["on"]:      # grading loads the grader model
        raise HTTPException(status_code=503, detail=maintenance()["message"])
    if _grading.get(job_id, {}).get("status") == "running":
        return _grading[job_id]
    if not _get_job(job_id):
        raise HTTPException(status_code=404, detail="Job not found")
    if user.get("r") != "admin":
        stored = await asyncio.get_event_loop().run_in_executor(
            None, load_stage_result, _config, job_id, "quality-jcids")
        if stored:
            raise HTTPException(status_code=409, detail="Already graded; only the DAS admin can grade again")
    _grading[job_id] = {"status": "running", "started": datetime.now(timezone.utc).isoformat()}
    asyncio.get_event_loop().run_in_executor(None, _grade_job, job_id)
    return _grading[job_id]


DOC_NAMES = {"requirement": "Requirement-Package", "icd": "ICD", "jsd": "JSD-Recommendation",
             "screening": "Document-Screening-Report",
             "mdd_package": "MDD-Package", "msa": "Milestone-A-Package", "tmrr": "SRR-Package",
             "milestone": "Milestone-Package", "quality": "ICD-Quality"}


async def _doc_markdown(job_id: str, doc_id: str) -> str:
    """The markdown behind every View page, Word download and job record of a job, with each
    "Awaiting HIL Review" status replaced by the gate's decision of record once it is decided."""
    from k9_dow.gates.hil_gateway import job_history, stamp_decisions
    md = await _doc_markdown_as_written(job_id, doc_id)
    if "Awaiting HIL Review" not in md:
        return md
    hist = await asyncio.get_event_loop().run_in_executor(None, job_history, _config, job_id)
    return stamp_decisions(md, hist.get("steps") or [])


async def _doc_markdown_as_written(job_id: str, doc_id: str) -> str:
    """The markdown of a package as it was generated (before its gate was decided)."""
    if doc_id in ("mdd_package", "msa", "tmrr"):
        md = _compose_run_package(job_id, doc_id)
        if md is None:
            raise HTTPException(status_code=404, detail=f"The {doc_id} run has not completed for this job")
        return md
    if doc_id == "milestone":                      # JCIDS-era jobs
        md = _compose_milestone_package(job_id)
        if md is None:
            raise HTTPException(status_code=404, detail="Acquisition has not run for this job")
        return md
    if doc_id == "quality":
        md = await _quality_report_md(job_id)
        if md is None:
            raise HTTPException(status_code=404, detail="Not graded yet")
        return md
    if doc_id == "screening":
        from k9_dow.gates.hil_gateway import load_stage_result
        from k9_dow.governance.document_screening import report_markdown
        rep = load_stage_result(_config, job_id, "screening")
        if not rep or "screened_at" not in rep:
            raise HTTPException(status_code=404, detail="No screening report for this job")
        return report_markdown(rep)
    if doc_id not in ("requirement", "icd", "jsd"):
        raise HTTPException(status_code=404, detail="Document not found")
    data = _get_job(job_id)
    if not data:
        raise HTTPException(status_code=404, detail="Job not found", headers={"Cache-Control": "no-store"})
    if doc_id == "jsd":
        from k9_dow.utils.icd_composer import extract_text
        jsd = ((data.get("result") or {}).get("joint_review") or {}).get("jsd")
        if not jsd:
            raise HTTPException(status_code=404, detail="No JSD recommendation for this job")
        return extract_text(jsd)
    return _compose_icd(data)


@app.get("/jobs/{job_id}/docx/{doc_id}")
async def download_docx(job_id: str, doc_id: str):
    """Word version of any job document, from the same markdown as its View page."""
    from fastapi.responses import Response
    from k9_dow.reporting.docx.md_document import markdown_to_docx
    md = await _doc_markdown(job_id, doc_id)
    body = await asyncio.get_event_loop().run_in_executor(None, markdown_to_docx, md)
    name = f"{job_id}-{DOC_NAMES.get(doc_id, doc_id)}.docx"
    return Response(content=body,
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


RECORD_DOCS = (("requirement", "Requirement package"), ("screening", "Document screening report"),
               ("jsd", "Joint Staffing Designator recommendation"), ("mdd_package", "MDD package"),
               ("msa", "Milestone A package"), ("tmrr", "SRR package"))


def _record_cover(job_id: str, hist: dict, included: list) -> str:
    """Cover sheet of a job's record: every stage and gate, when, by whom, and the files."""
    from k9_dow.gates.hil_gateway import load_stage_result
    from k9_dow.config.process_model import load_process_model
    pm = load_process_model()
    titles = {g.id: g.title for g in pm.gates.values()} if hasattr(pm, "gates") else {}
    run_titles = {"requirement": "Requirement (validation review package)", "mdd_package": "MDD package",
                  "msa": "MSA: Milestone A package", "tmrr": "TMRR: SRR package"}
    when = lambda iso: (iso or "")[:19].replace("T", " ") + (" UTC" if iso else "")
    lines = [f"# Job Record: {hist.get('document_title') or job_id}", "",
             "## DRAFT — FOR DEMONSTRATION PURPOSES ONLY", "",
             f"**Job ID:** {job_id}",
             f"**Source document:** {hist.get('filename') or 'NOT RECORDED'}",
             f"**Process model:** {hist.get('process_model')} (Joint Force Requirements Process; "
             "Major Capability Acquisition pathway, DoDI 5000.85)",
             f"**Status:** {'Complete: SRR approved' if hist.get('complete') else 'In progress'}",
             f"**Record compiled:** {when(datetime.now(timezone.utc).isoformat())}",
             "**Classification:** UNCLASSIFIED — PROOF OF CONCEPT", "",
             "## Stages and decisions", "",
             "Agents prepared each package; each gate was decided by a named person in K9X HIL. "
             "Times are when DAS recorded the decision.", "",
             "| # | Step | Type | Outcome | By | Date and time | Where decided |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for n, st in enumerate(hist.get("steps") or [], 1):
        if st.get("kind") == "gate":
            hil = st.get("hil") or {}
            where = f"K9X HIL · {hil.get('application', '')} › {hil.get('queue', '')}" if hil else "K9X HIL"
            name = titles.get(st["step"], st["step"]) + (" (parallel, non-blocking)" if st.get("parallel") else "")
            lines.append(f"| {n} | {name} | Human decision | {str(st.get('state', '')).capitalize()} | "
                         f"{st.get('actor') or '—'} | {when(st.get('decided_at')) or '—'} | {where} |")
        else:
            started = load_stage_result(_config, job_id, f"started-{st['step']}") or {}
            by = f"started by {started['by']}" if started.get("by") else ("submitted" if st["step"] == "requirement" else "—")
            lines.append(f"| {n} | {run_titles.get(st['step'], st['step'])} | Agents | {str(st.get('state', '')).capitalize()} | "
                         f"{by} | {when(started.get('at')) or '—'} | DAS |")
    comments = [(st, st.get("comment")) for st in hist.get("steps") or [] if st.get("comment")]
    if comments:
        lines += ["", "## Decision comments", ""]
        lines += [f"- **{titles.get(st['step'], st['step'])}** ({st.get('actor')}): {c}" for st, c in comments]
    lines += ["", "## Files in this record", "", "| File | Contents |", "| --- | --- |"]
    lines += [f"| {fname} | {label} |" for fname, label in included]
    lines += ["", "Each document is included as Markdown (.md) and Word (.docx), generated from the same "
              "text as its View page in DAS. decisions.json holds the same decisions in machine-readable form.",
              "", "---", "", f"*Generated by DAS (Defense Acquisition System) — Built on K9-AIF Framework*"]
    return "\n".join(lines)


@app.get("/jobs/{job_id}/record.zip")
async def job_record(job_id: str):
    """The whole record of a job in one file: a cover sheet with each stage and gate (who,
    when, where decided), every package as .md and .docx, and decisions.json."""
    import io
    import zipfile
    from fastapi.responses import Response
    from k9_dow.gates.hil_gateway import job_history
    from k9_dow.reporting.docx.md_document import markdown_to_docx
    loop = asyncio.get_event_loop()
    hist = await loop.run_in_executor(None, job_history, _config, job_id)
    if not hist.get("steps"):
        raise HTTPException(status_code=404, detail="Job not found")
    docs, included = [], []
    for n, (doc_id, label) in enumerate(RECORD_DOCS, 1):
        try:
            md = await _doc_markdown(job_id, doc_id)
        except HTTPException:
            continue                                  # stage not reached, or no such report
        base = f"{n:02d}-{DOC_NAMES.get(doc_id, doc_id)}"
        docs.append((base, md))
        included.append((f"{base}.md / .docx", label))
    cover = _record_cover(job_id, hist, [("00-Cover-Sheet.md / .docx", "This cover sheet")] + included
                          + [("decisions.json", "Stages and decisions, machine-readable")])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for base, md in [("00-Cover-Sheet", cover)] + docs:
            z.writestr(f"{job_id}/{base}.md", md)
            z.writestr(f"{job_id}/{base}.docx", await loop.run_in_executor(None, markdown_to_docx, md))
        z.writestr(f"{job_id}/decisions.json", json.dumps(hist, indent=2, default=str))
    return Response(content=buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{job_id}-Record.zip"',
                             "Cache-Control": "no-store"})


@app.get("/jobs/{job_id}/view/{doc_id}")
async def view_doc(job_id: str, doc_id: str):
    # Serve static sample for demo job
    if job_id == "JOB-20260628-DEMO01" and doc_id in ("icd", "requirement"):
        sample_md = _OUTPUT_SAMPLES_DIR / "sample_ICD.md"
        if sample_md.exists():
            return _render_icd_html(job_id, sample_md.read_text(encoding="utf-8"))
    return _render_icd_html(job_id, await _doc_markdown(job_id, doc_id))


def _compose_run_package(job_id: str, run: str) -> Optional[str]:
    """MDD, Milestone A or SRR review package (process model mca-2026-10)."""
    from k9_dow.gates.hil_gateway import load_stage_result
    from k9_dow.utils.dodaf_views import relabel_views
    from k9_dow.utils.icd_composer import compose_package
    stored = load_stage_result(_config, job_id, run)
    if stored and not (stored.get("generated_at") or stored.get("saved_at")):
        # Stored before runs recorded when they were generated: the run's start is the package's date.
        started = load_stage_result(_config, job_id, f"started-{run}") or {}
        if started.get("at"):
            stored = {**stored, "generated_at": started["at"]}
    return relabel_views(compose_package(stored)) if stored else None


def _compose_milestone_package(job_id: str) -> Optional[str]:
    """Stage 2 (Acquisition) output as a readable document: the JROC decision
    it started from, the PATHWAY-MILESTONE criteria, and each agent's findings."""
    from k9_dow.gates.gate_registry import DAS_GATES
    from k9_dow.gates.hil_gateway import load_stage_result
    from k9_dow.utils.dodaf_views import relabel_views
    from k9_dow.utils.icd_composer import extract_text, nest_section, with_computed_score
    acq = load_stage_result(_config, job_id, "acquisition")
    if not acq:
        return None
    acq = with_computed_score(acq, "PATHWAY-MILESTONE", job_id)
    d = acq.get("jroc_decision") or {}
    lines = [f"# Milestone Review Package — {acq.get('document_title') or job_id}", "",
             f"**Job ID:** {job_id}",
             f"**Gate:** PATHWAY-MILESTONE (Acquisition Pathway / Milestone Decision)",
             f"**Started after:** JROC-VALIDATION approved by {d.get('actor') or '?'}"
             f"{' on ' + d['decided_at'][:19].replace('T', ' ') + ' UTC' if d.get('decided_at') else ''}",
             f"**Status:** Awaiting HIL Review (PATHWAY-MILESTONE)",
             "**Classification:** UNCLASSIFIED — PROOF OF CONCEPT", ""]
    if d.get("comment"):
        lines += [f"> JROC reviewer comment: {d['comment']}", ""]
    lines += ["## Entry criteria", ""] + [f"- {c}" for c in DAS_GATES["PATHWAY-MILESTONE"].entry_criteria] + [""]
    titles = {"criteria": "Criteria loaded", "evidence": "Evidence", "readiness_score": "Readiness assessment",
              "gap_report": "Gaps", "artifact_manifest": "Artifacts", "completeness_check": "Completeness check",
              "review_package": "Milestone review package"}
    for section, heading in (("gate_readiness", "Gate readiness"), ("review_package", "Review package")):
        part = acq.get(section) or {}
        if not part:
            continue
        lines += [f"## {heading}", ""]
        for key, val in part.items():
            if not isinstance(val, dict):      # squad bookkeeping (status, squad_id)
                continue
            text = extract_text(val.get("output", val))
            if text and text.strip():
                lines += [f"### {titles.get(key, key.replace('_', ' ').capitalize())}", "", nest_section(text), ""]
    return relabel_views("\n".join(lines))


def _render_icd_html(job_id: str, md_content: str):
    from fastapi.responses import HTMLResponse
    in_table = False
    html = f"""<!DOCTYPE html>
<html><head>
<meta charset="UTF-8">
<title>ICD — {job_id}</title>
<style>
  body {{ font-family: -apple-system, sans-serif; max-width: 900px; margin: 40px auto; padding: 0 24px;
         background: #0f172a; color: #e2e8f0; line-height: 1.7; }}
  h1 {{ color: #3b82f6; border-bottom: 2px solid #334155; padding-bottom: 8px; }}
  h2 {{ color: #3b82f6; margin-top: 32px; border-bottom: 1px solid #334155; padding-bottom: 4px; }}
  h3 {{ color: #22c55e; margin-top: 24px; }}
  table {{ border-collapse: collapse; width: 100%; margin: 12px 0; font-size: 13px; }}
  th, td {{ border: 1px solid #334155; padding: 8px 12px; text-align: left; }}
  th {{ background: #1e293b; color: #94a3b8; font-weight: 600; }}
  td {{ background: #0f172a; }}
  strong {{ color: #e2e8f0; }}
  em {{ color: #94a3b8; }}
  hr {{ border: none; border-top: 1px solid #334155; margin: 24px 0; }}
  .draft {{ background: rgba(245,158,11,0.1); border: 1px solid rgba(245,158,11,0.3);
            color: #f59e0b; padding: 8px 16px; border-radius: 6px; font-size: 13px; margin: 16px 0; }}
  a.dl {{ display: inline-block; background: #22c55e; color: #000; padding: 8px 20px;
          border-radius: 6px; text-decoration: none; font-weight: 600; font-size: 13px; margin: 16px 0; }}
  a.dl:hover {{ opacity: 0.8; }}
</style>
</head><body>
<a class="dl" href="/jobs/{job_id}/docs/icd">Download as Markdown</a>
"""

    for line in md_content.split("\n"):
        if line.startswith("# "):
            if in_table: html += "</table>\n"; in_table = False
            html += f"<h1>{line[2:]}</h1>\n"
        elif line.startswith("## DRAFT"):
            html += f'<div class="draft">{line[3:]}</div>\n'
        elif line.startswith("## "):
            if in_table: html += "</table>\n"; in_table = False
            html += f"<h2>{line[3:]}</h2>\n"
        elif line.startswith("### "):
            if in_table: html += "</table>\n"; in_table = False
            html += f"<h3>{line[4:]}</h3>\n"
        elif line.startswith("---"):
            if in_table: html += "</table>\n"; in_table = False
            html += "<hr>\n"
        elif line.startswith("|"):
            if "---|" in line:
                continue
            cells = [c.strip() for c in line.split("|")[1:-1]]
            if not in_table:
                html += "<table><tr>" + "".join(f"<th>{c}</th>" for c in cells) + "</tr>\n"
                in_table = True
            else:
                html += "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>\n"
        elif line.strip() == "":
            if in_table: html += "</table>\n"; in_table = False
            html += "\n"
        else:
            if in_table: html += "</table>\n"; in_table = False
            html += f"<p>{line}</p>\n"

    if in_table: html += "</table>\n"
    html += "</body></html>"
    return HTMLResponse(content=html)


@app.post("/gates/{gate_id}/decide")
async def gate_decision(gate_id: str, action: str = Form(...), decided_by: str = Form(...), rationale: str = Form(default="")):
    from k9_dow.gates.gate_registry import GateRegistry
    from k9_dow.gates.gate_model import GateDecision
    from k9_dow.graph.schema import GateAction

    registry = GateRegistry()
    try:
        registry.init_gate(gate_id)
        decision = GateDecision(
            gate_id=gate_id,
            action=GateAction(action),
            decided_by=decided_by,
            rationale=rationale,
        )
        status = registry.record_decision(gate_id, decision)
        return {"gate_id": gate_id, "state": status.state, "may_proceed": registry.may_proceed(gate_id)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/graph/invariants")
async def check_invariants():
    try:
        from neo4j import GraphDatabase
        driver = GraphDatabase.driver(
            settings.NEO4J_URI,
            auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
        )
        from k9_dow.graph.invariants import check_all_invariants
        results = check_all_invariants(driver)
        driver.close()
        return [{"id": r.id, "name": r.name, "passed": r.passed, "violations": r.violations} for r in results]
    except Exception as exc:
        return {"status": "unavailable", "reason": str(exc)}
