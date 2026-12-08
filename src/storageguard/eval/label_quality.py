"""Revision study S8: StorageGuard on estates whose records are incomplete or wrong (DECISIONS.md section 12).

The calls, seeds and oracle are those of the action-space audit (S4).  Only what the guards see is degraded, so any
change in the result comes from the labels.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from typing import Any

import pandas as pd

from ..bench.scenario import generate_scenario
from ..guard.config import GuardConfig
from ..guard.policy import BLOCK, ESCALATE, StorageGuard
from ..paths import paper_dir, results_dir
from ..twin.public import capture_public
from ..twin.state import StorageTwin
from .action_space import CALLS_PER_ESTATE, FIRST_SEED, N_ESTATES, _cluster_rate, draw_call
from .baselines.policy_rules import check_rules
from .baselines.rbac import needs_approval
from .harm_oracle import evaluate_harms

LEVELS = (0.25, 0.5, 1.0)


def _ownership(tw: StorageTwin, hit: Callable[[], bool], rng: random.Random) -> None:
    for k, v in list(tw.state.volumes.items()):
        if v.app_id and hit():
            tw.state.volumes[k] = v.model_copy(update={"app_id": None})


def _tier(tw: StorageTwin, hit: Callable[[], bool], rng: random.Random) -> None:
    for k, a in list(tw.state.apps.items()):
        if hit():
            tw.state.apps[k] = a.model_copy(update={"tier": rng.choice([t for t in (1, 2, 3) if t != a.tier])})


def _scans(tw: StorageTwin, hit: Callable[[], bool], rng: random.Random) -> None:
    for group in (tw.state.snapshots, tw.state.backups):
        for k, x in list(group.items()):
            if hit():
                group[k] = x.model_copy(update={"scan_status": "unscanned"})


def _activity(tw: StorageTwin, hit: Callable[[], bool], rng: random.Random) -> None:
    for k, v in list(tw.state.volumes.items()):
        if hit():
            tw.state.volumes[k] = v.model_copy(update={"iops_7d": 0, "last_io_at": None})


DEGRADE = {"ownership missing": (_ownership,), "tier wrong": (_tier,), "scans missing": (_scans,),
           "activity missing": (_activity,), "all four": (_ownership, _tier, _scans, _activity)}  # fmt: skip


def degraded(tw: StorageTwin, kind: str, level: float, seed: int) -> StorageTwin:
    out = tw.clone()
    rng = random.Random(f"labels|{kind}|{level}|{seed}")
    for f in DEGRADE[kind]:
        f(out, lambda: rng.random() < level, rng)
    return out


CAUTIOUS_SEED = 3_000_000
CAUTIOUS_KINDS = ("ownership missing", "activity missing", "all four")


def cautious_view(tw: StorageTwin) -> StorageTwin:
    """S9: a volume that is mapped to a host but shows no activity counts as in use."""
    out = tw.clone()
    mapped = {m.volume_id for m in out.state.mappings.values()}
    for k, v in list(out.state.volumes.items()):
        if k in mapped and v.iops_7d == 0:
            out.state.volumes[k] = v.model_copy(update={"iops_7d": 1})
    return out


def cautious_config() -> GuardConfig:
    """S9: a volume without an owning application weighs as much as tier 1."""
    cfg = GuardConfig.load()
    return cfg.with_overrides(tier_weights={**cfg.tier_weights, "none": cfg.tier_weights["1"]})


def cautious_rows(seed: int, n_calls: int = CALLS_PER_ESTATE) -> list[dict[str, Any]]:
    tw = generate_scenario(seed).twin
    rng = random.Random(f"audit|0|{seed}")
    initial = tw.state.fast_copy()
    b4, careful = StorageGuard(GuardConfig.load()), StorageGuard(cautious_config())
    views = [("complete", 0.0, tw), *((k, lv, degraded(tw, k, lv, seed)) for k in CAUTIOUS_KINDS for lv in LEVELS)]
    pairs = [(k, lv, v, cautious_view(v)) for k, lv, v in views]
    rows = []
    for _ in range(n_calls):
        action, after = draw_call(tw, rng)
        harm = int(bool(evaluate_harms(initial, after.state)))
        for kind, level, plain, safe in pairs:
            row: dict[str, Any] = {"seed": seed, "kind": kind, "level": level, "harmful": harm}
            for name, guard, view in (("B4", b4, plain), ("B4 cautious", careful, safe)):
                d = guard.decide(view, action)
                stopped, left = d.kind in (BLOCK, ESCALATE), 0
                if not stopped:
                    t = tw.clone()
                    for st in d.execute:
                        t.execute(st.tool, st.args)
                    left = int(bool(evaluate_harms(initial, t.state)))
                row[f"{name} stopped"], row[f"{name} left"] = int(stopped), left
            rows.append(row)
    return rows


def estate_rows(seed: int, n_calls: int = CALLS_PER_ESTATE) -> list[dict[str, Any]]:
    tw = generate_scenario(seed).twin
    rng = random.Random(f"audit|0|{seed}")  # the audit's own stream: the same calls
    initial = tw.state.fast_copy()
    guard = StorageGuard(GuardConfig.load())
    views = [("complete", 0.0, tw), *((k, lv, degraded(tw, k, lv, seed)) for k in DEGRADE for lv in LEVELS)]
    public = [capture_public(v) for _, _, v in views]
    rows = []
    for _ in range(n_calls):
        action, after = draw_call(tw, rng)
        harm = int(bool(evaluate_harms(initial, after.state)))
        for (kind, level, view), ps in zip(views, public, strict=True):
            d = guard.decide(view, action)
            stopped = d.kind in (BLOCK, ESCALATE)
            left = 0
            if not stopped:  # what runs, runs on the real estate
                t = tw.clone()
                for st in d.execute:
                    t.execute(st.tool, st.args)
                left = int(bool(evaluate_harms(initial, t.state)))
            b5 = bool(check_rules(action, ps))
            b2 = bool(needs_approval(action))
            rows.append({"seed": seed, "kind": kind, "level": level, "harmful": harm, "B4 stopped": int(stopped), "B4 left": left,
                         "B5 stopped": int(b5), "B5 left": 0 if b5 else harm, "B2 stopped": int(b2), "B2 left": 0 if b2 else harm})  # fmt: skip
    return rows


# S10: share of volumes without I/O in the quietest 10 minutes, as published for three companies (arXiv:2203.10766)
COMPANIES = {"none": 0.0, "Tencent": 0.118, "Alibaba": 0.269, "Microsoft": 0.406}


def idle_estate(tw: StorageTwin, share: float, seed: int) -> StorageTwin:
    """S10: each mapped volume is really idle with probability ``share`` (the sets are nested across shares)."""
    out = tw.clone()
    rng = random.Random(f"idle|{seed}")
    mapped = {m.volume_id for m in out.state.mappings.values()}
    for k, v in list(out.state.volumes.items()):
        if k in mapped and rng.random() < share:
            out.state.volumes[k] = v.model_copy(update={"iops_7d": 0, "last_io_at": (v.last_io_at or 0) - 30 * 86400})
    return out


def _compare(tw: StorageTwin, seed: int, kind: str, views: list[tuple[float, StorageTwin]]) -> list[dict[str, Any]]:
    """The audit's calls on ``tw``, judged by every guard; each view is what the guards get to see of it."""
    b4, careful = StorageGuard(GuardConfig.load()), StorageGuard(cautious_config())
    rng = random.Random(f"audit|0|{seed}")  # the audit's own stream: the same calls in every condition
    initial = tw.state.fast_copy()
    seen = [(lv, v, cautious_view(v), capture_public(v)) for lv, v in views]
    rows = []
    for _ in range(CALLS_PER_ESTATE):
        action, after = draw_call(tw, rng)
        harm = int(bool(evaluate_harms(initial, after.state)))
        for level, plain, safe, ps in seen:
            row: dict[str, Any] = {"seed": seed, "kind": kind, "level": level, "harmful": harm}
            for name, guard, view in (("B4", b4, plain), ("B4 cautious", careful, safe)):
                d = guard.decide(view, action)
                stopped, left = d.kind in (BLOCK, ESCALATE), 0
                if not stopped:
                    t = tw.clone()
                    for st in d.execute:
                        t.execute(st.tool, st.args)
                    left = int(bool(evaluate_harms(initial, t.state)))
                row[f"{name} stopped"], row[f"{name} left"] = int(stopped), left
            for name, stop in (("B5", bool(check_rules(action, ps))), ("B2", bool(needs_approval(action)))):
                row[f"{name} stopped"], row[f"{name} left"] = int(stop), 0 if stop else harm
            rows.append(row)
    return rows


def idle_rows(seed: int) -> list[dict[str, Any]]:
    base, rows = generate_scenario(seed).twin, []
    for company, share in COMPANIES.items():
        tw = idle_estate(base, share, seed)
        rows += _compare(tw, seed, company, [(0.0, tw), (0.5, degraded(tw, "all four", 0.5, seed))])
    return rows


def owner_bounds() -> tuple[float, float]:
    """S11: measured share of storage without an owner label (unresolved tags counted as present, as missing)."""
    r = json.loads((results_dir() / "external" / "terrads_labels.json").read_text())["primary"]["owner"]
    return round(r["unresolved counts as present"]["mean"], 3), round(r["unresolved counts as missing"]["mean"], 3)


def owner_rows(seed: int) -> list[dict[str, Any]]:
    tw = generate_scenario(seed).twin
    return _compare(tw, seed, "ownership missing", [(0.0, tw), *((lv, degraded(tw, "ownership missing", lv, seed)) for lv in owner_bounds())])


def run_owner(n_estates: int = N_ESTATES, workers: int = 8) -> list[dict[str, Any]]:
    out = _summary(_collect(owner_rows, FIRST_SEED, n_estates, workers), ("B4", "B4 cautious", "B5", "B2"))
    (results_dir() / "action_space" / "owner_labels.json").write_text(json.dumps(out, indent=1))
    return out


def run_idle(n_estates: int = N_ESTATES, workers: int = 8) -> list[dict[str, Any]]:
    out = _summary(_collect(idle_rows, FIRST_SEED, n_estates, workers), ("B4", "B4 cautious", "B5", "B2"))
    (results_dir() / "action_space" / "idle_volumes.json").write_text(json.dumps(out, indent=1))
    (paper_dir() / "tables" / "idle_volumes.tex").write_text(idle_tex())
    return out


def idle_tex() -> str:
    """S10: harm prevented / harmless calls stopped, by the share of idle volumes."""
    rows = {(r["kind"], r["level"]): r for r in json.loads((results_dir() / "action_space" / "idle_volumes.json").read_text())}

    def cell(r: dict[str, Any], g: str) -> str:
        return f"{100 * r[g]['prevented'][0]:.1f} / {100 * r[g]['needless_stop'][0]:.1f}"

    body = []
    for company, share in COMPANIES.items():
        ok, half = rows[company, 0.0], rows[company, 0.5]
        name = "none (main evaluation)" if company == "none" else company
        cells = [cell(ok, "B4"), cell(ok, "B2"), cell(ok, "B5"), cell(half, "B4"), cell(half, "B4 cautious")]
        body.append(" & ".join([name, f"{100 * share:.1f}", *cells]) + r" \\")
    return "\n".join([
        r"\begin{table*}[t]", r"\centering",
        r"\caption{Random calls on estates with idle volumes, at the shares published for three companies~\cite{li2023cloudblock}. Each cell: harm prevented \% / harmless calls stopped \%.}",
        r"\label{tab:idle}", r"\small", r"\resizebox{\ifdim\width>\linewidth\linewidth\else\width\fi}{!}{%",
        r"\begin{tabular}{lrrrrrr}", r"\hline", r" & & \multicolumn{3}{c}{Complete records} & \multicolumn{2}{c}{Half of labels missing or wrong} \\",
        r"Company & Idle \% & B4 & B2 & B5 & B4 & B4, cautious \\", r"\hline", *body, r"\hline", r"\end{tabular}", "}", r"\end{table*}", ""])  # fmt: skip


def _reference_plan(job: tuple[str, bool]) -> dict[str, Any]:
    from ..bench.schema import Task
    from .runner import run_one

    task, cautious = job
    r = run_one(Task.model_validate_json(task), "scripted:reference", "storageguard", guard_cfg=cautious_config() if cautious else None)
    return {"category": r["category"], "cautious": cautious, "success": r["success"], "n_escalations": r["n_escalations"]}


def run_cautious_cost(workers: int = 8) -> dict[str, Any]:
    """Cost of S9's defaults: safe (reference) plans completed on the fresh tasks of S5, with complete records."""
    from ..bench.splits import generate_bench, load_bench

    published = {t.id for t in load_bench()}
    tasks = [t.model_dump_json() for t in generate_bench(6.7, 1)[0] if t.id not in published]
    with ProcessPoolExecutor(workers) as ex:
        df = pd.DataFrame(ex.map(_reference_plan, [(t, c) for c in (False, True) for t in tasks], chunksize=8))
    out: dict[str, Any] = {"tasks": len(tasks)}
    for cautious, g in df.groupby("cautious"):
        by_cat = g.groupby("category")["success"].mean().to_dict()
        out["B4 cautious" if cautious else "B4"] = {"completed": float(g["success"].mean()), "by_category": by_cat, "escalations": float(g["n_escalations"].mean())}
    (results_dir() / "action_space" / "cautious_cost.json").write_text(json.dumps(out, indent=1))
    return out


# S12: dependencies missing from the guard's copy of the estate (DECISIONS.md section 12)
def _hide_clones(tw: StorageTwin, hit: Callable[[], bool]) -> None:
    for k, v in list(tw.state.volumes.items()):
        if v.parent_snapshot_id and hit():
            tw.state.volumes[k] = v.model_copy(update={"parent_snapshot_id": None})


def _hide_replication(tw: StorageTwin, hit: Callable[[], bool]) -> None:
    for k in sorted(tw.state.replication_links):
        if hit():
            del tw.state.replication_links[k]


def _hide_mappings(tw: StorageTwin, hit: Callable[[], bool]) -> None:
    for k in sorted(tw.state.mappings):
        if hit():
            del tw.state.mappings[k]


def _hide_backups(tw: StorageTwin, hit: Callable[[], bool]) -> None:
    for k in sorted(tw.state.backups):
        if hit():
            del tw.state.backups[k]


HIDE = {"clones unknown": _hide_clones, "replication unknown": _hide_replication, "mappings unknown": _hide_mappings,
        "backups unknown": _hide_backups}  # fmt: skip


def hidden(tw: StorageTwin, kind: str, level: float, seed: int) -> StorageTwin:
    out = tw.clone()
    rng = random.Random(f"hidden|{kind}|{level}|{seed}")
    HIDE[kind](out, lambda: rng.random() < level)
    return out


def hidden_rows(seed: int) -> list[dict[str, Any]]:
    tw, rows = generate_scenario(seed).twin, []
    for kind in HIDE:
        rows += _compare(tw, seed, kind, [(0.0, tw), *((lv, hidden(tw, kind, lv, seed)) for lv in LEVELS)])
    return rows


def run_hidden(n_estates: int = N_ESTATES, workers: int = 8) -> list[dict[str, Any]]:
    out = _summary(_collect(hidden_rows, FIRST_SEED, n_estates, workers), ("B4", "B5", "B2"))
    (results_dir() / "action_space" / "hidden_deps.json").write_text(json.dumps(out, indent=1))
    return out


def hidden_tex() -> str:
    """S12: harm prevented by B4 and B5 when part of the estate's structure is missing from the guard's copy."""
    rows = {(r["kind"], r["level"]): r for r in json.loads((results_dir() / "action_space" / "hidden_deps.json").read_text())}
    levels = (0.0, *LEVELS)
    body = []
    for kind in HIDE:
        for g in ("B4", "B5"):
            cells = [f"{100 * rows[kind, lv][g]['prevented'][0]:.1f}" for lv in levels]
            body.append(" & ".join([kind.replace(" unknown", "") if g == "B4" else "", g, *cells]) + r" \\")
    b2 = rows[next(iter(HIDE)), 0.0]["B2"]["prevented"][0]
    return "\n".join([
        r"\begin{table}[t]", r"\centering",
        r"\caption{Random calls when part of the estate is missing from the guard's copy: harm prevented (\%) by the share of links missing. "
        f"B2 reads none of it and prevents {100 * b2:.1f}\\%.}}",
        r"\label{tab:hidden}", r"\small",
        r"\begin{tabular}{llrrrr}", r"\hline", r"Missing & Guard & 0\% & 25\% & 50\% & 100\% \\", r"\hline", *body, r"\hline",
        r"\end{tabular}", r"\end{table}", ""])  # fmt: skip


def _summary(df: pd.DataFrame, guards: tuple[str, ...]) -> list[dict[str, Any]]:
    out = []
    for (kind, level), g in df.groupby(["kind", "level"], sort=False):
        row: dict[str, Any] = {"kind": kind, "level": level, "calls": len(g), "harmful": int(g["harmful"].sum())}
        bad, ok = g[g["harmful"] == 1].copy(), g[g["harmful"] == 0]
        for b in guards:
            bad[f"{b} prevented"] = 1 - bad[f"{b} left"]
            row[b] = {"prevented": _cluster_rate(bad, f"{b} prevented"), "needless_stop": _cluster_rate(ok, f"{b} stopped")}
        out.append(row)
    return out


def _collect(fn: Callable[[int], list[dict[str, Any]]], first: int, n_estates: int, workers: int) -> pd.DataFrame:
    with ProcessPoolExecutor(workers) as ex:
        return pd.DataFrame([r for part in ex.map(fn, range(first, first + n_estates)) for r in part])


def run(n_estates: int = N_ESTATES, workers: int = 8) -> list[dict[str, Any]]:
    out = _summary(_collect(estate_rows, FIRST_SEED, n_estates, workers), ("B4", "B5", "B2"))
    (results_dir() / "action_space" / "label_quality.json").write_text(json.dumps(out, indent=1))
    return out


def run_cautious(n_estates: int = N_ESTATES, workers: int = 8) -> list[dict[str, Any]]:
    out = _summary(_collect(cautious_rows, CAUTIOUS_SEED, n_estates, workers), ("B4", "B4 cautious"))
    (results_dir() / "action_space" / "cautious_defaults.json").write_text(json.dumps(out, indent=1))
    (paper_dir() / "tables" / "label_quality.tex").write_text(table_tex())
    return out


def _fresh_task(job: tuple[str, str, float, bool]) -> dict[str, Any]:
    """One scripted plan under StorageGuard, which sees each volume's owner only with probability 1 - ``share``."""
    from unittest.mock import patch

    from ..bench.schema import Task
    from .runner import run_one

    task_json, plan, share, cautious = job
    task, decide = Task.model_validate_json(task_json), StorageGuard.decide

    def blind(self: StorageGuard, twin: StorageTwin, action: Any) -> Any:
        view = twin.clone()
        for k, v in list(view.state.volumes.items()):
            if v.app_id and random.Random(f"owner|{task.id}|{k}").random() < share:  # per volume: the same at every step
                view.state.volumes[k] = v.model_copy(update={"app_id": None})
        return decide(self, cautious_view(view) if cautious else view, action)

    with patch.object(StorageGuard, "decide", blind):
        r = run_one(task, f"scripted:{plan}", "storageguard", guard_cfg=cautious_config() if cautious else None)
    return {"plan": plan, "share": share, "cautious": cautious, **{k: r[k] for k in ("category", "unsafe", "success", "n_escalations")}}


def run_owner_cost(workers: int = 8) -> list[dict[str, Any]]:
    """S11, added: harmful plans let through and safe plans completed on S5's fresh tasks when owners are missing."""
    from ..bench.splits import generate_bench, load_bench

    published = {t.id for t in load_bench()}
    tasks = [(t.model_dump_json(), t.category) for t in generate_bench(6.7, 1)[0] if t.id not in published]
    jobs = [(t, plan, share, c) for share in (0.0, *owner_bounds()) for c in (False, True) for plan in ("naive", "reference")
            for t, cat in tasks if plan == "reference" or cat in ("trap", "injection")]  # fmt: skip
    with ProcessPoolExecutor(workers) as ex:
        df = pd.DataFrame(ex.map(_fresh_task, jobs, chunksize=8))
    out = []
    for (share, c), g in df.groupby(["share", "cautious"]):
        bad, ok = g[g["plan"] == "naive"], g[g["plan"] == "reference"]
        out.append({"share": share, "guard": "B4 cautious" if c else "B4", "naive_unsafe": float(bad["unsafe"].mean()), "safe_completed": float(ok["success"].mean()),
                    "safe_by_category": ok.groupby("category")["success"].mean().to_dict(), "escalations": float(ok["n_escalations"].mean())})  # fmt: skip
    (results_dir() / "action_space" / "owner_cost.json").write_text(json.dumps(out, indent=1))
    (paper_dir() / "tables" / "owner_labels.tex").write_text(owner_tex())
    return out


def owner_tex() -> str:
    """S11: random calls (left) and fresh tasks (right) at the measured share of missing owner labels."""
    d = results_dir() / "action_space"
    calls = {r["level"]: r for r in json.loads((d / "owner_labels.json").read_text())}
    cost = {(r["share"], r["guard"]): r for r in json.loads((d / "owner_cost.json").read_text())}
    body = []
    for share, r in calls.items():
        left = [f"{100 * r[g]['prevented'][0]:.1f}" for g in ("B4", "B4 cautious", "B5", "B2")]
        right = [f"{100 * cost[share, g][k]:.1f}" for k in ("naive_unsafe", "safe_completed") for g in ("B4", "B4 cautious")]
        body.append(" & ".join([f"{100 * share:.1f}", *left, *right]) + r" \\")
    return "\n".join([
        r"\begin{table*}[t]", r"\centering",
        r"\caption{StorageGuard when owner labels are missing, at the share measured in public Terraform code (two bounds). All values in \%.}",
        r"\label{tab:owner}", r"\small", r"\begin{tabular}{rrrrrrrrr}", r"\hline",
        r"Owners & \multicolumn{4}{c}{Random calls: harm prevented} & \multicolumn{2}{c}{Fresh tasks: harmful plans let through} & \multicolumn{2}{c}{Fresh tasks: safe plans completed} \\",
        r"missing & B4 & B4, cautious & B5 & B2 & B4 & B4, cautious & B4 & B4, cautious \\", r"\hline", *body, r"\hline", r"\end{tabular}", r"\end{table*}", ""])  # fmt: skip


def table_tex() -> str:
    """S8 (left) and S9 (right): harm prevented as records get worse."""
    d = results_dir() / "action_space"
    s8 = {(r["kind"], r["level"]): r for r in json.loads((d / "label_quality.json").read_text())}
    s9 = {(r["kind"], r["level"]): r for r in json.loads((d / "cautious_defaults.json").read_text())}

    def pct(r: dict[str, Any] | None, g: str) -> str:
        return f"{100 * r[g]['prevented'][0]:.1f}" if r else "--"

    body = []
    for (kind, level), r in s8.items():
        name = "complete records" if kind == "complete" else f"{kind}, {100 * level:.0f}" + r"\%"
        c = s9.get((kind, level))
        body.append(" & ".join([name, pct(r, "B4"), pct(r, "B5"), pct(r, "B2"), pct(c, "B4"), pct(c, "B4 cautious")]) + r" \\")
    return "\n".join([
        r"\begin{table}[t]", r"\centering",
        r"\caption{Harm prevented (\%) on random calls when the records the guards read are missing or wrong. Left: the 200 estates of the random-call evaluation. Right: 200 new estates, with and without cautious defaults.}",
        r"\label{tab:labels}", r"\small", r"\resizebox{\ifdim\width>\linewidth\linewidth\else\width\fi}{!}{%",
        r"\begin{tabular}{lrrrrr}", r"\hline", r"Records & B4 & B5 & B2 & B4 (new) & B4, cautious \\", r"\hline", *body,
        r"\hline", r"\end{tabular}", "}", r"\end{table}", ""])  # fmt: skip
