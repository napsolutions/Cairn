from __future__ import annotations

import json

import pytest

from cairn.dispatcher.contracts import (
    parse_json_output,
    validate_explore_payload,
    validate_reason_payload,
)
from cairn.dispatcher.runtime.process import ManagedProcess
from cairn.dispatcher.workers.adapters.pi import PiDriver


def test_parse_json_output_extracts_object_from_markdown_noise() -> None:
    assert parse_json_output('result:\n```json\n{"accepted": true, "data": {}}\n```') == {
        "accepted": True,
        "data": {},
    }


def test_reason_payload_limits_number_of_intents() -> None:
    kind, intents, _reprioritize = validate_reason_payload(
        {
            "accepted": True,
            "data": {
                "intents": [
                    {"from": ["f001"], "description": "one"},
                    {"from": ["f001"], "description": "two"},
                ]
            },
        },
        open_intents_empty=True,
        max_intents=1,
    )

    assert kind == "intents"
    assert intents == [{"from": ["f001"], "description": "one"}]


def test_reason_payload_preserves_intent_priority() -> None:
    kind, intents, _reprioritize = validate_reason_payload(
        {
            "accepted": True,
            "data": {
                "intents": [
                    {"from": ["f001"], "description": "promising", "priority": 0.9},
                    {"from": ["f001"], "description": "fallback"},
                ]
            },
        },
        open_intents_empty=True,
        max_intents=3,
    )

    assert kind == "intents"
    assert intents[0]["priority"] == 0.9
    assert "priority" not in intents[1]


def test_reason_payload_rejects_out_of_range_priority() -> None:
    with pytest.raises(ValueError, match="priority out of range"):
        validate_reason_payload(
            {
                "accepted": True,
                "data": {"intents": [{"from": ["f001"], "description": "x", "priority": 1.5}]},
            },
            open_intents_empty=True,
            max_intents=3,
        )


def test_reason_payload_rejects_non_numeric_priority() -> None:
    with pytest.raises(ValueError, match="invalid priority"):
        validate_reason_payload(
            {
                "accepted": True,
                "data": {"intents": [{"from": ["f001"], "description": "x", "priority": "high"}]},
            },
            open_intents_empty=True,
            max_intents=3,
        )


def test_reason_payload_parses_reprioritize_alongside_intents() -> None:
    kind, intents, reprioritize = validate_reason_payload(
        {
            "accepted": True,
            "data": {
                "intents": [{"from": ["f001"], "description": "new"}],
                "reprioritize": [{"id": "i002", "priority": 0.1}, {"id": "i003", "priority": 0.95}],
            },
        },
        open_intents_empty=False,
        max_intents=3,
    )

    assert kind == "intents"
    assert intents == [{"from": ["f001"], "description": "new"}]
    assert reprioritize == [
        {"id": "i002", "priority": 0.1},
        {"id": "i003", "priority": 0.95},
    ]


def test_reason_payload_allows_reprioritize_only_as_noop() -> None:
    kind, data, reprioritize = validate_reason_payload(
        {"accepted": True, "data": {"reprioritize": [{"id": "i002", "priority": 0.2}]}},
        open_intents_empty=False,
        max_intents=3,
    )

    assert kind == "noop"
    assert data is None
    assert reprioritize == [{"id": "i002", "priority": 0.2}]


def test_reason_payload_rejects_reprioritize_with_complete() -> None:
    with pytest.raises(ValueError, match="complete and reprioritize"):
        validate_reason_payload(
            {
                "accepted": True,
                "data": {
                    "complete": {"from": ["f001"], "description": "done"},
                    "reprioritize": [{"id": "i002", "priority": 0.2}],
                },
            },
            open_intents_empty=False,
            max_intents=3,
        )


def test_reason_payload_rejects_reprioritize_missing_priority() -> None:
    with pytest.raises(ValueError, match="invalid reprioritize"):
        validate_reason_payload(
            {"accepted": True, "data": {"reprioritize": [{"id": "i002"}]}},
            open_intents_empty=False,
            max_intents=3,
        )


def test_reason_payload_requires_intent_when_none_are_open() -> None:
    with pytest.raises(ValueError, match="intents is required"):
        validate_reason_payload(
            {"accepted": True, "data": {}},
            open_intents_empty=True,
            max_intents=3,
        )


def test_explore_payload_rejects_planning_text() -> None:
    with pytest.raises(ValueError):
        validate_explore_payload(parse_json_output("Need inspect files and keep working."))


def test_explore_payload_parses_confidence() -> None:
    kind, description, confidence = validate_explore_payload(
        {"accepted": True, "data": {"description": "found flag", "confidence": 0.95}}
    )
    assert kind == "fact"
    assert description == "found flag"
    assert confidence == 0.95


def test_explore_payload_defaults_confidence_to_none() -> None:
    kind, description, confidence = validate_explore_payload(
        {"accepted": True, "data": {"description": "found flag"}}
    )
    assert kind == "fact"
    assert confidence is None


def test_explore_payload_rejects_out_of_range_confidence() -> None:
    with pytest.raises(ValueError, match="confidence out of range"):
        validate_explore_payload(
            {"accepted": True, "data": {"description": "x", "confidence": 1.5}}
        )


def test_explore_payload_rejects_non_numeric_confidence() -> None:
    with pytest.raises(ValueError, match="invalid confidence"):
        validate_explore_payload(
            {"accepted": True, "data": {"description": "x", "confidence": "high"}}
        )


def test_pi_driver_extracts_session_and_last_assistant_text() -> None:
    driver = PiDriver()
    stdout = "\n".join(
        [
            json.dumps({"type": "session", "id": "session-123"}),
            json.dumps(
                {
                    "type": "turn_end",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": '{"accepted":true,"data":{}}'}],
                    },
                }
            ),
        ]
    )

    assert driver.extract_session(None, stdout, "") == "session-123"
    assert driver.extract_response_text(stdout, "") == '{"accepted":true,"data":{}}'


def test_close_stream_closes_response_even_when_stream_close_fails() -> None:
    class Response:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class Stream:
        def __init__(self) -> None:
            self._response = Response()

        def close(self) -> None:
            raise ValueError("already closed")

    stream = Stream()
    ManagedProcess._close_stream(stream)

    assert stream._response.closed

