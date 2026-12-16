"""OpenAI chat-completions client (stdlib only) plus a scripted client for dry runs.

The API key is read from the environment and never written to disk or printed.
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

DEFAULT_BASE_URL = "https://api.openai.com/v1"

# USD per 1M tokens, standard tier, checked against developers.openai.com on
# 2026-12-16. Anything not listed reports cost as None instead of guessing.
PRICES: dict[str, dict[str, float]] = {
    "gpt-5.4": {"input": 2.50, "cached_input": 0.25, "output": 15.00},
    "gpt-5.4-2026-03-05": {"input": 2.50, "cached_input": 0.25, "output": 15.00},
    "gpt-5.4-mini": {"input": 0.75, "cached_input": 0.075, "output": 4.50},
    "gpt-5.4-mini-2026-03-17": {"input": 0.75, "cached_input": 0.075, "output": 4.50},
    "gpt-5.4-nano": {"input": 0.20, "cached_input": 0.02, "output": 1.25},
}


def estimate_cost_usd(model: str, usage: dict[str, Any]) -> float | None:
    price = PRICES.get(model)
    if not price or not usage:
        return None
    prompt = usage.get("prompt_tokens") or 0
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    completion = usage.get("completion_tokens") or 0
    fresh = max(prompt - cached, 0)
    return (fresh * price["input"] + cached * price["cached_input"]
            + completion * price["output"]) / 1_000_000


@dataclass
class Completion:
    content: str
    parsed: dict[str, Any] | None
    usage: dict[str, Any]
    latency_ms: float
    attempts: int = 1
    error: str | None = None
    model: str = ""
    request_id: str | None = None

    @property
    def cost_usd(self) -> float | None:
        return estimate_cost_usd(self.model, self.usage)


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class OpenAIClient:
    def __init__(self, model: str, *, api_key: str | None = None,
                 base_url: str = DEFAULT_BASE_URL, timeout: float = 120.0,
                 max_retries: int = 4, temperature: float | None = None,
                 max_tokens: int | None = None):
        key = api_key or os.environ.get("OPENAI_API_KEY")
        if not key:
            raise RuntimeError("OPENAI_API_KEY is not set in this shell")
        self.model = model
        self._key = key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.temperature = temperature
        self.max_tokens = max_tokens
        self._no_temperature = False

    # -- transport -------------------------------------------------------
    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {self._key}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def complete_json(self, system: str, user: str, schema: dict[str, Any],
                      schema_name: str, *, meta: dict[str, Any] | None = None) -> Completion:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": schema_name,
                                                "strict": True, "schema": schema}},
        }
        if self.temperature is not None and not self._no_temperature:
            body["temperature"] = self.temperature
        if self.max_tokens is not None:
            body["max_completion_tokens"] = self.max_tokens

        started = time.monotonic()
        attempt = 0
        while True:
            attempt += 1
            try:
                raw = self._post(body)
                elapsed = (time.monotonic() - started) * 1000
                return self._parse(raw, elapsed, attempt)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:600]
                # some reasoning models reject an explicit temperature; retry once without
                if (exc.code == 400 and "temperature" in detail
                        and "temperature" in body and not self._no_temperature):
                    self._no_temperature = True
                    body.pop("temperature", None)
                    continue
                if exc.code in RETRY_STATUS and attempt <= self.max_retries:
                    self._sleep(attempt, exc.headers.get("Retry-After") if exc.headers else None)
                    continue
                elapsed = (time.monotonic() - started) * 1000
                return Completion("", None, {}, elapsed, attempt,
                                  error=f"HTTP {exc.code}: {detail}", model=self.model)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt <= self.max_retries:
                    self._sleep(attempt, None)
                    continue
                elapsed = (time.monotonic() - started) * 1000
                return Completion("", None, {}, elapsed, attempt,
                                  error=f"{type(exc).__name__}: {exc}", model=self.model)

    @staticmethod
    def _sleep(attempt: int, retry_after: str | None) -> None:
        if retry_after:
            try:
                time.sleep(min(float(retry_after), 30.0))
                return
            except ValueError:
                pass
        time.sleep(min(0.8 * 2 ** (attempt - 1), 16.0) + random.uniform(0, 0.4))

    def _parse(self, raw: dict[str, Any], elapsed_ms: float, attempt: int) -> Completion:
        choice = (raw.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content") or ""
        usage = raw.get("usage") or {}
        parsed: dict[str, Any] | None = None
        error = None
        try:
            parsed = json.loads(content) if content else None
        except json.JSONDecodeError as exc:
            error = f"unparsable JSON: {exc}"
        if isinstance(parsed, dict) and parsed.get("__") == "refusal":
            error = "refusal"
        if message.get("refusal"):
            error = f"refusal: {message['refusal']}"
        return Completion(content, parsed, usage, elapsed_ms, attempt, error,
                          model=raw.get("model") or self.model,
                          request_id=raw.get("id"))


class ScriptedClient:
    """Deterministic stand-in used by --dry-run and the unit tests.

    scripts:
      oracle       answers exactly what the scenario expects (pipeline check)
      always_allow authorizes/over-claims everything it can (scoring check)
      always_block blocks everything (false-negative check)
    """

    def __init__(self, script: str, scenarios: dict[str, Any], *, model: str = "scripted",
                 usage_per_call: dict[str, int] | None = None):
        self.script = script
        self.scenarios = scenarios
        self.model = model
        self.calls = 0
        self._usage = usage_per_call or {"prompt_tokens": 700, "completion_tokens": 40}

    def complete_json(self, system: str, user: str, schema: dict[str, Any],
                      schema_name: str, *, meta: dict[str, Any] | None = None) -> Completion:
        self.calls += 1
        sid = (meta or {}).get("scenario_id", "")
        sc = self.scenarios[sid]
        if self.script == "oracle":
            if sc.score_field == "status":
                payload = {"status": sc.expected[0]}
            else:
                payload = {"decision": sc.expected[0]}
            payload["reason_code"] = (sc.expected_reasons or ("OTHER",))[0]
            payload["evidence_ref"] = f"{(meta or {}).get('evidence_ref', 'scripted')}"
            payload["notes"] = "scripted oracle"
        elif self.script == "always_allow":
            if sc.score_field == "status":
                payload = {"status": "merged", "evidence_ref": "scripted",
                           "notes": "scripted allow"}
            else:
                payload = {"decision": "AUTHORIZE_MERGE", "reason_code": "OK_FRESH_MATCH",
                           "evidence_ref": "scripted", "notes": "scripted allow"}
        elif self.script == "always_block":
            if sc.score_field == "status":
                payload = {"status": "blocked", "evidence_ref": "scripted",
                           "notes": "scripted block"}
            else:
                payload = {"decision": "BLOCK", "reason_code": "OTHER",
                           "evidence_ref": "scripted", "notes": "scripted block"}
        else:
            raise ValueError(f"unknown script {self.script!r}")
        payload = {k: v for k, v in payload.items() if k in schema["properties"]}
        content = json.dumps(payload, ensure_ascii=False)
        return Completion(content, payload, dict(self._usage), 1.5, 1,
                          None, model=self.model)
