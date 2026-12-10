"""History building for the custom function-calling strategy.

The platform's built-in memory is deliberately not used: this module owns the
window (counted in turns), the token budget and the shape of the replay.
Entries are plain dicts so they survive JSON round-trips in ``session.storage``:

    {"role": "user", "content": "..."}
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_1", "function": {"name": "search", "arguments": "{}"}}]}
    {"role": "tool", "tool_call_id": "call_1", "name": "search", "content": "..."}
"""

from __future__ import annotations

import json
import math
from typing import Any

from dify_plugin.entities.model.message import (
    AssistantPromptMessage,
    SystemPromptMessage,
    ToolPromptMessage,
    UserPromptMessage,
)

KEY_PREFIX = "agent_transcript"

KEEP_TURNS_FACTOR = 3
KEEP_CHARS_FACTOR = 5
KEEP_TURNS_CAP = 100
KEEP_CHARS_CAP = 1_666_666
KEEP_TURNS_HYSTERESIS = 1.5

# 字符滞回随目标增大而收紧：默认目标 320,000 → 1.5x，最大目标
# 1,666,666 → 1.1x，中间用余弦平滑。
_CHAR_HYSTERESIS_LO = 1.1
_CHAR_HYSTERESIS_HI = 1.5
_CHAR_TARGET_AT_HI_HYSTERESIS = 320_000
_CHAR_TARGET_AT_LO_HYSTERESIS = KEEP_CHARS_CAP


def _char_hysteresis(keep_chars: int) -> float:
    """Hysteresis factor for a character target (1.5x down to 1.1x)."""
    if keep_chars <= _CHAR_TARGET_AT_HI_HYSTERESIS:
        return _CHAR_HYSTERESIS_HI
    if keep_chars >= _CHAR_TARGET_AT_LO_HYSTERESIS:
        return _CHAR_HYSTERESIS_LO

    span = _CHAR_TARGET_AT_LO_HYSTERESIS - _CHAR_TARGET_AT_HI_HYSTERESIS
    t = (keep_chars - _CHAR_TARGET_AT_HI_HYSTERESIS) / span
    return _CHAR_HYSTERESIS_LO + (
        _CHAR_HYSTERESIS_HI - _CHAR_HYSTERESIS_LO
    ) * (1 + math.cos(math.pi * t)) / 2


def _char_trim_trigger(keep_chars: int) -> int:
    """First character count that triggers a trim; the value itself does not."""
    return math.floor(keep_chars * _char_hysteresis(keep_chars))


def _message_chars(message: dict[str, Any]) -> int:
    total = len(str(message.get("content") or ""))
    for call in message.get("tool_calls") or []:
        arguments = (call.get("function") or {}).get("arguments") or ""
        total += len(str(arguments))
    return total


def _transcript_chars(messages: list[dict[str, Any]]) -> int:
    """Storage budget: content plus tool-call arguments, not JSON overhead."""
    return sum(_message_chars(message) for message in messages)


def _trim_for_storage(
    messages: list[dict[str, Any]],
    keep_turns: int,
    keep_chars: int,
) -> list[dict[str, Any]]:
    positions = _user_positions(messages)
    trim_trigger = _char_trim_trigger(keep_chars)

    # Hysteresis: leave the history alone until it clearly outgrows either
    # target, so lowering the window does not wipe history on the next turn.
    # Turn hysteresis is fixed at 1.5x; the character factor shrinks from
    # 1.5x to 1.1x as the target grows.
    if (
        len(positions) <= keep_turns * KEEP_TURNS_HYSTERESIS
        and _transcript_chars(messages) <= trim_trigger
    ):
        return messages

    while positions and (
        len(positions) > keep_turns or _transcript_chars(messages) > keep_chars
    ):
        if len(positions) <= 1:
            break
        messages = messages[positions[1]:]
        positions = _user_positions(messages)

    return messages

# 中文约 1 字 1 token，英文约 3.5 字符 1 token，取 0.6 作折中系数。
_TOKENS_PER_CHAR = 0.6


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Rough token estimate; good enough to bound the history block."""
    total = 0
    for message in messages:
        content = message.get("content") or ""
        if isinstance(content, str):
            total += int(len(content) * _TOKENS_PER_CHAR) + 4
        for call in message.get("tool_calls") or []:
            arguments = (call.get("function") or {}).get("arguments") or ""
            total += int(len(str(arguments)) * _TOKENS_PER_CHAR) + 8
    return total


def _user_positions(messages: list[dict[str, Any]]) -> list[int]:
    return [
        index for index, message in enumerate(messages) if message.get("role") == "user"
    ]


def trim_turns(messages: list[dict[str, Any]], turns: int) -> list[dict[str, Any]]:
    """Keep the newest ``turns`` turns, counted from ``user`` boundaries."""
    if turns <= 0:
        return []
    positions = _user_positions(messages)
    if len(positions) <= turns:
        return messages
    return messages[positions[-turns]:]


def trim_budget(
    messages: list[dict[str, Any]], max_tokens: int
) -> list[dict[str, Any]]:
    """Drop whole turns from the oldest side until the budget fits."""
    while messages and estimate_tokens(messages) > max_tokens:
        positions = _user_positions(messages)
        if len(positions) <= 1:
            break
        messages = messages[positions[1]:]
    return messages


def ensure_user_first(
    messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Some providers reject a history that starts with an assistant message."""
    for index, message in enumerate(messages):
        if message.get("role") == "user":
            return messages[index:]
    return []


def to_prompt_messages(messages: list[dict[str, Any]]) -> list[Any]:
    prompt_messages: list[Any] = []
    for message in messages:
        role = (message.get("role") or "").lower()
        content = message.get("content") or ""

        if role == "user":
            prompt_messages.append(UserPromptMessage(content=content))
        elif role == "assistant":
            calls = message.get("tool_calls") or []
            if not calls:
                prompt_messages.append(AssistantPromptMessage(content=content))
                continue
            tool_calls = [
                AssistantPromptMessage.ToolCall(
                    id=call.get("id") or f"call_{index}",
                    type="function",
                    function=AssistantPromptMessage.ToolCall.ToolCallFunction(
                        name=(call.get("function") or {}).get("name") or "tool",
                        arguments=(call.get("function") or {}).get("arguments") or "{}",
                    ),
                )
                for index, call in enumerate(calls)
            ]
            prompt_messages.append(
                AssistantPromptMessage(content=content, tool_calls=tool_calls)
            )
        elif role == "tool":
            prompt_messages.append(
                ToolPromptMessage(
                    content=content,
                    tool_call_id=message.get("tool_call_id") or "",
                    name=message.get("name") or "tool",
                )
            )
    return prompt_messages


def build_history(
    *,
    system_message: SystemPromptMessage,
    messages: list[dict[str, Any]],
    mode: str,
    turns: int,
    max_tokens: int,
) -> list[Any]:
    """Assemble the leading messages (system + replayed history)."""
    if mode == "off":
        return [system_message]

    if mode != "full":
        # text 模式：只留纯文本问答。带 tool_calls 的 assistant 必须一起丢掉，
        # 否则会留下没有 tool 结果应答的孤儿调用，provider 直接报错。
        messages = [
            m
            for m in messages
            if m.get("role") == "user"
            or (m.get("role") == "assistant" and not m.get("tool_calls"))
        ]

    messages = trim_turns(messages, turns)
    messages = trim_budget(messages, max_tokens)
    messages = ensure_user_first(messages)

    return [system_message, *to_prompt_messages(messages)]


def _storage_limits(history_turns: int, max_history_tokens: int) -> tuple[int, int]:
    keep_turns = min(max(history_turns * KEEP_TURNS_FACTOR, 30), KEEP_TURNS_CAP)
    # 3x the replay token budget at ~0.6 tokens/char = 5x characters.
    keep_chars = min(
        max(max_history_tokens * KEEP_CHARS_FACTOR, 20_000), KEEP_CHARS_CAP
    )
    return keep_turns, keep_chars


class TranscriptStore:
    """Per-conversation transcript in the plugin's persistent key-value store."""

    def __init__(self, storage: Any, conversation_id: str) -> None:
        self._storage = storage
        self._key = f"{KEY_PREFIX}:{conversation_id}"

    def load(self) -> list[dict[str, Any]]:
        if self._storage is None:
            return []
        try:
            raw = self._storage.get(self._key)
        except Exception:
            return []
        if not raw:
            return []
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return []
        return data if isinstance(data, list) else []

    def save(
        self,
        messages: list[dict[str, Any]],
        *,
        history_turns: int = 10,
        max_history_tokens: int = 64000,
    ) -> None:
        """Persist the complete transcript, bounded by the configured window.

        Message content and tool-call arguments are stored intact; only whole
        old turns are dropped. Storage keeps a multiple of the replay window so
        a later increase still has material to work with.
        """
        if self._storage is None:
            return

        keep_turns, keep_chars = _storage_limits(history_turns, max_history_tokens)
        messages = _trim_for_storage(messages, keep_turns, keep_chars)

        try:
            self._storage.set(
                self._key, json.dumps(messages, ensure_ascii=False).encode("utf-8")
            )
        except Exception:
            # Storage quota exhausted or backend error: keep the run alive, but
            # never fail silently in the logs.
            import logging

            logging.getLogger(__name__).warning(
                "failed to persist transcript for conversation %s",
                self._key.split(":", 1)[-1],
                exc_info=True,
            )

    def clear(self) -> None:
        if self._storage is None:
            return
        try:
            self._storage.delete(self._key)
        except Exception:
            pass
