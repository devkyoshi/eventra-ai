"""Thin wrapper around the Ollama Python client.

All agents import `get_llm_response` from here — never call ollama directly.
This centralises retry logic, JSON parsing, and model configuration.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Sequence
from typing import Union

import ollama

logger = logging.getLogger(__name__)

# Ollama's python client defaults to no timeout. Local models can take well
# over a minute for a single response, so allow a generous but finite window.
_DEFAULT_TIMEOUT_SECONDS = 120.0

# A validator receives the parsed JSON value and returns a list of problems.
# An empty sequence means the response is acceptable.
JsonValidator = Callable[[object], Sequence[str]]


class LLMError(Exception):
    """Raised when the LLM call fails or returns unparseable JSON."""


def _resolve_timeout() -> float | None:
    """Read OLLAMA_TIMEOUT (seconds). None disables the timeout entirely."""
    raw = os.getenv("OLLAMA_TIMEOUT")
    if raw is None or not raw.strip():
        return _DEFAULT_TIMEOUT_SECONDS

    try:
        seconds = float(raw)
    except ValueError:
        logger.warning(
            "Invalid OLLAMA_TIMEOUT=%r — falling back to %.0fs",
            raw, _DEFAULT_TIMEOUT_SECONDS,
        )
        return _DEFAULT_TIMEOUT_SECONDS

    return seconds if seconds > 0 else None


def _strip_code_fence(text: str) -> str:
    """Drop a stray ``` / ```json fence around an otherwise valid JSON body."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped

    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _parse_json_object(content: str) -> dict:
    """Parse a JSON object, tolerating a markdown code fence."""
    parsed = json.loads(_strip_code_fence(content))
    if not isinstance(parsed, dict):
        raise ValueError(f"expected a JSON object, got {type(parsed).__name__}")
    return parsed


def _build_correction(problems: Sequence[str]) -> str:
    bullets = "\n".join(f"- {problem}" for problem in problems)
    return (
        "Your previous response did not match the required JSON structure:\n"
        f"{bullets}\n\n"
        "Return ONLY the corrected JSON object — no markdown, no explanation."
    )


def get_llm_response(
    system_prompt: str,
    user_prompt: str,
    *,
    model: str | None = None,
    json_mode: bool = True,
    temperature: float = 0.2,
    validator: JsonValidator | None = None,
    max_attempts: int = 2,
) -> Union[dict, str]:
    """Call Ollama and return the model response.

    Args:
        system_prompt: The agent persona / constraint prompt.
        user_prompt: The per-call user message.
        model: Ollama model tag. Defaults to OLLAMA_MODEL env var or llama3.1:8b.
        json_mode: When True, instructs Ollama to emit valid JSON and parses the
            result into a dict. When False, returns the raw string content.
        temperature: Sampling temperature (0.0 – 1.0).
        validator: Optional schema check applied to parsed JSON. Returning one
            or more problem strings triggers a corrective retry.
        max_attempts: Total attempts (initial call plus retries). Must be >= 1.

    Returns:
        Parsed dict when json_mode=True, raw string otherwise.

    Raises:
        LLMError: On Ollama connection failure, timeout, invalid JSON, or a
            response that still fails ``validator`` after all attempts.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    resolved_model = model or os.getenv("OLLAMA_MODEL", "llama3.1:8b")
    host = os.getenv("OLLAMA_HOST", "http://localhost:11434")
    timeout = _resolve_timeout()

    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    kwargs: dict = {
        "model": resolved_model,
        "messages": messages,
        "options": {"temperature": temperature},
    }
    if json_mode:
        kwargs["format"] = "json"

    client = ollama.Client(host=host, timeout=timeout)

    last_error = ""
    for attempt in range(1, max_attempts + 1):
        try:
            response = client.chat(**kwargs)
        except Exception as exc:
            raise LLMError(
                f"Ollama connection failed ({resolved_model}, timeout={timeout}): {exc}"
            ) from exc

        try:
            content = response["message"]["content"]
        except (KeyError, TypeError) as exc:
            raise LLMError(
                f"Ollama returned a malformed response ({resolved_model}): {response!r}"
            ) from exc

        if not isinstance(content, str):
            raise LLMError(
                f"Ollama returned non-text content ({resolved_model}): {content!r}"
            )

        if not json_mode:
            return content

        correction: str | None = None
        try:
            parsed = _parse_json_object(content)
        except (json.JSONDecodeError, ValueError) as exc:
            last_error = f"invalid JSON: {exc}"
            correction = (
                "Your previous response was not valid JSON. "
                f"Parse error: {exc}\n\n"
                "Return ONLY a valid JSON object — no markdown, no explanation."
            )
        else:
            problems = list(validator(parsed)) if validator else []
            if not problems:
                return parsed
            last_error = "schema mismatch: " + "; ".join(problems)
            correction = _build_correction(problems)

        logger.warning(
            "LLM attempt %d/%d failed (%s) | model=%s raw=%r",
            attempt, max_attempts, last_error, resolved_model, content[:300],
        )

        if attempt < max_attempts and correction is not None:
            messages.append({"role": "assistant", "content": content})
            messages.append({"role": "user", "content": correction})

    raise LLMError(
        f"Model {resolved_model} returned an unusable response after "
        f"{max_attempts} attempt(s): {last_error}"
    )
