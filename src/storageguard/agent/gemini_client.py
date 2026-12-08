"""Gemini client with a hard spending cap (revision study S6, DECISIONS.md section 12).

The whole project has about 50 rupees of API credit, so the cap is enforced here, in front of every request:
a call whose worst case could cross the cap is never sent.  Every response is priced from its own usage
metadata and appended to a ledger file, so the cap holds across processes and restarts.

One client serves one episode: Gemini needs its own earlier reply parts (with their thought signatures) back
unchanged, and the client keeps them in order.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ..paths import results_dir
from .llm_client import LLMResponse, ToolCall

API = "https://generativelanguage.googleapis.com/v1beta/models"
#: USD per million tokens: input, cached input, output (thinking is billed as output).
#: ai.google.dev/gemini-api/docs/pricing, read 2026-12-04.  "flex" is the half-price, best-effort tier.
PRICES = {
    "standard": {"gemini-3.8-flash": (0.75, 0.075, 3.75), "gemini-3.5-flash-lite": (0.30, 0.03, 2.50),
                 "gemini-3.1-flash-lite": (0.25, 0.025, 1.50), "gemini-2.5-flash-lite": (0.10, 0.01, 0.40)},
    "flex": {"gemini-3.8-flash": (0.375, 0.0375, 1.875), "gemini-3.5-flash-lite": (0.15, 0.02, 1.25),
             "gemini-3.1-flash-lite": (0.125, 0.0125, 0.75), "gemini-2.5-flash-lite": (0.05, 0.01, 0.20)},
}  # fmt: skip
TIER = "flex"
CAP_USD = 0.40
MAX_OUTPUT = 4096


class BudgetExhausted(RuntimeError):
    """The next call could cross the spending cap; it was not sent."""


class Ledger:
    """Append-only spending record shared by all runs.

    Calls reserve their worst case before they are sent and settle afterwards, so the cap also holds while
    several episodes run at once.  A call that does not fit waits for the others to settle; if it still does
    not fit once nothing else is in flight, the budget is exhausted.
    """

    def __init__(self, path: Path | None = None, cap_usd: float = CAP_USD) -> None:
        self.path = path or results_dir() / "gemini" / "ledger.jsonl"
        self.cap = cap_usd
        self._cv = threading.Condition()
        self._reserved = 0.0

    def spent(self) -> float:
        if not self.path.exists():
            return 0.0
        return sum(json.loads(x)["usd"] for x in self.path.read_text().splitlines() if x.strip())

    def reserve(self, worst_usd: float) -> None:
        with self._cv:
            while self.spent() + self._reserved + worst_usd > self.cap:
                if self._reserved <= 1e-12:
                    raise BudgetExhausted(f"spent ${self.spent():.4f}; the next call could cost ${worst_usd:.4f} and cross the ${self.cap:.2f} cap")
                self._cv.wait()
            self._reserved += worst_usd

    def settle(self, worst_usd: float) -> None:
        with self._cv:
            self._reserved -= worst_usd
            self._cv.notify_all()

    def add(self, usd: float, **info: Any) -> None:
        with self._cv:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as fh:
                fh.write(json.dumps({"usd": round(usd, 8), "time": time.strftime("%Y-%m-%dT%H:%M:%S"), **info}) + "\n")


def api_key(env_file: Path | None = None) -> str:
    """``GEMINI_API_KEY`` from the environment or the project's git-ignored .env file (never logged)."""
    if os.environ.get("GEMINI_API_KEY"):
        return os.environ["GEMINI_API_KEY"]
    path = env_file or Path(__file__).parents[3] / ".env"
    for line in path.read_text().splitlines() if path.exists() else []:
        name, _, val = line.strip().removeprefix("export ").partition("=")
        if name.strip() == "GEMINI_API_KEY":
            return val.strip().strip("\"'")
    raise RuntimeError("GEMINI_API_KEY is not set (environment or .env)")


def cost_usd(model: str, usage: dict[str, Any]) -> float:
    pin, pcached, pout = PRICES["flex" if str(usage.get("serviceTier", "")).lower() == "flex" else "standard"][model]  # as billed
    cached = usage.get("cachedContentTokenCount", 0)
    out = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
    return ((usage.get("promptTokenCount", 0) - cached) * pin + cached * pcached + out * pout) / 1e6


class GeminiClient:
    def __init__(self, model: str, ledger: Ledger | None = None, key: str | None = None, transport: Any = None, cache: Path | None = None) -> None:
        if model not in PRICES["standard"]:
            raise ValueError(f"no price recorded for '{model}'; the cap cannot be enforced")
        self.model, self.ledger = model, ledger or Ledger()
        self._key = key or api_key()
        self._send = transport or self._http
        self._cache = cache  # paid replies by exact request: a restarted episode replays its earlier calls for free
        self._replies: list[list[dict[str, Any]]] = []  # the model's own parts, in order

    # ---- request building ----
    def _contents(self, messages: list[dict]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        names: dict[str, str] = {}
        turn = 0
        for m in messages:
            if m["role"] == "system":
                continue
            if m["role"] == "assistant":
                parts = self._replies[turn] if turn < len(self._replies) else []
                turn += 1
                calls = m.get("tool_calls") or []
                sent = [p["functionCall"] for p in parts if "functionCall" in p]
                for tc, fc in zip(calls, sent, strict=False):
                    names[tc["id"]] = fc["name"]
                if len(sent) != len(calls):  # a call recovered from text: rebuild the turn from the transcript
                    parts = [{"functionCall": {"name": tc["function"]["name"], "args": json.loads(tc["function"]["arguments"])},
                              "thoughtSignature": "skip_thought_signature_validator"} for tc in calls]  # fmt: skip
                    names.update({tc["id"]: tc["function"]["name"] for tc in calls})
                out.append({"role": "model", "parts": parts or [{"text": m.get("content") or "(no tool call)"}]})
            elif m["role"] == "tool":
                part = {"functionResponse": {"name": names.get(m["tool_call_id"], "tool"), "response": {"result": m["content"]}}}
                if out and out[-1]["role"] == "user" and "functionResponse" in out[-1]["parts"][0]:
                    out[-1]["parts"].append(part)
                else:
                    out.append({"role": "user", "parts": [part]})
            else:
                out.append({"role": "user", "parts": [{"text": m["content"]}]})
        return out

    def _http(self, body: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(f"{API}/{self.model}:generateContent", data=json.dumps(body).encode(),
                                     headers={"x-goog-api-key": self._key, "Content-Type": "application/json"})  # fmt: skip
        for attempt in range(8):
            try:
                with urllib.request.urlopen(req, timeout=900) as r:
                    return json.load(r)
            except urllib.error.HTTPError as exc:
                text = exc.read().decode(errors="replace").replace(self._key, "<KEY>")
                if exc.code not in (429, 500, 503) or attempt == 7:
                    raise RuntimeError(f"Gemini answered {exc.code}: {text[:400]}") from None
            except (urllib.error.URLError, TimeoutError):
                if attempt == 7:
                    raise
            time.sleep(min(120, 5 * 2**attempt))
        raise AssertionError("unreachable")

    def _entry(self, body: dict[str, Any]) -> Path | None:
        if self._cache is None:
            return None
        digest = hashlib.sha256((self.model + json.dumps(body, sort_keys=True)).encode()).hexdigest()
        return self._cache / f"{digest}.json"

    def _cached(self, body: dict[str, Any]) -> dict[str, Any] | None:
        path = self._entry(body)
        return json.loads(path.read_text()) if path and path.exists() else None

    def _store(self, body: dict[str, Any], data: dict[str, Any]) -> None:
        path = self._entry(body)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data))

    # ---- the LLMClient interface ----
    def chat(self, messages: list[dict], tools: list[dict] | None = None, **params: Any) -> LLMResponse:
        body: dict[str, Any] = {"service_tier": TIER, "contents": self._contents(messages), "generationConfig": {"maxOutputTokens": MAX_OUTPUT, "seed": params.get("seed", 0)}}
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = [{"functionDeclarations": [{"name": t["function"]["name"], "description": t["function"]["description"],
                                                        "parameters": t["function"]["parameters"]} for t in tools]}]  # fmt: skip
        pin, _, pout = PRICES[TIER][self.model]
        worst = (len(json.dumps(body)) / 2.5 * pin + MAX_OUTPUT * pout) / 1e6  # 2.5 characters per token, nothing cached
        t0 = time.perf_counter()
        hit = self._cached(body)
        if hit is not None:
            data, usage = hit, hit.get("usageMetadata", {})
        else:
            self.ledger.reserve(worst)
            try:
                data = self._send(body)
                usage = data.get("usageMetadata", {})
                self.ledger.add(cost_usd(self.model, usage), model=self.model, usage=usage)
            finally:
                self.ledger.settle(worst)
            self._store(body, data)
        cand = (data.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        self._replies.append(parts)
        calls = [ToolCall(f"g{i}", p["functionCall"]["name"], dict(p["functionCall"].get("args") or {}),
                          json.dumps(p["functionCall"].get("args") or {})) for i, p in enumerate(parts) if "functionCall" in p]  # fmt: skip
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        out = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
        return LLMResponse(text, calls, usage.get("promptTokenCount", 0), out, round(time.perf_counter() - t0, 3))
