"""Tests for JSON extraction from LLM responses."""

import pytest

from prowl_bench.core.json_utils import extract_json


def test_plain_json():
    text = '{"overall": 85, "dimensions": {}}'
    result = extract_json(text)
    assert result["overall"] == 85


def test_json_in_code_fence():
    text = 'Here is the result:\n```json\n{"overall": 72}\n```\nDone.'
    result = extract_json(text)
    assert result["overall"] == 72


def test_json_with_preamble():
    text = 'Based on my analysis, the score is:\n\n{"overall": 90, "dimensions": {"latency": 8.5}}'
    result = extract_json(text)
    assert result["overall"] == 90


def test_trailing_comma_repair():
    text = '{"overall": 85, "dims": {"a": 1,}}'
    result = extract_json(text)
    assert result["overall"] == 85


def test_no_json_raises():
    with pytest.raises(ValueError):
        extract_json("This has no JSON at all")


def test_json_array():
    text = '[{"name": "test1"}, {"name": "test2"}]'
    result = extract_json(text)
    assert len(result) == 2


def test_bracketed_leading_text_and_tab_indented_repair():
    # issue #4
    from prowl_bench.core.json_utils import extract_json

    assert extract_json('[Note] Evaluation completed: {"score": 9}') == {"score": 9}
    assert extract_json('{\n\t"score": 9,\n}') == {"score": 9}
    assert extract_json('{"a": "x,}"}') == {"a": "x,}"}


@pytest.mark.parametrize(
    "text",
    [
        '{"overall": 72, "dimensions": {"latency": 8}, "issues": ["slow',
        '{"tests": [{"id": "t1", "method": "GET"}, {"id": "t2", "meth',
        '```json\n{"overall": 72, "dimensions": {"latency": 8}, "iss\n```',
    ],
)
def test_refuses_a_fragment_of_a_cut_off_answer(text):
    """The inner object decodes fine, but it is not the answer."""
    with pytest.raises(ValueError):
        extract_json(text)


def test_ignores_unclosed_prose_brackets():
    assert extract_json('[Note: see {docs} {"score": 9}') == {"score": 9}
