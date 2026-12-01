"""Tests for the shared Ollama client wrapper.

Focus: JSON normalisation, corrective retries, and request timeouts.
"""

from __future__ import annotations

import json

import pytest

import event_planner.llm.client as llm_client
from event_planner.llm.client import LLMError, get_llm_response


class _FakeOllamaClient:
    """Stands in for ollama.Client and replays a queue of responses."""

    instances: list["_FakeOllamaClient"] = []

    def __init__(self, *, host: str | None = None, timeout: float | None = None):
        self.host = host
        self.timeout = timeout
        self.calls: list[dict] = []
        self._responses: list[str] = []
        _FakeOllamaClient.instances.append(self)

    @classmethod
    def with_responses(cls, responses: list[str]) -> type["_FakeOllamaClient"]:
        cls.instances = []

        class _Queued(_FakeOllamaClient):
            def __init__(self, *, host=None, timeout=None):
                super().__init__(host=host, timeout=timeout)
                self._responses = list(responses)

        return _Queued

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        content = self._responses.pop(0)
        return {"message": {"content": content}}


def _require_venue_id(raw: object) -> list[str]:
    if not isinstance(raw, dict):
        return ["response must be a JSON object"]
    venues = raw.get("venues")
    if not isinstance(venues, list):
        return ["'venues' must be a list"]
    return [
        f"venues[{index}] is missing venue_id"
        for index, item in enumerate(venues)
        if not isinstance(item, dict) or "venue_id" not in item
    ]


@pytest.fixture(autouse=True)
def _reset_env(monkeypatch):
    monkeypatch.delenv("OLLAMA_TIMEOUT", raising=False)
    monkeypatch.setenv("OLLAMA_HOST", "http://test-ollama:11434")
    monkeypatch.setattr(llm_client.ollama, "Client", _FakeOllamaClient)


def test_retries_after_schema_mismatch(monkeypatch):
    good = json.dumps(
        {"venues": [{"venue_id": 1, "pros": [], "cons": [], "weather_advisory": ""}]}
    )
    bad = json.dumps({"venues": [{"pros": [], "cons": []}]})
    fake = _FakeOllamaClient.with_responses([bad, good])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    result = get_llm_response("system", "user", validator=_require_venue_id)

    assert result["venues"][0]["venue_id"] == 1
    client = _FakeOllamaClient.instances[0]
    assert len(client.calls) == 2
    retry_messages = client.calls[1]["messages"]
    assert retry_messages[-2] == {"role": "assistant", "content": bad}
    assert "venue_id" in retry_messages[-1]["content"]


def test_retries_after_invalid_json(monkeypatch):
    good = json.dumps({"venues": []})
    fake = _FakeOllamaClient.with_responses(["{not json", good])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    result = get_llm_response("system", "user", validator=_require_venue_id)

    assert result == {"venues": []}
    client = _FakeOllamaClient.instances[0]
    assert len(client.calls) == 2
    assert "not valid JSON" in client.calls[1]["messages"][-1]["content"]


def test_strips_markdown_code_fence(monkeypatch):
    fenced = '```json\n{"venues": []}\n```'
    fake = _FakeOllamaClient.with_responses([fenced])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    result = get_llm_response("system", "user", validator=_require_venue_id)

    assert result == {"venues": []}


def test_raises_after_all_attempts_fail(monkeypatch):
    bad = json.dumps({"venues": [{"pros": []}]})
    fake = _FakeOllamaClient.with_responses([bad, bad])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    with pytest.raises(LLMError, match="after 2 attempt"):
        get_llm_response("system", "user", validator=_require_venue_id)

    assert len(_FakeOllamaClient.instances[0].calls) == 2


def test_no_validator_returns_first_parse(monkeypatch):
    fake = _FakeOllamaClient.with_responses([json.dumps({"venues": []})])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    result = get_llm_response("system", "user")

    assert result == {"venues": []}
    assert len(_FakeOllamaClient.instances[0].calls) == 1


def test_non_json_mode_returns_raw_string(monkeypatch):
    fake = _FakeOllamaClient.with_responses(["plain prose, not JSON"])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    result = get_llm_response("system", "user", json_mode=False)

    assert result == "plain prose, not JSON"
    assert "format" not in _FakeOllamaClient.instances[0].calls[0]


def test_timeout_defaults_to_120_seconds(monkeypatch):
    fake = _FakeOllamaClient.with_responses([json.dumps({})])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    get_llm_response("system", "user")

    assert _FakeOllamaClient.instances[0].timeout == 120.0


def test_timeout_is_configurable(monkeypatch):
    monkeypatch.setenv("OLLAMA_TIMEOUT", "7.5")
    fake = _FakeOllamaClient.with_responses([json.dumps({})])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    get_llm_response("system", "user")

    assert _FakeOllamaClient.instances[0].timeout == 7.5


def test_timeout_invalid_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("OLLAMA_TIMEOUT", "not-a-number")
    fake = _FakeOllamaClient.with_responses([json.dumps({})])
    monkeypatch.setattr(llm_client.ollama, "Client", fake)

    get_llm_response("system", "user")

    assert _FakeOllamaClient.instances[0].timeout == 120.0


def test_invalid_max_attempts_rejected():
    with pytest.raises(ValueError, match="max_attempts"):
        get_llm_response("system", "user", max_attempts=0)
