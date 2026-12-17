"""
The AI assistant on models that think by default (Claude Sonnet 5.5 and later).

Regression tests for the 400 "The block is bound to a different conversation":
the supervisor hands one message history to agents that each have their own
system prompt and tools, and a signed thinking block is only valid behind the
prompt and tools it was produced with. Everything runs offline against
``FakeAnthropic``, which enforces the same rule the real API does.
"""

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from sqlalchemy.orm import sessionmaker

from app.agents.supervisor import build_supervisor
from app.agents.thinking import (
    LLM_MAX_TOKENS,
    chat_anthropic,
    message_text,
    scope_thinking,
    strip_thinking,
)
from tests.test_agents.fake_anthropic import (
    FakeAnthropic,
    has_tool_result,
    thinking_signatures,
    tool_names,
)

QUESTION = "How have my investments done over the last 3 months"
ANSWER = "Your portfolio is up over the quarter."


def _thinking(signature: str) -> dict:
    return {"type": "thinking", "thinking": "", "signature": signature}


def _is_supervisor(request: dict) -> bool:
    return any(name.startswith("transfer_to_") for name in tool_names(request))


def routed_question(request: dict) -> list[dict]:
    """Supervisor hands off to the portfolio agent, which calls one tool and
    answers; then the supervisor answers. Every reply starts with thinking."""
    if _is_supervisor(request):
        if len(request["messages"]) == 1:
            return [{"type": "thinking"},
                    {"type": "tool_use", "id": "toolu_handoff",
                     "name": "transfer_to_portfolio_agent", "input": {}}]
        return [{"type": "thinking"}, {"type": "text", "text": ANSWER}]
    if not has_tool_result(request, "toolu_summary"):
        return [{"type": "thinking"},
                {"type": "tool_use", "id": "toolu_summary",
                 "name": "get_portfolio_summary", "input": {}}]
    return [{"type": "thinking"}, {"type": "text", "text": "Summary ready."}]


def _llm(fake: FakeAnthropic):
    return fake.attach(chat_anthropic(model="claude-sonnet-5-5", api_key="sk-test"))


# ── The reported failure, end to end ─────────────────────────────────────────


def test_supervisor_handoff_survives_the_prefix_check(engine):
    fake = FakeAnthropic(routed_question)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    result = build_supervisor(factory, llm=_llm(fake)).invoke(
        {"messages": [{"role": "user", "content": QUESTION}]})

    # supervisor → portfolio agent (tool call) → portfolio agent → supervisor
    assert fake.statuses == [200, 200, 200, 200]
    assert message_text(result["messages"][-1].content) == ANSWER

    handoff, tool_loop, back = fake.requests[1], fake.requests[2], fake.requests[3]
    # The supervisor's thinking was written under the supervisor's prompt and
    # tools, so the portfolio agent must not send it.
    assert not _is_supervisor(handoff)
    assert thinking_signatures(handoff) == []
    # Inside its own tool loop the agent sends its thinking back, as the API asks.
    assert thinking_signatures(tool_loop) == ["sig_2"]
    # Back at the supervisor, the portfolio agent's thinking stays out.
    assert _is_supervisor(back)
    assert "sig_2" not in thinking_signatures(back) and "sig_3" not in thinking_signatures(back)


def test_the_fake_rejects_unscoped_history(engine):
    """The check has teeth: the pre-fix wiring (plain string prompts, so the
    whole history goes to every agent) gets the 400 users saw."""
    from langchain_anthropic import ChatAnthropic
    from langgraph.prebuilt import create_react_agent
    from langgraph_supervisor import create_supervisor

    from app.agents.tools.portfolio_tools import create_portfolio_tools

    fake = FakeAnthropic(routed_question)
    llm = fake.attach(ChatAnthropic(
        model="claude-sonnet-5-5", api_key="sk-test", max_tokens=LLM_MAX_TOKENS))
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    agent = create_react_agent(
        model=llm, tools=create_portfolio_tools(factory),
        name="portfolio_agent", prompt="You manage the portfolio.")
    graph = create_supervisor(agents=[agent], model=llm, prompt="You route requests.").compile()

    with pytest.raises(Exception, match="bound to a different conversation"):
        graph.invoke({"messages": [{"role": "user", "content": QUESTION}]})
    assert fake.statuses == [200, 400]


def test_rejected_thinking_is_retried_without_it():
    """Safety net: a thinking block the API refuses costs one retry, not the answer."""
    fake = FakeAnthropic(lambda request: [{"type": "thinking"}, {"type": "text", "text": "Done."}])
    llm = _llm(fake)
    first = llm.invoke([SystemMessage("You are the tax agent."), HumanMessage(QUESTION)])

    # The same turn replayed under another agent's system prompt, thinking and all.
    reply = llm.invoke([
        SystemMessage("You are the estate agent."),
        HumanMessage(QUESTION),
        first,
        HumanMessage("And year to date?"),
    ])

    assert message_text(reply.content) == "Done."
    assert fake.statuses == [200, 400, 200]
    assert thinking_signatures(fake.requests[1]) == ["sig_1"]
    assert thinking_signatures(fake.requests[2]) == []


def test_requests_leave_room_for_thinking():
    fake = FakeAnthropic(lambda request: [{"type": "text", "text": "Done."}])
    _llm(fake).invoke([HumanMessage(QUESTION)])
    assert fake.requests[0]["max_tokens"] == LLM_MAX_TOKENS


# ── The chat endpoints return text, not raw blocks ───────────────────────────


def test_invoke_endpoint_returns_plain_text(test_client, monkeypatch):
    from app.agents import supervisor

    fake = FakeAnthropic(routed_question)
    monkeypatch.setattr(supervisor, "_get_default_llm", lambda: _llm(fake))

    response = test_client.post("/agent/invoke", data={"message": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"response": ANSWER}


def test_portfolio_advice_skips_the_thinking_block(test_client, monkeypatch):
    import anthropic

    from app.config import settings

    fake = FakeAnthropic(lambda request: [{"type": "thinking"}, {"type": "text", "text": ANSWER}])
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-ant-test-key-1234")
    client = fake.client()
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: client)

    response = test_client.post(
        "/agent/portfolio-advice", data={"message": QUESTION, "context": "AUM 1"})

    assert response.json() == {"response": ANSWER}
    assert fake.requests[0]["max_tokens"] == LLM_MAX_TOKENS


# ── The scoping rule ─────────────────────────────────────────────────────────


def _ai(name: str, signature: str, *, tool_call: str | None = None, text: str = "") -> AIMessage:
    content: list[dict] = [_thinking(signature)]
    if text:
        content.append({"type": "text", "text": text})
    tool_calls = []
    if tool_call:
        content.append({"type": "tool_use", "id": tool_call, "name": "a_tool", "input": {}})
        tool_calls = [{"name": "a_tool", "args": {}, "id": tool_call}]
    return AIMessage(content=content, tool_calls=tool_calls, name=name)


def _kept(messages) -> list[str]:
    return [
        block["signature"]
        for message in messages if isinstance(message.content, list)
        for block in message.content if block.get("type") == "thinking"
    ]


def test_scope_keeps_only_the_agents_current_tool_loop():
    history = [
        HumanMessage(QUESTION),
        _ai("supervisor", "s1", tool_call="t1"),
        ToolMessage("Successfully transferred to portfolio_agent", tool_call_id="t1"),
        _ai("portfolio_agent", "p1", tool_call="t2"),
        ToolMessage("{}", tool_call_id="t2"),
        _ai("portfolio_agent", "p2", tool_call="t3"),
        ToolMessage("{}", tool_call_id="t3"),
    ]
    assert _kept(scope_thinking(history, "portfolio_agent")) == ["p1", "p2"]
    # The cut-off is the same at every step of the loop, so the prefix is stable.
    assert _kept(scope_thinking(history[:5], "portfolio_agent")) == ["p1"]
    assert _kept(scope_thinking(history[:3], "portfolio_agent")) == []


def test_scope_drops_thinking_from_an_earlier_visit():
    """A second visit to the same agent must not replay thinking from the first:
    that visit's tool steps are no longer in the history, so the prefix differs."""
    history = [
        HumanMessage(QUESTION),
        _ai("supervisor", "s1", tool_call="t1"),
        ToolMessage("transferred", tool_call_id="t1"),
        _ai("portfolio_agent", "p9", text="Summary ready."),
        _ai("portfolio_agent", "back", tool_call="t2"),
        ToolMessage("transferred back", tool_call_id="t2"),
        _ai("supervisor", "s2", tool_call="t3"),
        ToolMessage("transferred", tool_call_id="t3"),
    ]
    assert _kept(scope_thinking(history, "portfolio_agent")) == []
    assert _kept(scope_thinking(history[:6], "supervisor")) == []


def test_strip_thinking_keeps_everything_else():
    message = _ai("supervisor", "s1", tool_call="t1", text="Routing.")
    stripped = strip_thinking(message)

    assert [block["type"] for block in stripped.content] == ["text", "tool_use"]
    assert stripped.tool_calls == message.tool_calls and stripped.name == "supervisor"
    assert _kept([message]) == ["s1"]                      # the original is untouched
    plain = AIMessage("No blocks here.")
    assert strip_thinking(plain) is plain


def test_message_text_reads_strings_and_blocks():
    assert message_text("Up 4%.") == "Up 4%."
    assert message_text([_thinking("s1"), {"type": "text", "text": "Up 4%."}]) == "Up 4%."
    assert message_text([_thinking("s1"), {"type": "tool_use", "id": "t", "name": "n", "input": {}}]) == ""
    assert message_text(None) == ""
