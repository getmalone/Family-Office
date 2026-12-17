"""
An in-process stand-in for the Anthropic Messages API, for offline agent tests.

It answers from a script and enforces the *prefix check* that models with
preserved thinking (Claude Sonnet 5.5 and later) run on every thinking block
sent back to them: a block is only valid behind the same ``system``, ``tools``
and earlier messages it was produced after. A request that breaks the rule gets
the same 400 the real API returns ("The block is bound to a different
conversation"), so a regression in how the agents replay history fails here
instead of on a user's laptop.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable

import anthropic

# The HTTP library the installed SDK is built on (httpx, or httpx2 from SDK 2.x).
httpx = importlib.import_module(anthropic.DefaultHttpxClient.__mro__[1].__module__.split(".")[0])

THINKING_TYPES = ("thinking", "redacted_thinking")
MISMATCH = "The block is bound to a different conversation"


def _without_thinking(content):
    if isinstance(content, str):
        return content
    return [b for b in content if b.get("type") not in THINKING_TYPES]


def _fingerprint(system, tools, messages, blocks_before) -> str:
    """Everything a thinking block's signature is tied to. Thinking blocks are
    not compared as content (the chain rule covers them)."""
    return json.dumps(
        [
            system,
            tools,
            [{"role": m["role"], "content": _without_thinking(m["content"])} for m in messages],
            _without_thinking(blocks_before),
        ],
        sort_keys=True,
    )


class FakeAnthropic:
    def __init__(self, script: Callable[[dict], list[dict]]):
        self._script = script
        self._issued: dict[str, tuple[str, str | None]] = {}
        self.requests: list[dict] = []
        self.statuses: list[int] = []

    # -- wiring -----------------------------------------------------------
    def client(self) -> anthropic.Anthropic:
        return anthropic.Anthropic(
            api_key="sk-test", max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(self._handle)),
        )

    def attach(self, llm):
        """Point a ChatAnthropic at this fake instead of the network."""
        llm.__dict__["_client"] = self.client()
        return llm

    # -- the API ----------------------------------------------------------
    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        error = self._prefix_check(body)
        if error:
            self.statuses.append(400)
            return httpx.Response(400, json={
                "type": "error",
                "error": {"type": "invalid_request_error", "message": error},
                "request_id": "req_test",
            })

        system, tools, messages = body.get("system"), body.get("tools"), body["messages"]
        previous = None
        for message in messages:
            if message["role"] == "assistant" and not isinstance(message["content"], str):
                for block in message["content"]:
                    if block.get("type") in THINKING_TYPES:
                        previous = block.get("signature")

        content = self._script(body)
        for block in content:
            if block.get("type") == "thinking":
                # Empty text, as with the default ``display: "omitted"``.
                block.setdefault("thinking", "")
                signature = f"sig_{len(self._issued) + 1}"
                block["signature"] = signature
                self._issued[signature] = (_fingerprint(system, tools, messages, []), previous)
                previous = signature

        self.statuses.append(200)
        return httpx.Response(200, json={
            "id": f"msg_{len(self.requests)}",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": content,
            "stop_reason": "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10},
        })

    def _prefix_check(self, body: dict) -> str | None:
        system, tools, messages = body.get("system"), body.get("tools"), body["messages"]
        previous_sent = None
        for i, message in enumerate(messages):
            if message["role"] != "assistant" or isinstance(message["content"], str):
                continue
            for j, block in enumerate(message["content"]):
                if block.get("type") not in THINKING_TYPES:
                    continue
                where = f"messages.{i}.content.{j}: Invalid `signature` in `thinking` block."
                issued = self._issued.get(block.get("signature"))
                if issued is None:
                    return where
                fingerprint, previous_issued = issued
                changed = fingerprint != _fingerprint(system, tools, messages[:i], message["content"][:j])
                gap = previous_sent is not None and previous_sent != previous_issued
                if changed or gap:
                    return (
                        f"{where} {MISMATCH}. Remove the block, or set "
                        '`thinking.block_binding.prefix_mismatch_behavior` to "drop_block".'
                    )
                previous_sent = block["signature"]
        return None


# -- helpers for assertions ------------------------------------------------
def thinking_signatures(request: dict) -> list[str]:
    return [
        block["signature"]
        for message in request["messages"]
        if message["role"] == "assistant" and not isinstance(message["content"], str)
        for block in message["content"]
        if block.get("type") in THINKING_TYPES
    ]


def tool_names(request: dict) -> set[str]:
    return {tool["name"] for tool in request.get("tools") or []}


def has_tool_result(request: dict, tool_use_id: str) -> bool:
    return any(
        block.get("type") == "tool_result" and block.get("tool_use_id") == tool_use_id
        for message in request["messages"]
        if not isinstance(message["content"], str)
        for block in message["content"]
    )
