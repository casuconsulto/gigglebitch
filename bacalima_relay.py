"""bacalima relay: mu posts in #bacalima, mu's token stays on this box.

the bacalima engine runs on the muse vm (this box has 909MB ram, the
model alone is 356MB), but the face in discord is mu, not tacitus.
instead of copying mu's token to the vm, the vm poller hands reply
text here with a service token and this route posts as mu.

the service token buys exactly one capability: post (text reply or
voice message) in one channel, hardcoded by env, rate-capped. a leak
means spam in a toy channel, not mu's whole identity.

env:
  BACALIMA_SERVICE_TOKEN  bearer the vm poller presents (required;
                          unset = routes 503, fail closed)
  BACALIMA_CHANNEL_ID     the only channel this can post to
  DISCORD_TOKEN           mu's bot token (already in this env)
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import time
import urllib.request
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

router = APIRouter(prefix="/bacalima", tags=["bacalima"])

DEFAULT_CHANNEL = "1582911912558067887"  # #bacalima, the lab
SNOWFLAKE = re.compile(r"^\d{1,20}$")
RATE_CAP = 30            # posts per window, all routes combined
RATE_WINDOW_S = 3600
_hits: list[float] = []


class ReplyIn(BaseModel):
    content: str
    message_id: str | None = None  # reply target; None = plain post (seed)


class VoiceIn(BaseModel):
    audio_base64: str              # ogg/opus
    duration_secs: float


def _check(request: Request, rate: bool = True) -> str:
    """auth + rate cap; returns mu's token or raises."""
    expected = os.environ.get("BACALIMA_SERVICE_TOKEN")
    mu_token = os.environ.get("DISCORD_TOKEN")
    if not expected or not mu_token:
        raise HTTPException(503, "bacalima relay not configured")
    presented = request.headers.get("authorization", "")
    if not presented.startswith("Bearer ") or not secrets.compare_digest(
            presented[7:], expected):
        raise HTTPException(401, "bad service token")
    if rate:  # posting routes only; queue polling is not posting
        now = time.time()
        _hits[:] = [t for t in _hits if now - t < RATE_WINDOW_S]
        if len(_hits) >= RATE_CAP:
            raise HTTPException(429, "bacalima relay rate cap")
        _hits.append(now)
    return mu_token


def _channel() -> str:
    return os.environ.get("BACALIMA_CHANNEL_ID", DEFAULT_CHANNEL)


def _discord_post(mu_token: str, body: bytes, content_type: str) -> dict:
    req = urllib.request.Request(
        f"https://discord.com/api/v10/channels/{_channel()}/messages",
        data=body, method="POST",
        headers={"Authorization": f"Bot {mu_token}",
                 "Content-Type": content_type,
                 "User-Agent": "mu-bacalima-relay (casuconsulto.click)"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


@router.post("/reply")
async def bacalima_reply(payload: ReplyIn, request: Request):
    mu_token = _check(request)
    content = payload.content.strip()
    if not content or len(content) > 1900:
        raise HTTPException(400, "content must be 1..1900 chars")
    body: dict = {"content": content, "allowed_mentions": {"parse": []}}
    if payload.message_id is not None:
        if not SNOWFLAKE.match(payload.message_id):
            raise HTTPException(400, "message_id must be a snowflake")
        body["message_reference"] = {"message_id": payload.message_id,
                                     "fail_if_not_exists": False}
    try:
        msg = await asyncio.to_thread(
            _discord_post, mu_token, json.dumps(body).encode(),
            "application/json")
    except Exception as e:
        raise HTTPException(502, f"discord post failed: {type(e).__name__}")
    return {"ok": True, "message_id": msg["id"], "channel_id": _channel()}


@router.post("/voice")
async def bacalima_voice(payload: VoiceIn, request: Request):
    """post a voice message as mu (seed/test gibberish, same lock)."""
    mu_token = _check(request)
    try:
        audio = base64.b64decode(payload.audio_base64, validate=True)
    except Exception:
        raise HTTPException(400, "audio_base64 is not base64")
    if not audio or len(audio) > 2 * 1024 * 1024:
        raise HTTPException(400, "audio must be 1 byte..2MB")
    if not (0 < payload.duration_secs <= 120):
        raise HTTPException(400, "duration_secs must be 0..120")
    waveform = base64.b64encode(bytes([40, 90, 160, 220, 180, 120, 60, 30] * 8)).decode()
    payload_json = {"flags": 8192, "attachments": [{
        "id": 0, "filename": "voice-message.ogg",
        "duration_secs": payload.duration_secs, "waveform": waveform}]}
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f"name=\"payload_json\"\r\nContent-Type: application/json\r\n\r\n"
        f"{json.dumps(payload_json)}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f"name=\"files[0]\"; filename=\"voice-message.ogg\"\r\n"
        f"Content-Type: audio/ogg\r\n\r\n").encode() + audio + \
        f"\r\n--{boundary}--\r\n".encode()
    try:
        msg = await asyncio.to_thread(
            _discord_post, mu_token, body,
            f"multipart/form-data; boundary={boundary}")
    except Exception as e:
        raise HTTPException(502, f"discord post failed: {type(e).__name__}")
    return {"ok": True, "message_id": msg["id"], "channel_id": _channel()}


# ---------- job queue: mu hears, vm brain processes ----------
# tacitus (admin bot) has no message-content intent, so rest reads of
# other people's voice messages come back with attachments stripped.
# mu has the intent and a gateway: mu enqueues the attachment url
# here, the vm poller claims jobs, replies through /reply above.

import threading
from pathlib import Path

_queue_lock = threading.Lock()
CLAIM_TTL_S = 600


def _queue_path() -> Path:
    return Path(os.environ.get(
        "BACALIMA_QUEUE", "/home/ubuntu/gigglebitch-data/bacalima-queue.json"))


def _queue_load() -> list:
    path = _queue_path()
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text())
    except Exception:
        return []


def _queue_save(jobs: list) -> None:
    path = _queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(jobs))
    tmp.replace(path)


class JobIn(BaseModel):
    message_id: str
    author_name: str = ""
    content: str = ""
    attachment_url: str
    filename: str = "voice-message.ogg"


class AckIn(BaseModel):
    message_id: str


@router.post("/jobs")
async def bacalima_job_add(payload: JobIn, request: Request):
    _check(request, rate=False)
    if not SNOWFLAKE.match(payload.message_id):
        raise HTTPException(400, "message_id must be a snowflake")
    if not payload.attachment_url.startswith("https://"):
        raise HTTPException(400, "attachment_url must be https")
    with _queue_lock:
        jobs = _queue_load()
        if any(j["message_id"] == payload.message_id for j in jobs):
            return {"ok": True, "queued": False, "reason": "duplicate"}
        if len(jobs) >= 100:
            raise HTTPException(429, "bacalima queue full")
        jobs.append({**payload.model_dump(), "queued_at": time.time(),
                     "claimed_at": None})
        _queue_save(jobs)
    return {"ok": True, "queued": True, "depth": len(jobs)}


@router.get("/jobs/next")
async def bacalima_job_next(request: Request):
    _check(request, rate=False)
    now = time.time()
    with _queue_lock:
        jobs = _queue_load()
        for job in jobs:
            if job.get("claimed_at") is None or \
                    now - job["claimed_at"] > CLAIM_TTL_S:
                job["claimed_at"] = now
                _queue_save(jobs)
                return {"ok": True, "job": job}
    return {"ok": True, "job": None}


@router.post("/jobs/ack")
async def bacalima_job_ack(payload: AckIn, request: Request):
    _check(request, rate=False)
    with _queue_lock:
        jobs = [j for j in _queue_load()
                if j["message_id"] != payload.message_id]
        _queue_save(jobs)
    return {"ok": True, "depth": len(jobs)}
