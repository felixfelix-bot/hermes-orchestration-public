#!/usr/bin/env python3
"""systemone.py — minimal typed-decision client for a System One / Jev endpoint.

Jev (TypeSafe) is a *typed judgment* primitive, not a text model: state +
typed questions → constrained answers with probabilities. This client speaks
the ``/v1/systemone`` shape and is **backend-pluggable** so it can point at a
local reproduction (`poorjev`/`LitJev`/`ruling`/`stuntd`) or hosted Jev; local
first means no vendor account and no data egress.

The exact wire schema varies by implementation; parsing here is defensive and
**fails open** (returns ``None``) so a caller can always fall back to
deterministic behaviour. Advisory use only — never a router, never a gate.

Usage:
  from systemone import SystemOneClient, Choice, Noul
  c = SystemOneClient("http://127.0.0.1:8765")
  r = c.decide("state text", {"kind": Choice(["mechanical","coding"], "classify the task")})
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class Choice:
    options: list[str]
    instructions: str = ""
    criteria: dict = field(default_factory=dict)


@dataclass
class Score:
    levels: list[str]
    instructions: str = ""


@dataclass
class Noul:
    instructions: str = ""


class SystemOneClient:
    def __init__(self, base_url: str, api_key: str = "", model: str = "jev-latest",
                 timeout: float = 20.0, transport: Optional[Callable] = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        # transport(url, headers, body) -> dict ; injectable for tests
        self._transport = transport or self._http_post

    def _http_post(self, url: str, headers: dict, body: dict) -> dict:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", **headers})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode())

    @staticmethod
    def _q(question: Any) -> dict:
        if isinstance(question, Choice):
            return {"type": "choice", "options": question.options,
                    "instructions": question.instructions, "criteria": question.criteria}
        if isinstance(question, Score):
            return {"type": "score", "levels": question.levels,
                    "instructions": question.instructions}
        if isinstance(question, Noul):
            return {"type": "noul", "instructions": question.instructions}
        return dict(question)

    def decide(self, state: str, questions: dict[str, Any]) -> Optional[dict]:
        """Ask typed questions about ``state``; return parsed answers or None.

        Fails open (None) on any error — callers must treat Jev as advisory.
        """
        payload = {"model": self.model, "state": state,
                   "questions": {k: self._q(q) for k, q in questions.items()}}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            raw = self._transport(self.base_url + "/v1/systemone", headers, payload)
        except Exception:
            return None
        return _parse(raw, questions)


def _parse(raw: dict, questions: dict[str, Any]) -> dict:
    """Normalize a provider response into {name: {answer, probability}}."""
    out: dict[str, dict] = {}
    src = raw.get("choices") or raw.get("answers") or raw
    for name in questions:
        val = src.get(name) if isinstance(src, dict) else None
        if val is None:
            continue
        if isinstance(val, dict):
            answer = val.get("choice") or val.get("option") or val.get("label") \
                or val.get("answer")
            prob = val.get("probability") or val.get("confidence") or val.get("score")
            out[name] = {"answer": answer, "probability": prob}
        else:
            out[name] = {"answer": val, "probability": None}
    return out


def noul_prob(result: Optional[dict], name: str) -> Optional[float]:
    """Extract a Noul probability for ``name`` (0..1), or None."""
    if not result or name not in result:
        return None
    p = result[name].get("probability")
    try:
        return float(p)
    except (TypeError, ValueError):
        return None
