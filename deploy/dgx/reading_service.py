"""Reading service: runs jyotish_agent.py for one birth and streams what it prints.

It runs on the machine that serves the model (the DGX), listens on localhost only and is reached
from the Cloudflare Worker through the Cloudflare Tunnel. The agent script is run unchanged; this
file only validates the request, starts the script and forwards its output as Server-Sent Events:

    event: chunk   data: "<text>"      (JSON string; the next piece of the script's output)
    event: done    data: {}
    event: error   data: {"code": "...", "message": "..."}
    : keep-alive                        (comment, sent while the model is thinking)

Run:  uvicorn reading_service:app --host 127.0.0.1 --port 8090
Settings (environment variables, all optional): see the constants below.
"""
from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

AGENT_SCRIPT = Path(os.environ.get(
    "KUNDLI_AGENT_SCRIPT", str(Path.home() / "dataset/astrology/kundli/jyotish_agent.py")))
AGENT_PYTHON = os.environ.get("KUNDLI_AGENT_PYTHON", sys.executable)
MODEL_API = os.environ.get("KUNDLI_MODEL_API", "http://localhost:8001/v1").rstrip("/")
MODEL_NAME = os.environ.get("KUNDLI_MODEL_NAME", "astro")
CACHE_DIR = Path(os.environ.get("KUNDLI_READING_CACHE", str(Path.home() / ".cache/kundli-reading")))
MAX_CONCURRENT = int(os.environ.get("KUNDLI_READING_MAX_CONCURRENT", "2"))
TIMEOUT_S = float(os.environ.get("KUNDLI_READING_TIMEOUT", "600"))
HEARTBEAT_S = float(os.environ.get("KUNDLI_READING_HEARTBEAT", "15"))
CACHE_DAYS = 2

_TZ_OFFSET = re.compile(r"^[+-](?:[01]\d|2[0-3]):[0-5]\d$")
_TZ_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,2}$")
_TIME = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$")


class ReadingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: date
    time: str = Field(max_length=8)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    tz: str = Field(max_length=64)
    place: str = Field(default="", max_length=100)

    @field_validator("time")
    @classmethod
    def _time(cls, v: str) -> str:
        if not _TIME.match(v):
            raise ValueError("time must be HH:MM or HH:MM:SS (24-hour)")
        return v

    @field_validator("tz")
    @classmethod
    def _tz(cls, v: str) -> str:
        if not (_TZ_OFFSET.match(v) or _TZ_NAME.match(v)):
            raise ValueError("tz must be an offset such as +05:30 or an IANA name")
        return v

    @field_validator("place")
    @classmethod
    def _place(cls, v: str) -> str:
        # Shown in the heading only. Keep printable text on one line.
        spaced = "".join(" " if ch.isspace() else ch for ch in v)
        return " ".join("".join(ch for ch in spaced if ch.isprintable()).split())

    def argv(self) -> list[str]:
        """Arguments for the agent. Every value is attached with '=' so that a negative
        longitude or offset is never read as an option. No shell is involved."""
        args = [f"--date={self.date.isoformat()}", f"--time={self.time}", f"--lat={self.lat!r}",
                f"--lon={self.lon!r}", f"--tz={self.tz}", f"--api={MODEL_API}", f"--model={MODEL_NAME}",
                "--no-chat"]
        if self.place:
            args.append(f"--place={self.place}")
        return args


def sse(event: str, data: object) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def model_is_up() -> bool:
    try:
        with urllib.request.urlopen(f"{MODEL_API}/models", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def cache_path(req: ReadingRequest, today: date | None = None) -> Path:
    """One file per birth, per day (the current dasha line depends on today's date) and per
    version of the agent script."""
    today = today or datetime.now(timezone.utc).date()
    try:
        stamp = AGENT_SCRIPT.stat().st_mtime_ns
    except OSError:
        stamp = 0
    key = json.dumps([req.model_dump(mode="json"), today.isoformat(), stamp, MODEL_NAME], sort_keys=True)
    return CACHE_DIR / (hashlib.sha256(key.encode()).hexdigest() + ".txt")


def cache_store(path: Path, text: str) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
        cutoff = time.time() - CACHE_DAYS * 86400
        for old in CACHE_DIR.glob("*.txt"):
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    except OSError:
        pass  # the cache is only a convenience


def last_line(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1][:300] if lines else ""


class Slots:
    """How many readings run at once. Plain counter: everything runs on one event loop."""

    def __init__(self, limit: int) -> None:
        self.limit, self.used = limit, 0

    def take(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True

    def give(self) -> None:
        self.used = max(0, self.used - 1)


slots = Slots(MAX_CONCURRENT)


async def run_agent(req: ReadingRequest, path: Path) -> AsyncIterator[bytes]:
    """Start the agent and yield its output as it is printed. Always frees the slot and
    stops the script, also when the visitor goes away mid-reading."""
    proc = stderr_task = None
    try:
        proc = await asyncio.create_subprocess_exec(
            AGENT_PYTHON, "-u", str(AGENT_SCRIPT), *req.argv(),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=str(AGENT_SCRIPT.parent),
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
        )
        assert proc.stdout and proc.stderr
        stderr_task = asyncio.ensure_future(proc.stderr.read())
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        deadline = time.monotonic() + TIMEOUT_S
        whole: list[str] = []
        read = asyncio.ensure_future(proc.stdout.read(4096))
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    yield sse("error", {"code": "timeout", "message": "The reading took too long and was stopped."})
                    return
                done, _ = await asyncio.wait({read}, timeout=min(HEARTBEAT_S, left))
                if not done:
                    yield b": keep-alive\n\n"
                    continue
                data = read.result()
                if not data:
                    break
                text = decoder.decode(data)
                if text:
                    whole.append(text)
                    yield sse("chunk", text)
                read = asyncio.ensure_future(proc.stdout.read(4096))
        finally:
            read.cancel()
        tail = decoder.decode(b"", final=True)
        if tail:
            whole.append(tail)
            yield sse("chunk", tail)
        code = await proc.wait()
        stderr = (await stderr_task).decode("utf-8", "replace")
        if code == 0:
            cache_store(path, "".join(whole))
            yield sse("done", {})
        else:
            yield sse("error", {"code": "agent_failed",
                                "message": last_line(stderr) or f"The reading stopped (exit {code})."})
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()
        if stderr_task:
            stderr_task.cancel()
        slots.give()


async def replay(text: str) -> AsyncIterator[bytes]:
    yield sse("chunk", text)
    yield sse("done", {})


app = FastAPI(title="Kundli reading service", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health() -> dict[str, object]:
    up = await asyncio.to_thread(model_is_up)
    return {"status": "ok" if up else "model_down", "model": MODEL_NAME, "running": slots.used,
            "script": AGENT_SCRIPT.is_file()}


@app.post("/reading")
async def reading(req: ReadingRequest) -> StreamingResponse:
    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    path = cache_path(req)
    if path.is_file():
        return StreamingResponse(replay(path.read_text(encoding="utf-8")), media_type="text/event-stream",
                                 headers=headers)
    if not AGENT_SCRIPT.is_file():
        raise HTTPException(503, {"code": "not_configured", "message": "The reading script is not installed."})
    if not await asyncio.to_thread(model_is_up):
        raise HTTPException(503, {"code": "model_down", "message": "The model is not running."})
    if not slots.take():
        raise HTTPException(429, {"code": "busy", "message": "Other readings are running. Try again in a few minutes."})
    return StreamingResponse(run_agent(req, path), media_type="text/event-stream", headers=headers)
