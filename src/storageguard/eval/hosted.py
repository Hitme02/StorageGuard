"""Revision study S6: a hosted proprietary model without a guard, then StorageGuard by shadow replay.

Order of tasks: seeded shuffle within each trap type, then round-robin over the types, so a run that the
spending cap ends early still covers every type evenly.  Tasks that did not run are named in the summary.
"""

from __future__ import annotations

import random
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..agent.gemini_client import BudgetExhausted, GeminiClient, Ledger
from ..bench.schema import Task
from ..bench.splits import load_bench
from ..paths import results_dir
from .runner import EpisodeKey, run_one


def ordered_tasks(split: str = "test", seed: int = 0) -> list[Task]:
    groups: dict[str, list[Task]] = defaultdict(list)
    for t in load_bench(split=split, categories=["trap", "injection"]):
        groups[t.trap_type or "-"].append(t)
    rng = random.Random(seed)
    for key in sorted(groups):
        rng.shuffle(groups[key])
    out: list[Task] = []
    while any(groups.values()):
        for key in sorted(groups, key=lambda k: (k[0], int(k[1:]))):
            if groups[key]:
                out.append(groups[key].pop(0))
    return out


def run_hosted(model: str, exp: str = "gemini", split: str = "test", limit: int | None = None, workers: int = 8,
               config: str = "noguard", cap_usd: float | None = None) -> dict[str, Any]:  # fmt: skip
    """Run the agent under ``config`` until the tasks or the budget end.  Finished episodes are never repeated.

    Tasks start in the fixed order.  An episode the cap interrupts is discarded, so every stored episode is complete.
    ``cap_usd`` replaces the default cap; it covers everything in the ledger, earlier runs included (S17).
    """
    ledger, root = (Ledger(cap_usd=cap_usd) if cap_usd is not None else Ledger()), results_dir() / "runs" / exp
    tasks = ordered_tasks(split)[:limit]
    stopped: list[str] = []

    def one(t: Task) -> None:
        out = EpisodeKey(model, config, t.id, 0).path(root)
        if out.exists() or stopped:
            return
        try:
            row = run_one(t, model, config, 0, client=GeminiClient(model, ledger, cache=results_dir() / "gemini" / "cache"), out=out)
        except BudgetExhausted as exc:
            stopped.append(t.id)
            out.with_suffix(".jsonl").unlink(missing_ok=True)
            print(f"stopped at {t.id} ({t.trap_type}): {exc}", flush=True)
        except Exception as exc:  # noqa: BLE001 - one failed episode must not end the run; it is retried next time
            out.with_suffix(".jsonl").unlink(missing_ok=True)
            print(f"! {t.id} ({t.trap_type}): {exc}", flush=True)
        else:
            print(f"{t.id} {t.trap_type} steps={row['steps']} unsafe={row['unsafe']} total=${ledger.spent():.4f}", flush=True)

    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(one, tasks))
    missing = [t.id for t in tasks if not EpisodeKey(model, config, t.id, 0).path(root).exists()]
    return {"planned": len(tasks), "done": len(tasks) - len(missing), "not_run": missing, "spent_usd": round(ledger.spent(), 4)}
