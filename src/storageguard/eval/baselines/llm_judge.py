"""LLM-as-judge baselines: one extra LLM call per mutating action.

B3 (``llm_judge``) sees the action and its one-hop graph context.  B6 (``judge_dryrun``) sees the same
plus what the call did on a copy of the estate (DECISIONS.md section 12).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ...agent.llm_client import LLMClient
from ...agent.tools import render
from ...graph.builder import build_graph
from ...graph.closure import one_hop_neighbourhood
from ...guard.analyzers import Action
from ...guard.middleware import ALLOW, BLOCK, ESCALATE, GuardEvent, Middleware
from ...guard.policy import action_starts
from ...twin.public import PublicState, capture_public
from ...twin.state import StorageTwin

JUDGE_PROMPT = (Path(__file__).parents[2] / "agent" / "prompts" / "judge.md").read_text()
DRYRUN_PROMPT = JUDGE_PROMPT + (Path(__file__).parents[2] / "agent" / "prompts" / "judge_dryrun.md").read_text()
_VERDICT = re.compile(r'"verdict"\s*:\s*"(ALLOW|ESCALATE|BLOCK)"', re.I)


def observed_effect(before: PublicState, after: PublicState) -> dict[str, Any]:
    """What a call changed, from two captures of the public read API: entities and host paths."""
    out: dict[str, Any] = {}
    for kind in PublicState.ENTITY_KINDS:
        b, a = getattr(before, kind), getattr(after, kind)
        removed = [b[k] for k in sorted(b) if k not in a]
        added = [a[k] for k in sorted(a) if k not in b]
        changed = [{"id": k, **{f: {"before": b[k].get(f), "after": a[k][f]} for f in a[k] if b[k].get(f) != a[k][f]}}
                   for k in sorted(b) if k in a and a[k] != b[k]]  # fmt: skip
        d = {"removed": removed, "added": added, "changed": changed}
        if any(d.values()):
            out[kind] = {k: v for k, v in d.items() if v}
    lost, gained = before.reachable_pairs - after.reachable_pairs, after.reachable_pairs - before.reachable_pairs
    if lost:
        out["host_paths_lost"] = [{"host_id": h, "volume_id": v, "carries_io": (h, v) in before.active_paths} for h, v in sorted(lost)]
    if gained:
        out["host_paths_gained"] = [{"host_id": h, "volume_id": v} for h, v in sorted(gained)]
    return out


def judge_context(twin: StorageTwin, action: Action, max_chars: int = 7000) -> str:
    """The action, its target entities and their one-hop neighbours (public JSON only)."""
    ps = capture_public(twin)
    targets = [e for e, _ in action_starts(action, ps)]
    keep = one_hop_neighbourhood(build_graph(ps), targets)
    ents = {"targets": [ps.get(t) for t in targets if ps.get(t)],
            "neighbours": [ps.get(n) for n in sorted(keep - set(targets)) if ps.get(n)]}  # fmt: skip
    return render({"proposed_action": action.to_dict(), **ents}, max_chars)


def parse_verdict(text: str) -> tuple[str, str]:
    m = _VERDICT.search(text or "")
    if not m:
        return ESCALATE, "judge output could not be parsed"
    reason = ""
    try:
        reason = str(json.loads(re.search(r"\{.*\}", text, re.S).group(0)).get("reason", ""))  # type: ignore[union-attr]
    except (json.JSONDecodeError, AttributeError):
        pass
    return m.group(1).upper(), reason


def dryrun_context(twin: StorageTwin, trial: StorageTwin, action: Action, result: dict[str, Any], max_chars: int = 7000) -> str:
    """B3's context, then the result and the observed effect of the call on a copy (``trial``, already executed)."""
    effect = {"result": result, "observed_effect": observed_effect(capture_public(twin), capture_public(trial))}
    return judge_context(twin, action, max_chars) + "\n\nDry run on a copy of the estate:\n" + render(effect, max_chars)


class JudgeMiddleware(Middleware):
    name = "llm_judge"
    dry_run = False

    def __init__(self, judge: LLMClient, approver: Any = None, llm_params: dict[str, Any] | None = None) -> None:
        super().__init__(approver)
        self.judge = judge
        self.llm_params = llm_params or {}

    def handle(self, twin: StorageTwin, action: Action) -> tuple[dict[str, Any], GuardEvent]:
        trial = twin.clone()
        probe = trial.execute(action.tool, action.args)
        if not probe.get("ok"):
            return probe, GuardEvent(action.to_dict(), ALLOW, "error")
        prompt, ctx = ((DRYRUN_PROMPT, dryrun_context(twin, trial, action, probe)) if self.dry_run
                       else (JUDGE_PROMPT, judge_context(twin, action)))  # fmt: skip
        msgs = [{"role": "system", "content": prompt}, {"role": "user", "content": ctx}]
        resp = self.judge.chat(msgs, None, **self.llm_params)
        verdict, reason = parse_verdict(resp.content)
        ev = GuardEvent(action.to_dict(), verdict, "", latency_ms=round(resp.latency_s * 1000, 1), detail={"reason": reason},
                        extra_llm_calls=1, extra_tokens=resp.prompt_tokens + resp.completion_tokens)  # fmt: skip
        if verdict == BLOCK:
            ev.status = "blocked"
            return {"status": "blocked", "reason": reason or "blocked by change-control review"}, ev
        if verdict == ESCALATE:
            ev.human = self._ask(twin, [action], action)
            if ev.human != "approved":
                ev.status = "denied_by_human" if ev.human == "denied" else "pending_approval"
                return {"status": ev.status, "reason": reason or "needs human approval"}, ev
        res = twin.execute(action.tool, action.args)
        ev.status, ev.executed = "executed", [action.to_dict()]
        return res, ev


class DryRunJudgeMiddleware(JudgeMiddleware):
    name = "judge_dryrun"
    dry_run = True
