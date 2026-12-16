"""NightWatch-0.8B (`--decider nightwatch`): a local System One server that reads the frames.

Same contract as Nemotron (tests/test_nemotron_decider.py): the same answer shape, bad output fails
closed, no key is sent, nothing leaks. What differs: the frames go to the server, newest four, as data URLs.
Every request goes to a MockTransport; the frames are synthetic bytes.
"""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest

from freefall.config import Config
from freefall.decide import get_decider
from freefall.decide.base import MalformedDecision, Question
from freefall.decide.nemotron import NemotronDecider
from freefall.decide.nightwatch import MODEL, NightWatchDecider
from freefall.safety import egress
from freefall.types import Frame

QUESTIONS = [
    Question("done", "predicate", "Open?"),
    Question("target", "choice", "Which?", ["a", "b"]),
    Question("risk", "score", "Risk?", levels=3),
]
GOOD = {
    "answers": {
        "done": {"type": "noul", "noul": 0.9},
        "target": {"type": "choice", "choice": "b", "probabilities": {"a": 0.2, "b": 0.8}},
        "risk": {"type": "score", "score": 0.4, "probabilities": {"0": 0.7, "1": 0.2, "2": 0.1}},
    }
}


def frame(i: int) -> Frame:
    return Frame(jpeg=f"jpeg-{i}".encode(), width=1280, height=720, t=float(i), seq=i)


@contextmanager
def server(reply, seen=None):
    """A NightWatch server that only exists in this process."""

    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return reply(request) if callable(reply) else reply

    c = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    with (
        patch("freefall.decide.nightwatch.client", return_value=c),
        patch("freefall.decide.nemotron.client", return_value=c),
    ):
        yield


def ok(body) -> httpx.Response:
    return httpx.Response(200, json=body)


def test_answers_have_the_same_shape_as_nemotron():
    with server(ok(GOOD)):
        nw = asyncio.run(NightWatchDecider().decide(QUESTIONS, text="hi"))
    with server(ok(GOOD)):
        nemo = asyncio.run(NemotronDecider().decide(QUESTIONS, text="hi"))

    def shape(rows):
        return [{k: v for k, v in vars(a).items() if k not in ("backend", "latency_ms")} for a in rows]

    assert shape(nw) == shape(nemo)
    assert nw[0].probability == 0.9 and nw[1].choice == "b" and nw[2].score == 0.4
    assert {a.backend for a in nw} == {f"nightwatch:{MODEL}"}


def test_the_newest_four_frames_are_sent_oldest_first_and_no_key():
    seen: list[httpx.Request] = []
    with server(ok({"answers": {"done": {"type": "noul", "noul": 0.1}}}), seen):
        asyncio.run(NightWatchDecider().decide([QUESTIONS[0]], text="t", images=[frame(i) for i in range(6)]))
    request = seen[0]
    assert request.url.path == "/v1/systemone"
    assert "authorization" not in request.headers
    body = json.loads(request.content)
    assert body["images"] == [
        "data:image/jpeg;base64," + base64.b64encode(f"jpeg-{i}".encode()).decode() for i in (2, 3, 4, 5)
    ]
    assert body["questions"] == {"done": {"instructions": "Open?", "type": "noul"}}
    assert body["state"] == {"text": "t", "context": {}}


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500, text="internal error"),
        httpx.Response(422, json={"detail": {"invalid_questions": {"done": "bad"}}}),
        httpx.Response(200, content=b""),
        ok({"answers": {}}),
        ok({"answers": {"done": {"type": "noul"}}}),
        ok({"answers": {"done": {"type": "noul", "noul": 1.5}}}),
    ],
    ids=["HTTP 500", "HTTP 422", "empty body", "no answers", "noul without a value", "out of range"],
)
def test_bad_output_raises_malformed_decision_without_the_body_or_url(reply):
    with server(reply), pytest.raises(MalformedDecision) as err:
        asyncio.run(NightWatchDecider(base_url="http://127.0.0.1:18005/v1").decide([QUESTIONS[0]], images=[frame(0)]))
    assert "18005" not in str(err.value) and "internal error" not in str(err.value)


def test_registry_and_configured_address(monkeypatch):
    monkeypatch.setenv("FREEFALL_NIGHTWATCH_BASE_URL", "http://127.0.0.1:8790/v1")
    d = get_decider("nightwatch", Config())
    assert isinstance(d, NightWatchDecider) and d.base_url == "http://127.0.0.1:8790/v1" and d.model == MODEL


def test_egress_local_by_default_and_refused_off_this_computer():
    cfg = Config(provider="fake:demo", decider="local")
    assert egress.check("decider", "nightwatch", cfg) == "nightwatch"
    cfg.base_urls["nightwatch"] = "https://watch.example.com/v1"
    with pytest.raises(ValueError, match="not allowed"):
        egress.check("decider", "nightwatch", cfg)
