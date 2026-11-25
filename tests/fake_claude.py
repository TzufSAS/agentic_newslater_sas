"""A fake Anthropic client for tests: no network, canned or computed responses."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Block:
    type: str
    text: str = ""
    thinking: str = ""


@dataclass
class Usage:
    input_tokens: int = 1000
    output_tokens: int = 500
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None


@dataclass
class StopDetails:
    category: str | None = None
    explanation: str | None = None


@dataclass
class Resp:
    content: list[Block]
    stop_reason: str = "end_turn"
    usage: Usage = field(default_factory=Usage)
    _request_id: str = "req_test"
    stop_details: StopDetails | None = None


def text_resp(payload: Any, **kw) -> Resp:
    """A response whose text block is ``payload`` (dumped to JSON unless already a str),
    preceded by an (empty) thinking block like real adaptive-thinking responses."""
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return Resp(content=[Block("thinking"), Block("text", text=text)], **kw)


def request_items(kwargs: dict) -> list[dict]:
    """The item payloads sent in a request (decoded from the <items> block)."""
    user = kwargs["messages"][0]["content"]
    m = re.search(r"<items>\n(.*)\n</items>", user, re.S)
    assert m, "no <items> block"
    return json.loads(m.group(1))


def request_topics(kwargs: dict) -> dict:
    """The taxonomy sent in a shared-scoring request (decoded from the <topics> block)."""
    user = kwargs["messages"][0]["content"]
    m = re.search(r"<topics>\n(.*?)\n</topics>", user, re.S)
    assert m, "no <topics> block"
    return json.loads(m.group(1))


def topic_scored(
    score_fn: Callable[[dict], dict[str, int]],
    group: str | Callable[[dict], str] = "ai-agents",
    language: str = "en",
    **kw,
) -> Callable[[dict], Resp]:
    """Responder for the shared "describe & score" call: answers every item of the request with
    sub-topic scores from ``score_fn(item_payload)`` ({sub-topic id: 1..3}, {} for none) and
    ``group`` (an id, or a callable(item_payload) -> id) and the item ``language`` code."""

    def respond(kwargs: dict) -> Resp:
        results = [
            {
                "id": it["id"],
                "description": f"About {it['title']}.",
                "description_he": f"על {it['title']}.",
                "language": language,
                "scores": [{"topic": t, "score": s} for t, s in score_fn(it).items()],
                "group": group(it) if callable(group) else group,
                "reason": f"Why {it['title']}",
                "reason_he": f"למה {it['title']}",
            }
            for it in request_items(kwargs)
        ]
        return text_resp({"results": results}, **kw)

    return respond


class FakeClient:
    """``client.messages.create(**kw)``: each call goes to the next responder (the last one
    repeats). A responder is a Resp, an Exception (raised), or a callable(kwargs) -> Resp."""

    def __init__(self, *responders):
        self.responders = list(responders)
        self.calls: list[dict] = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        r = self.responders.pop(0) if len(self.responders) > 1 else self.responders[0]
        if callable(r) and not isinstance(r, type):
            r = r(kwargs)
        if isinstance(r, BaseException):
            raise r
        return r
