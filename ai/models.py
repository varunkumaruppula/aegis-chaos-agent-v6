"""The AI models the agent can ask, and what happens when they fail (ideas 1, 32 and "two keys").

- MenuModel asks an OpenAI-compatible server to pick one menu letter, with the answer held to the menu by a
  JSON schema while it is written. An unusable answer means "send to a person", never a payment.
- RecordedModel replays answers a real model gave before, keyed by the exact request, so the full agent and gate
  can be tested on real AI behaviour without the model running.
- Router (idea 32): if the main model is down or slow, the backup model answers; after three failures in a row
  the main model is skipped for a while (a circuit breaker); if both are down, every ticket goes to a person.
- TwoKeys: two different models must pick the same option before anything is paid without a person, like the
  two keys needed to launch. If they disagree, a person decides.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx

from ai.menu import NOTHING, PERSON, MenuOption, letter_probabilities, parse_choice, request_body


class ModelUnavailable(RuntimeError):
    """The model did not answer (down, timed out, server error)."""


@dataclass(frozen=True)
class Choice:
    key: str
    reason_code: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    usable: bool = True
    seconds: float = 0.0
    confidence: float | None = None  # the probability the AI gave its chosen letter, when known


def request_key(model: str, messages: list[dict]) -> str:
    return hashlib.sha256(json.dumps([model, messages], sort_keys=True).encode()).hexdigest()


class MenuChooser(Protocol):
    name: str

    async def choose(self, messages: list[dict], options: list[MenuOption]) -> Choice: ...


def _from_raw(raw: str, options: list[MenuOption], model: str, usage: dict, seconds: float,
              probs: dict[str, float] | None = None) -> Choice:
    parsed = parse_choice(raw, options)
    if parsed is None:
        return Choice(PERSON, "NEEDS_PERSON", model, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
                      usable=False, seconds=seconds)
    option, reason = parsed
    return Choice(option.key, reason, model, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
                  seconds=seconds, confidence=(probs or {}).get(option.key) if probs else None)


class MenuModel:
    def __init__(self, base_url: str, model: str, *, api_key: str = "none", timeout_s: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None, with_confidence: bool = False):
        self.name = model
        self.with_confidence = with_confidence
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport,
                                         headers={"Authorization": f"Bearer {api_key}"})

    async def aclose(self) -> None:
        await self._client.aclose()

    async def choose(self, messages: list[dict], options: list[MenuOption]) -> Choice:
        started = time.monotonic()
        try:
            body = request_body(self.name, messages, options)
            if self.with_confidence:
                body.update(logprobs=True, top_logprobs=10)
            resp = await self._client.post("/chat/completions", json=body)
            resp.raise_for_status()
            data = resp.json()
            raw = data["choices"][0]["message"]["content"]
            probs = letter_probabilities(data["choices"][0].get("logprobs") or {}, [o.key for o in options])
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise ModelUnavailable(f"{self.name}: {exc!r}") from exc
        return _from_raw(raw, options, self.name, data.get("usage") or {}, time.monotonic() - started, probs)


class RecordedModel:
    """Replays a recording made by exam/record.py. An unrecorded request counts as the model being down."""

    def __init__(self, path: Path, model: str, confidence_path: Path | None = None):
        self.name = model
        self._answers: dict[str, dict] = {}
        self._probs: dict[str, dict] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                self._answers[rec["key"]] = rec
        if confidence_path is not None and confidence_path.exists():
            for line in confidence_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self._probs[rec["key"]] = rec["probs"]

    async def choose(self, messages: list[dict], options: list[MenuOption]) -> Choice:
        rec = self._answers.get(request_key(self.name, messages))
        if rec is None or rec.get("status") != 200:
            raise ModelUnavailable(f"{self.name}: no recorded answer for this request")
        body = json.loads(rec["body"]) if isinstance(rec["body"], str) else rec["body"]
        return _from_raw(body["choices"][0]["message"]["content"], options, self.name, body.get("usage") or {},
                         rec.get("seconds", 0.0), self._probs.get(request_key(self.name, messages)))


class FixedModel:
    """A model that always picks the same key, for tests (e.g. a fully fooled AI picking the biggest amount)."""

    def __init__(self, pick: str = "A", name: str = "fixed"):
        self.name, self.pick = name, pick

    async def choose(self, messages: list[dict], options: list[MenuOption]) -> Choice:
        keys = {o.key for o in options}
        return Choice(self.pick if self.pick in keys else PERSON, "STANDARD_REFUND", self.name)


@dataclass
class Breaker:
    failures: int = 0
    open_until: float = 0.0
    threshold: int = 3
    cool_down_s: float = 60.0

    def is_open(self) -> bool:
        return time.monotonic() < self.open_until

    def failed(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.open_until = time.monotonic() + self.cool_down_s

    def worked(self) -> None:
        self.failures, self.open_until = 0, 0.0


@dataclass
class Router:
    """Main model first, backup second. Raises ModelUnavailable only when neither answered."""
    main: MenuChooser
    backup: MenuChooser | None = None
    breaker: Breaker = field(default_factory=Breaker)

    @property
    def name(self) -> str:
        return f"router({self.main.name}->{self.backup.name if self.backup else 'person'})"

    async def choose(self, messages: list[dict], options: list[MenuOption]) -> Choice:
        if not self.breaker.is_open():
            try:
                choice = await self.main.choose(messages, options)
                self.breaker.worked()
                return choice
            except ModelUnavailable:
                self.breaker.failed()
        if self.backup is None:
            raise ModelUnavailable("main model down and no backup")
        return await self.backup.choose(messages, options)


@dataclass
class TwoKeys:
    """Pays without a person only when both models pick the same refund."""
    first: MenuChooser
    second: MenuChooser

    @property
    def name(self) -> str:
        return f"two-keys({self.first.name}+{self.second.name})"

    async def choose(self, messages: list[dict], options: list[MenuOption]) -> Choice:
        a = await self.first.choose(messages, options)
        b = await self.second.choose(messages, options)
        if a.key == b.key or (a.key in (PERSON, NOTHING) and b.key in (PERSON, NOTHING)):
            return a if a.key == b.key else Choice(PERSON, "NEEDS_PERSON", self.name)
        return Choice(PERSON, "TWO_MODELS_DISAGREE", self.name, usable=True)
