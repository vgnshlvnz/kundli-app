"""Tests for the reading service, with a small fake script in place of jyotish_agent.py."""
from __future__ import annotations

import importlib.util
import json
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVICE = Path(__file__).resolve().parents[1] / "reading_service.py"
BIRTH = {"date": "1992-03-11", "time": "06:14:00", "lat": 3.139, "lon": 101.6869, "tz": "+08:00",
         "place": "Kuala Lumpur, Malaysia"}

FAKE = """
    import sys, time
    args = sys.argv[1:]
    mode = next((a.split("=", 1)[1] for a in args if a.startswith("--place=")), "")
    print("ARGS " + " ".join(args))
    print("┌──┐ chart")
    if mode == "fail":
        sys.exit("cannot reach the model")
    if mode == "slow":
        time.sleep(30)
    print("reading text")
"""


@pytest.fixture
def svc(tmp_path, monkeypatch):
    script = tmp_path / "agent.py"
    script.write_text(textwrap.dedent(FAKE), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("reading_service_under_test", SERVICE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "AGENT_SCRIPT", script)
    monkeypatch.setattr(module, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(module, "model_is_up", lambda: True)
    monkeypatch.setattr(module, "slots", module.Slots(2))
    return module


def events(text: str) -> list[tuple[str, object]]:
    out = []
    for block in text.split("\n\n"):
        lines = [ln for ln in block.split("\n") if ln and not ln.startswith(":")]
        if not lines:
            continue
        name = next(ln[7:] for ln in lines if ln.startswith("event: "))
        data = json.loads(next(ln[6:] for ln in lines if ln.startswith("data: ")))
        out.append((name, data))
    return out


def body_text(evts) -> str:
    return "".join(d for n, d in evts if n == "chunk")


def test_streams_the_script_output_and_passes_the_birth(svc):
    r = TestClient(svc.app).post("/reading", json=BIRTH)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    evts = events(r.text)
    text = body_text(evts)
    assert evts[-1] == ("done", {})
    assert "┌──┐ chart" in text and "reading text" in text
    for arg in ("--date=1992-03-11", "--time=06:14:00", "--lat=3.139", "--lon=101.6869", "--tz=+08:00",
                "--no-chat", "--model=astro", "--place=Kuala Lumpur, Malaysia"):
        assert arg in text, arg
    assert svc.slots.used == 0


def test_negative_values_are_not_read_as_options(svc):
    r = TestClient(svc.app).post("/reading", json={**BIRTH, "lon": -74.0, "tz": "-05:00", "place": "--no-model"})
    text = body_text(events(r.text))
    assert "--lon=-74.0" in text and "--tz=-05:00" in text and "--place=--no-model" in text


def test_second_request_is_served_from_the_cache(svc, monkeypatch):
    client = TestClient(svc.app)
    first = body_text(events(client.post("/reading", json=BIRTH).text))
    monkeypatch.setattr(svc, "AGENT_PYTHON", "/nonexistent/python")  # would fail if it ran again
    monkeypatch.setattr(svc, "model_is_up", lambda: False)
    again = events(client.post("/reading", json=BIRTH).text)
    assert body_text(again) == first and again[-1] == ("done", {})


def test_failing_script_reports_its_last_message_and_is_not_cached(svc):
    client = TestClient(svc.app)
    evts = events(client.post("/reading", json={**BIRTH, "place": "fail"}).text)
    assert evts[-1] == ("error", {"code": "agent_failed", "message": "cannot reach the model"})
    assert not list((svc.CACHE_DIR).glob("*.txt")) and svc.slots.used == 0


def test_timeout_stops_the_script(svc, monkeypatch):
    monkeypatch.setattr(svc, "TIMEOUT_S", 0.6)
    monkeypatch.setattr(svc, "HEARTBEAT_S", 0.2)
    r = TestClient(svc.app).post("/reading", json={**BIRTH, "place": "slow"})
    assert ": keep-alive" in r.text
    assert events(r.text)[-1][1]["code"] == "timeout"
    assert svc.slots.used == 0


def test_busy_model_down_and_missing_script(svc, monkeypatch, tmp_path):
    client = TestClient(svc.app)
    monkeypatch.setattr(svc, "slots", svc.Slots(0))
    r = client.post("/reading", json=BIRTH)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "busy"
    monkeypatch.setattr(svc, "slots", svc.Slots(2))
    monkeypatch.setattr(svc, "model_is_up", lambda: False)
    r = client.post("/reading", json=BIRTH)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "model_down"
    monkeypatch.setattr(svc, "AGENT_SCRIPT", tmp_path / "missing.py")
    r = client.post("/reading", json=BIRTH)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "not_configured"


@pytest.mark.parametrize("bad", [
    {"date": "11-03-1992"}, {"time": "6:14am"}, {"time": "25:00"}, {"lat": 91}, {"lon": -181},
    {"tz": "+8"}, {"tz": "Asia/Kuala Lumpur; rm -rf /"}, {"tz": "--no-model"}, {"place": "x" * 101}, {"extra": 1},
])
def test_bad_input_is_rejected(svc, bad):
    assert TestClient(svc.app).post("/reading", json={**BIRTH, **bad}).status_code == 422


def test_place_is_flattened_to_one_printable_line(svc):
    req = svc.ReadingRequest(**{**BIRTH, "place": "Kuala\nLumpur\x00,  Malaysia"})
    assert req.place == "Kuala Lumpur, Malaysia"


def test_health(svc):
    assert TestClient(svc.app).get("/health").json() == {"status": "ok", "model": "astro", "running": 0, "script": True}
