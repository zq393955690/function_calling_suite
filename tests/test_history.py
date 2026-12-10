import json

import pytest

from strategies import history
from strategies.function_calling import FunctionCallingParams


class FakeStorage:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def get(self, key: str) -> bytes | None:
        return self.data.get(key)

    def set(self, key: str, value: bytes) -> None:
        self.data[key] = value

    def delete(self, key: str) -> None:
        self.data.pop(key, None)


def user_turn(size: int) -> dict:
    return {"role": "user", "content": "x" * size}


def make_params(value):
    return FunctionCallingParams(
        query="q",
        instruction=None,
        model={"provider": "p", "model": "m", "mode": "chat"},
        tools=[],
        max_history_tokens_k=value,
    )


def test_storage_targets_and_caps():
    assert history._storage_limits(1, 64_000) == (30, 320_000)
    assert history._storage_limits(10, 1) == (30, 20_000)
    assert history._storage_limits(100, 512_000) == (100, 1_666_666)
    assert history._storage_limits(200, 10_000_000) == (100, 1_666_666)


def test_character_hysteresis_is_smooth():
    assert history._char_hysteresis(20_000) == 1.5
    assert history._char_hysteresis(320_000) == 1.5
    midpoint = (320_000 + 1_666_666) // 2
    assert history._char_hysteresis(midpoint) == pytest.approx(1.3)
    assert history._char_hysteresis(1_666_666) == 1.1
    assert history._char_hysteresis(2_000_000) == 1.1


def test_character_trim_triggers():
    assert history._char_trim_trigger(320_000) == 480_000
    assert history._char_trim_trigger(1_666_666) == 1_833_332


def test_character_count_includes_tool_arguments_only():
    messages = [
        {
            "role": "assistant",
            "content": "abc",
            "tool_calls": [
                {"function": {"arguments": "12345"}},
                {"function": {"name": "no_arguments"}},
            ],
        }
    ]
    assert history._transcript_chars(messages) == 8


def test_save_keeps_oversized_message_complete():
    storage = FakeStorage()
    store = history.TranscriptStore(storage, "conv")
    content = "x" * 20_000
    messages = [{"role": "user", "content": content}]

    store.save(messages, history_turns=10, max_history_tokens=64_000)

    assert store.load() == messages
    assert len(store.load()[0]["content"]) == 20_000


def test_save_keeps_tool_arguments_complete():
    storage = FakeStorage()
    store = history.TranscriptStore(storage, "conv")
    arguments = json.dumps({"payload": "y" * 20_000})
    messages = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "tool", "arguments": arguments},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "tool",
            "content": "result",
        },
    ]

    store.save(messages, history_turns=10, max_history_tokens=64_000)

    assert store.load() == messages


def test_default_character_boundary_is_strict():
    keep_chars = 320_000
    at_trigger = [user_turn(160_000) for _ in range(3)]
    assert history._transcript_chars(at_trigger) == 480_000
    assert len(history._trim_for_storage(at_trigger, 100, keep_chars)) == 3

    above_trigger = [user_turn(160_000), user_turn(160_000), user_turn(160_001)]
    assert history._transcript_chars(above_trigger) == 480_001
    assert len(history._trim_for_storage(above_trigger, 100, keep_chars)) == 1


def test_max_character_boundary_is_strict():
    keep_chars = 1_666_666
    at_trigger = [user_turn(600_000), user_turn(600_000), user_turn(633_332)]
    assert history._transcript_chars(at_trigger) == 1_833_332
    assert len(history._trim_for_storage(at_trigger, 100, keep_chars)) == 3

    above_trigger = [user_turn(600_000), user_turn(600_000), user_turn(633_333)]
    assert history._transcript_chars(above_trigger) == 1_833_333
    result = history._trim_for_storage(above_trigger, 100, keep_chars)
    assert len(result) == 2
    assert history._transcript_chars(result) <= keep_chars


def test_turn_hysteresis_and_cap():
    at_hysteresis = [user_turn(1) for _ in range(150)]
    assert len(history._trim_for_storage(at_hysteresis, 100, 1_666_666)) == 150

    above_hysteresis = [user_turn(1) for _ in range(151)]
    assert len(history._trim_for_storage(above_hysteresis, 100, 1_666_666)) == 100

    below_cap = [user_turn(1) for _ in range(45)]
    assert len(history._trim_for_storage(below_cap, 30, 1_666_666)) == 45


def test_arguments_count_toward_storage_trimming():
    storage = FakeStorage()
    store = history.TranscriptStore(storage, "conv")
    messages = [
        {"role": "user", "content": "u1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": {"arguments": "a" * 30_000}}],
        },
        {"role": "user", "content": "u2"},
    ]

    # max_history_tokens=1 -> keep_chars floor 20,000; trigger 30,000.
    store.save(messages, history_turns=10, max_history_tokens=1)

    assert store.load() == [{"role": "user", "content": "u2"}]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 64),
        ("", 64),
        ("not-a-number", 64),
        (1e999, 64),
        (0, 1),
        (1, 1),
        (513, 512),
        (512, 512),
        (200, 200),
        (64, 64),
    ],
)
def test_max_history_tokens_k_clamp(value, expected):
    params = make_params(value)
    assert params.max_history_tokens_k == expected
    assert params.max_history_tokens == expected * 1000
