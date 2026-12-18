"""Minimal chat-completions client for opencode-go.

Standard library only (`urllib`), to keep the dependency surface small; one
POST is all the classifier needs.

opencode-go specifics that are easy to miss:

- Requests without an `x-opencode-session` header are rejected with
  `MissingSessionID`. Go uses it for routing and prompt caching and wants it
  stable per conversation -- each classification is its own one-shot
  conversation, so each call gets a fresh id.
- Go is meant for coding-agent traffic and watches for abuse, so the client
  identifies itself honestly in User-Agent rather than as a generic library.
- The base URL moved from `/zen/go/v1` to `/inference/go/openai/v1`; the old
  path now answers 401 for every key.

This module never sees Telegram credentials and runs fine in the web process:
it is an outbound HTTPS call, not a Telegram client.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid

from tgreader.config import Config, load_config

USER_AGENT = "tgreader/0.1 (personal Telegram reader; channel classification)"
TIMEOUT_S = 90


class LLMError(RuntimeError):
    """The model call failed or returned something unusable."""


def chat(messages: list[dict], *, config: Config | None = None,
         max_tokens: int = 1200, temperature: float = 0.2,
         timeout_s: int | None = None) -> str:
    """Send one chat completion and return the assistant's text.

    `timeout_s` overrides the 90s default for calls that legitimately run
    longer: a reasoning model with a large token budget (the daily digest's
    clustering) can think for minutes, and cutting it off mid-read reports a
    timeout that is really a budget problem.
    """
    config = config or load_config()
    if not config.llm_api_key:
        raise LLMError("OPENCODE_GO_API_KEY is not set")

    body = json.dumps({
        "model": config.llm_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }).encode("utf-8")
    request = urllib.request.Request(
        config.llm_url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {config.llm_api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "x-opencode-session": f"tgreader-{uuid.uuid4()}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s or TIMEOUT_S) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise LLMError(f"{config.llm_model}: HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise LLMError(f"{config.llm_model}: {exc}") from exc

    try:
        choice = payload["choices"][0]
        content = choice["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise LLMError(f"{config.llm_model}: unexpected response shape") from exc
    if not content.strip():
        # A reasoning model that exhausts max_tokens while thinking returns an
        # empty answer with finish_reason "length" -- not an error status.
        raise LLMError(f"{config.llm_model}: empty reply "
                       f"(finish_reason={choice.get('finish_reason')!r}; max_tokens={max_tokens})")
    return content


def parse_json_object(text: str) -> dict:
    """Pull the JSON object out of a model reply.

    Models wrap JSON in ```json fences or add a sentence before it despite
    being told not to; take the outermost {...} rather than trusting the reply
    to be bare JSON.
    """
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMError("model reply contained no JSON object")
    try:
        value = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise LLMError(f"model reply was not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise LLMError("model reply JSON was not an object")
    return value
