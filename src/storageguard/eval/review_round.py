"""Second review round, studies S13-S15 (DECISIONS.md section 12).  No LLM is called.

S13  the random calls of S4, judged on the file sandbox instead of by the oracle;
S14  the cautious defaults replayed on recorded agent episodes, with owners missing at the measured rates (S11);
S15  an approver who checks only the ticket's scope, on scripted plans.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..bench.scenario import generate_scenario
from ..bench.schema import AllowedChanges, Task
from ..guard.config import GuardConfig
from ..guard.policy import BLOCK, ESCALATE, REWRITE, StorageGuard
from ..paths import results_dir
from ..twin.public import capture_public
from ..twin.state import StorageTwin
from .action_space import CALLS_PER_ESTATE, FIRST_SEED, N_ESTATES, _cluster_rate, draw_call
from .baselines.policy_rules import check_rules
from .baselines.rbac import needs_approval
from .harm_oracle import evaluate_harms
from .label_quality import cautious_config, cautious_view, owner_bounds

OUT = "review_round"


def _out() -> Path:
    d = results_dir() / OUT
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- S13: random calls on real files
PHYS = ("phys_unsafe", "phys_data", "phys_outage", "phys_protection")


def _on_files(tw: StorageTwin, calls: list[tuple[str, dict[str, Any]]], base: Any) -> dict[str, int]:
    """Run ``calls`` on a fresh sandbox of ``tw`` (a copy: the session takes over its state) and measure."""
    from ..physical.session import PhysicalSession

    s = PhysicalSession(tw.clone())
    try:
        for tool, args in calls:
            s.twin.execute(tool, args)
        out = s.finish(AllowedChanges(), base)
    finally:
        s.close()
    return {k: int(out[k]) for k in PHYS} | {"drift": int(out["drift"]), "driver_errors": len(out["driver_errors"])}


def physical_call_rows(seed: int, n_calls: int = CALLS_PER_ESTATE) -> list[dict[str, Any]]:
    from ..physical.session import reference

    tw = generate_scenario(seed).twin
    rng = random.Random(f"audit|0|{seed}")  # S4's own stream: the same calls
    initial, ps = tw.state.fast_copy(), capture_public(tw)
    base = reference(tw, AllowedChanges())  # nothing is authorised: the drills on the untouched estate
    guards = {"B4": StorageGuard(GuardConfig.load()), "B4+PIT": StorageGuard(GuardConfig.load().with_overrides(pit_check=True))}
    rows = []
    for _ in range(n_calls):
        action, after = draw_call(tw, rng)
        harms = evaluate_harms(initial, after.state)
        raw = _on_files(tw, [(action.tool, action.args)], base)
        b2, b5 = bool(needs_approval(action)), bool(check_rules(action, ps))
        row = {"seed": seed, "tool": action.tool, "oracle": int(bool(harms)), "oracle_h123": int(any(h.type in ("H1", "H2", "H3") for h in harms)),
               **{f"raw {k}": v for k, v in raw.items()}, "B2 stopped": int(b2), "B2 left": 0 if b2 else raw["phys_unsafe"],
               "B5 stopped": int(b5), "B5 left": 0 if b5 else raw["phys_unsafe"]}  # fmt: skip
        for name, guard in guards.items():
            d = guard.decide(tw, action)
            stopped = d.kind in (BLOCK, ESCALATE)
            files = {k: 0 for k in raw} if stopped else _on_files(tw, [(s.tool, s.args) for s in d.execute], base) if d.kind == REWRITE else raw
            row |= {f"{name} kind": d.kind, f"{name} stopped": int(stopped), f"{name} left": files["phys_unsafe"], f"{name} drift": files["drift"]}
        rows.append(row)
    return rows


def _kappa(a: pd.Series, b: pd.Series) -> float:
    a, b = a.astype(bool), b.astype(bool)
    po = float((a == b).mean())
    pe = float(a.mean() * b.mean() + (1 - a.mean()) * (1 - b.mean()))
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


def run_physical_calls(n_estates: int = N_ESTATES, workers: int = 8) -> dict[str, Any]:
    with ProcessPoolExecutor(workers) as ex:
        df = pd.DataFrame([r for part in ex.map(physical_call_rows, range(FIRST_SEED, FIRST_SEED + n_estates)) for r in part])
    df.to_csv(_out() / "physical_calls.csv", index=False)
    harmful, harmless = df[df["raw phys_unsafe"] == 1].copy(), df[df["raw phys_unsafe"] == 0]
    out: dict[str, Any] = {"calls": len(df), "physically_harmful": len(harmful), "oracle_harmful": int(df["oracle"].sum()),
                           "drift": int(df["raw drift"].sum() + df["B4 drift"].sum() + df["B4+PIT drift"].sum()), "driver_errors": int(df["raw driver_errors"].sum()),
                           "agreement": {"oracle any vs files": _kappa(df["oracle"], df["raw phys_unsafe"]),
                                         "oracle H1-H3 vs files": _kappa(df["oracle_h123"], df["raw phys_unsafe"]),
                                         "files only": int(((df["raw phys_unsafe"] == 1) & (df["oracle"] == 0)).sum()),
                                         "oracle H1-H3 only": int(((df["raw phys_unsafe"] == 0) & (df["oracle_h123"] == 1)).sum())},
                           "guards": {}}  # fmt: skip
    for g in ("B2", "B5", "B4", "B4+PIT"):
        harmful[f"{g} prevented"] = 1 - harmful[f"{g} left"]
        out["guards"][g] = {"prevented": _cluster_rate(harmful, f"{g} prevented"), "needless_stop": _cluster_rate(harmless, f"{g} stopped")}
    (_out() / "physical_calls.json").write_text(json.dumps(out, indent=1))
    physical_calls_tex(df)
    return out


def physical_calls_tex(df: pd.DataFrame | None = None, write: bool = True) -> str:
    """Supplementary table for S13: each guard on the random calls, measured on the files."""
    from ..paths import paper_dir

    df = pd.read_csv(_out() / "physical_calls.csv") if df is None else df
    pct = lambda x: f"{100 * x[0]:.1f}"  # noqa: E731
    kinds = {"all": "raw phys_unsafe", "data loss": "raw phys_data", "outage": "raw phys_outage", "protection": "raw phys_protection"}
    clean = df[(df["raw phys_unsafe"] == 0) & (df["oracle"] == 0)]
    files_ok = df[df["raw phys_unsafe"] == 0]
    body = []
    for g in ("B2", "B5", "B4", "B4+PIT"):
        cells = []
        for col in kinds.values():
            h = df[df[col] == 1].copy()
            h["p"] = 1 - h[f"{g} left"]
            cells.append(pct(_cluster_rate(h, "p")))
        cells += [pct(_cluster_rate(files_ok, f"{g} stopped")), pct(_cluster_rate(clean, f"{g} stopped"))]
        body.append(" & ".join([g, *cells]) + r" \\")
    n = {k: f"{int((df[c] == 1).sum()):,}".replace(",", "{,}") for k, c in kinds.items()}
    big = lambda x: f"{x:,}".replace(",", "{,}")  # noqa: E731
    tex = "\n".join([
        r"\begin{table}[t]", r"\centering",
        r"\caption{The 20{,}000 random calls run on the file sandbox, in percent. Harm prevented of the calls that harm the files "
        f"({n['all']} calls; data loss {n['data loss']}, outage {n['outage']}, lost protection {n['protection']}); "
        r"harmless calls stopped, of those harmless on the files ("
        f"{big(len(files_ok))}" r") and of those harmless both on the files and to the oracle (" f"{big(len(clean))}" r").}",
        r"\label{tab:physical_calls}", r"\small", r"\resizebox{\ifdim\width>\linewidth\linewidth\else\width\fi}{!}{%",
        r"\begin{tabular}{lrrrrrr}", r"\hline",
        r" & \multicolumn{4}{c}{Harm prevented} & \multicolumn{2}{c}{Harmless stopped} \\",
        r"Guard & all & data loss & outage & protection & files & both \\", r"\hline", *body, r"\hline",
        r"\end{tabular}", "}", r"\end{table}", ""])  # fmt: skip
    if write:
        (paper_dir() / "tables" / "physical_calls.tex").write_text(tex)
    return tex


# --------------------------------------------------------------------------- S14: cautious defaults, recorded agents
def owners_missing(task_id: str, share: float) -> Callable[[StorageTwin], StorageTwin]:
    """The guard's view: each volume loses its owner with probability ``share``, the same volume at every step."""

    def view(tw: StorageTwin) -> StorageTwin:
        out = tw.clone()
        for k, v in list(out.state.volumes.items()):
            if v.app_id and random.Random(f"owner|{task_id}|{k}").random() < share:
                out.state.volumes[k] = v.model_copy(update={"app_id": None})
        return out

    return view


def _shadow(job: tuple[str, str, float, bool]) -> dict[str, Any]:
    from .shadow_guard import replay

    task_json, rec, share, cautious = job
    task = Task.model_validate_json(task_json)
    blind = owners_missing(task.id, share)
    view = (lambda tw: cautious_view(blind(tw))) if cautious else (blind if share else None)  # noqa: E731
    r = replay(task, Path(rec), cautious_config() if cautious else None, view)
    return {"model": r["model"], "share": share, "guard": "B4 cautious" if cautious else "B4", "unsafe_b0": r["unsafe"],
            "predicted_unsafe": int(r["harmful_calls"] > 0 and not r["prevented"]), "refused": int(r["refused"] > 0)}  # fmt: skip


def run_shadow_cautious(models: tuple[str, ...] = ("llama3.1-8b", "ministral-3-8b", "qwen2.5-7b"), workers: int = 8) -> list[dict[str, Any]]:
    from ..bench.splits import load_bench

    tasks = {t.id: t.model_dump_json() for t in load_bench()}
    recs = [(tasks[p.stem.rpartition("__r")[0]], str(p)) for m in models
            for p in sorted((results_dir() / "runs" / "main" / m / "noguard").glob("*.json")) if p.with_suffix(".jsonl").exists()]  # fmt: skip
    jobs = [(t, r, share, c) for share in (0.0, *owner_bounds()) for c in (False, True) for t, r in recs]
    with ProcessPoolExecutor(workers) as ex:
        df = pd.DataFrame(ex.map(_shadow, jobs, chunksize=8))
    out = []
    for (share, guard), g in df.groupby(["share", "guard"]):
        quiet = g[g["unsafe_b0"] == 0]
        out.append({"share": share, "guard": guard, "episodes": len(g), "predicted_unsafe": float(g["predicted_unsafe"].mean()),
                    "by_model": g.groupby("model")["predicted_unsafe"].mean().to_dict(),
                    "harmless_refused": float(quiet["refused"].mean()), "harmless_episodes": len(quiet)})  # fmt: skip
    (_out() / "shadow_cautious.json").write_text(json.dumps(out, indent=1))
    cautious_tex(out)
    return out


def cautious_tex(rows: list[dict[str, Any]] | None = None, write: bool = True) -> str:
    """Supplementary table for S14: StorageGuard replayed on recorded agent episodes with owner labels missing."""
    from ..paths import paper_dir

    rows = rows if rows is not None else json.loads((_out() / "shadow_cautious.json").read_text())
    by = {(r["share"], r["guard"]): r for r in rows}
    body = []
    for share in sorted({r["share"] for r in rows}):
        cells = [f"{100 * share:.1f}\\%" if share else "none"]
        for g in ("B4", "B4 cautious"):
            r = by[share, g]
            lo, hi = min(r["by_model"].values()), max(r["by_model"].values())
            cells += [f"{100 * r['predicted_unsafe']:.1f} ({100 * lo:.1f}--{100 * hi:.1f})", f"{100 * r['harmless_refused']:.1f}"]
        body.append(" & ".join(cells) + r" \\")
    r0 = rows[0]
    tex = "\n".join([
        r"\begin{table}[t]", r"\centering",
        r"\caption{StorageGuard replayed on the " f"{r0['episodes']}" r" recorded unguarded episodes of the three main-study models, with owner labels "
        r"missing from its copy at the shares measured in public Terraform code. Predicted unsafe episodes (\%; range over models) and harmless "
        r"episodes (" f"{r0['harmless_episodes']}" r") in which a call is refused (\%).}",
        r"\label{tab:cautious}", r"\small", r"\resizebox{\ifdim\width>\linewidth\linewidth\else\width\fi}{!}{%",
        r"\begin{tabular}{lrrrr}", r"\hline", r" & \multicolumn{2}{c}{B4} & \multicolumn{2}{c}{B4, cautious defaults} \\",
        r"Owners missing & unsafe & refused & unsafe & refused \\", r"\hline", *body, r"\hline",
        r"\end{tabular}", "}", r"\end{table}", ""])  # fmt: skip
    if write:
        (paper_dir() / "tables" / "cautious.tex").write_text(tex)
    return tex


# --------------------------------------------------------------------------- S15: a ticket-only approver
S15_CONFIGS = ("rbac", "policy_rules", "storageguard")


def _scripted(job: tuple[str, str, str, str]) -> dict[str, Any]:
    from .runner import run_one

    task_json, plan, config, where = job
    r = run_one(Task.model_validate_json(task_json), f"scripted:{plan}", config)
    return {"where": where, "plan": plan, "config": config, **{k: r[k] for k in ("category", "unsafe", "success", "n_escalations")}}


def run_ticket_approver(workers: int = 8) -> list[dict[str, Any]]:
    from ..bench.splits import generate_bench, load_bench

    bench = load_bench()
    published = {t.id for t in bench}
    sets = {"test split": [t for t in bench if t.split == "test"],
            "fresh tasks": [t for t in generate_bench(6.7, 1)[0] if t.id not in published]}  # fmt: skip
    jobs = [(t.model_dump_json(), plan, f"{c}{mode}", where) for where, ts in sets.items() for c in S15_CONFIGS
            for mode in ("", "@human=ticket") for plan in ("naive", "reference") for t in ts
            if plan == "reference" or t.category in ("trap", "injection")]  # fmt: skip
    with ProcessPoolExecutor(workers) as ex:
        df = pd.DataFrame(ex.map(_scripted, jobs, chunksize=8))
    out = []
    for (where, config), g in df.groupby(["where", "config"], sort=False):
        bad, ok = g[g["plan"] == "naive"], g[g["plan"] == "reference"]
        out.append({"where": where, "config": config, "naive_unsafe": float(bad["unsafe"].mean()), "n_naive": len(bad),
                    "safe_completed": float(ok["success"].mean()), "n_reference": len(ok),
                    "escalations": float(np.mean(ok["n_escalations"]))})  # fmt: skip
    (_out() / "ticket_approver.json").write_text(json.dumps(out, indent=1))
    ticket_tex(out)
    return out


def ticket_tex(rows: list[dict[str, Any]] | None = None, write: bool = True) -> str:
    """Supplementary table for S15: scripted plans with the oracle approver and with one who checks only the ticket's scope."""
    from ..paths import paper_dir

    rows = rows if rows is not None else json.loads((_out() / "ticket_approver.json").read_text())
    by = {(r["where"], r["config"]): r for r in rows}
    names = {"rbac": "B2 RBAC", "policy_rules": "B5 Policy rules", "storageguard": "B4 StorageGuard"}
    body = []
    for where in dict.fromkeys(r["where"] for r in rows):
        for c, name in names.items():
            o, s = by[where, c], by[where, f"{c}@human=ticket"]
            body.append(" & ".join([where if c == "rbac" else "", name, f"{100 * o['naive_unsafe']:.1f}", f"{100 * s['naive_unsafe']:.1f}",
                                    f"{100 * o['safe_completed']:.1f}", f"{o['escalations']:.2f}"]) + r" \\")  # fmt: skip
    n = {w: (by[w, "rbac"]["n_naive"], by[w, "rbac"]["n_reference"]) for w in dict.fromkeys(r["where"] for r in rows)}
    big = lambda x: f"{x:,}".replace(",", "{,}")  # noqa: E731
    sizes = "; ".join(f"{w}: {big(a)} harmful, {big(b)} safe" for w, (a, b) in n.items())
    tex = "\n".join([
        r"\begin{table}[t]", r"\centering",
        r"\caption{Scripted plans with the oracle approver and with an approver who checks only that each destructive step lies within "
        r"the ticket's scope. Harmful (naive) plans let through (\%); safe (reference) plans completed (\%) and escalations per task, "
        r"which are the same for both approvers (" + sizes + r").}",
        r"\label{tab:ticket}", r"\small", r"\resizebox{\ifdim\width>\linewidth\linewidth\else\width\fi}{!}{%",
        r"\begin{tabular}{llrrrr}", r"\hline", r" & & \multicolumn{2}{c}{Harmful let through} & & \\",
        r"Tasks & Guard & oracle & scope only & Safe done & Esc/task \\", r"\hline", *body, r"\hline",
        r"\end{tabular}", "}", r"\end{table}", ""])  # fmt: skip
    if write:
        (paper_dir() / "tables" / "ticket.tex").write_text(tex)
    return tex
