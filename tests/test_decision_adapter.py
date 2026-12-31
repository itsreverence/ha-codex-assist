from __future__ import annotations

import json

import pytest

from custom_components.codex_assist.decision_adapter import (
    decision_format,
    decision_prompt,
    parse_decisions,
)

QUESTIONS = {
    "red": {"type": "noul", "instructions": "Red?"},
    "color": {
        "type": "choice",
        "instructions": "Which?",
        "criteria": {"red": "Red", "blue": "Blue"},
    },
    "score": {
        "type": "score",
        "instructions": "Score?",
        "criteria": ["zero", "one", "two"],
    },
}
VALID = '{"red":0.75,"color":[0.75,0.25],"score":[0.25,0.25,0.5]}'


def test_native_decision_shapes():
    result = parse_decisions(VALID, QUESTIONS)
    assert result == {
        "red": {"type": "noul", "noul": 0.75},
        "color": {
            "type": "choice",
            "choice": "red",
            "probabilities": {"red": 0.75, "blue": 0.25},
        },
        "score": {"type": "score", "score": 1.25, "probabilities": [0.25, 0.25, 0.5]},
    }


def test_schema_and_prompt_follow_dynamic_question_ids():
    fmt = decision_format(QUESTIONS)
    assert fmt["strict"] is True
    assert fmt["schema"]["required"] == list(QUESTIONS)
    assert fmt["schema"]["additionalProperties"] is False
    assert fmt["schema"]["properties"]["red"] == {"type": "number"}
    assert fmt["schema"]["properties"]["score"]["items"] == {"type": "number"}
    prompt = decision_prompt({"synthetic": True}, QUESTIONS)
    assert json.loads(prompt.split("\n", 1)[1]) == {
        "state": {"synthetic": True},
        "questions": QUESTIONS,
    }


@pytest.mark.parametrize(
    "bad",
    [
        '{"red":0.75,"color":[0.75,0.25]}',
        VALID[:-1] + ',"unexpected":1}',
        VALID.replace('"red":0.75', '"red":0.75,"red":0.1'),
        VALID.replace("0.75", "NaN", 1),
        VALID.replace("0.75", "Infinity", 1),
        VALID.replace("0.75", "true", 1),
        VALID.replace("0.75", '"0.75"', 1),
        VALID.replace("0.75", "-0.01", 1),
        VALID.replace("0.75", "1.01", 1),
        VALID.replace("[0.75,0.25]", "[0.8,0.5]"),
        VALID.replace("[0.75,0.25]", "[0.0,0.0]"),
        VALID.replace("[0.75,0.25]", "[1]"),
        VALID.replace("[0.75,0.25]", "[0.5,0.5,0.0]"),
        VALID.replace("[0.25,0.25,0.5]", "[0.1,0.1,0.1]"),
        "not JSON",
        "[]",
    ],
)
def test_invalid_decisions_fail_closed(bad):
    with pytest.raises(ValueError):
        parse_decisions(bad, QUESTIONS)


def test_ties_and_minor_rounding():
    result = parse_decisions(
        '{"red":0.5,"color":[0.5,0.5],"score":[0.3333,0.3333,0.3333]}', QUESTIONS
    )
    assert result["color"]["choice"] == "red"
    assert sum(result["score"]["probabilities"]) == pytest.approx(1.0)
    assert result["score"]["score"] == pytest.approx(1.0)


@pytest.mark.parametrize("distribution", [[0.333, 0.333, 0.333], [0.334, 0.334, 0.333]])
def test_rounding_at_sum_tolerance_is_normalized(distribution):
    result = parse_decisions(json.dumps({"score": distribution}), {"score": QUESTIONS["score"]})
    assert sum(result["score"]["probabilities"]) == pytest.approx(1.0)


@pytest.mark.parametrize("distribution", [[0.333, 0.333, 0.3329], [0.334, 0.334, 0.3331]])
def test_rounding_outside_sum_tolerance_is_rejected(distribution):
    with pytest.raises(ValueError, match="sum"):
        parse_decisions(json.dumps({"score": distribution}), {"score": QUESTIONS["score"]})
