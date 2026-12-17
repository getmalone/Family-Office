"""
Keep the agents' requests valid on models with preserved thinking.

Claude Sonnet 5.5 and later think by default and sign every thinking block. A
signed block is only accepted back behind the exact ``system`` prompt, ``tools``
and earlier messages it was produced after; anything else is a 400 ("The block
is bound to a different conversation").

The supervisor graph breaks that rule by design: one message history travels
between agents that each have their own system prompt and tools. So before a
model call, an agent keeps thinking only where it is still valid (its own
current tool loop, where the API wants it back) and leaves out the rest, which
the API allows. See
https://platform.claude.com/docs/en/build-with-claude/preserved-thinking
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage

logger = logging.getLogger(__name__)

# Anthropic's block types, plus LangChain's provider-neutral name for the same thing.
THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking", "reasoning"})

# The API's wording for a failed prefix check. Anthropic documents this phrase as
# the one stable part of the message to match on.
PREFIX_MISMATCH = "The block is bound to a different conversation"

# Thinking counts toward max_tokens, and the library's fallback for a model it
# doesn't know yet is 4096, which thinking alone can use up.
LLM_MAX_TOKENS = 16000


def _is_thinking(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") in THINKING_BLOCK_TYPES


def message_text(content: Any) -> str:
    """The plain text of a message's content, whether it is a string or a list of
    blocks (text mixed with thinking and tool calls)."""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text") or "")
        elif getattr(block, "type", None) == "text":  # Anthropic SDK block object
            parts.append(getattr(block, "text", "") or "")
    return "".join(parts).strip()


def strip_thinking(message: BaseMessage) -> BaseMessage:
    """``message`` without its thinking blocks (the same object if it has none)."""
    content = message.content
    if not isinstance(message, AIMessage) or not isinstance(content, list):
        return message
    kept = [block for block in content if not _is_thinking(block)]
    if len(kept) == len(content):
        return message
    return message.model_copy(update={"content": kept})


def scope_thinking(messages: Sequence[BaseMessage], agent_name: str) -> list[BaseMessage]:
    """The history as ``agent_name`` should send it.

    Thinking is kept only in the unbroken run of this agent's own turns at the
    end of the history, i.e. the tool loop it is in the middle of. Everything
    earlier was written under another agent's prompt and tools, or in an earlier
    visit whose intermediate steps are no longer in the history, so its thinking
    is left out. The cut-off does not move while the loop runs, so every request
    in the loop sends the same prefix.
    """
    start = len(messages)
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, ToolMessage):
            continue
        if isinstance(message, AIMessage) and message.name == agent_name:
            start = index
            continue
        break
    return [m if i >= start else strip_thinking(m) for i, m in enumerate(messages)]


def scoped_prompt(system_prompt: str, agent_name: str) -> Callable[[Any], list[BaseMessage]]:
    """A ``prompt`` for ``create_react_agent`` / ``create_supervisor``: the fixed
    system prompt, then the history with thinking scoped to ``agent_name``."""
    system_message = SystemMessage(content=system_prompt)

    def prompt(state: Any) -> list[BaseMessage]:
        messages = state["messages"] if isinstance(state, dict) else state.messages
        return [system_message, *scope_thinking(messages, agent_name)]

    return prompt


def is_prefix_mismatch(error: BaseException) -> bool:
    return PREFIX_MISMATCH in str(error)


@lru_cache(maxsize=1)
def _chat_anthropic_class():
    from langchain_anthropic import ChatAnthropic

    class PrefixSafeChatAnthropic(ChatAnthropic):
        """ChatAnthropic with a safety net: if the API still rejects a replayed
        thinking block, send the request once more without any thinking instead
        of failing the user's question."""

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            try:
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
            except Exception as error:
                if not is_prefix_mismatch(error):
                    raise
                logger.warning("Thinking block rejected; retrying without thinking: %s", error)
                return super()._generate(
                    [strip_thinking(m) for m in messages],
                    stop=stop, run_manager=run_manager, **kwargs,
                )

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            try:
                return await super()._agenerate(
                    messages, stop=stop, run_manager=run_manager, **kwargs)
            except Exception as error:
                if not is_prefix_mismatch(error):
                    raise
                logger.warning("Thinking block rejected; retrying without thinking: %s", error)
                return await super()._agenerate(
                    [strip_thinking(m) for m in messages],
                    stop=stop, run_manager=run_manager, **kwargs,
                )

    return PrefixSafeChatAnthropic


def chat_anthropic(**kwargs: Any):
    """Build the Anthropic chat model the agents use."""
    kwargs.setdefault("max_tokens", LLM_MAX_TOKENS)
    return _chat_anthropic_class()(**kwargs)
