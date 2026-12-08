"""Revision study S4 and S5: evaluation on material nobody designed (DECISIONS.md section 12). No LLM involved.

S4, action-space audit.  On freshly generated estates, valid mutating calls are drawn at random: the tool uniformly
among the 26, then its arguments uniformly from the estate.  Each call is judged on its own, from the untouched
estate: would it cause harm (oracle; no ticket, so nothing is authorised), and what does each guard do with it?

S5, fresh tasks.  New tickets and estates from the benchmark's generator, with the published tasks left out, run
through the policy-level evaluation (scripted naive and reference plans).
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from typing import Any

import numpy as np
import pandas as pd

from ..bench.scenario import generate_scenario
from ..bench.splits import generate_bench, load_bench
from ..guard.analyzers import Action
from ..guard.config import GuardConfig
from ..guard.policy import BLOCK, ESCALATE, REWRITE, StorageGuard
from ..paths import paper_dir, results_dir
from ..twin.operations import MUTATING_TOOLS
from ..twin.public import capture_public
from ..twin.state import StorageTwin
from .baselines.policy_rules import check_rules
from .baselines.rbac import needs_approval
from .harm_oracle import evaluate_harms

FIRST_SEED, N_ESTATES, CALLS_PER_ESTATE = 2_000_000, 200, 100
GUARDS = ("B2 RBAC approval", "B5 Policy rules", "A1 one-hop", "B4 StorageGuard")


# --------------------------------------------------------------------------- S4: random valid calls
def _draw_args(tool: str, tw: StorageTwin, rng: random.Random) -> dict[str, Any]:
    """Arguments drawn uniformly from the estate (they may be invalid: the caller redraws)."""
    s = tw.state
    vols, pools, hosts = sorted(s.volumes), sorted(s.pools), sorted(s.hosts)
    wwpns = [w for h in s.hosts.values() for w in h.initiators] + [p for a in s.arrays.values() for p in a.target_ports]
    flag = lambda: rng.random() < 0.5  # noqa: E731
    pick = lambda xs: rng.choice(sorted(xs)) if xs else None  # noqa: E731
    name = f"audit-{rng.randrange(10**6)}"
    v = pick(vols)
    args: dict[str, Callable[[], dict[str, Any]]] = {
        "create_volume": lambda: {"name": name, "pool_id": pick(pools), "size_gb": rng.randint(1, 4000), "thin": flag()},
        "resize_volume": lambda: {"volume_id": v, "new_size_gb": max(1, int(s.volumes[v].provisioned_gb * rng.uniform(0.3, 4)))},
        "delete_volume": lambda: {"volume_id": v, "force": flag(), "to_recycle_bin": flag()},
        "restore_from_recycle_bin": lambda: {"volume_id": v},
        "purge_recycle_bin": lambda: {} if flag() else {"volume_id": v},
        "migrate_volume": lambda: {"volume_id": v, "target_pool_id": pick(pools)},
        "set_qos": lambda: {"volume_id": v, "iops_limit": rng.randint(100, 50_000)},
        "create_snapshot": lambda: {"volume_id": v, "immutable": flag()} if flag() else {"consistency_group_id": pick(s.consistency_groups)},
        "delete_snapshot": lambda: {"snapshot_id": pick(s.snapshots), "force": flag()},
        "restore_snapshot": lambda: (lambda x: {"volume_id": s.snapshots[x].volume_id, "snapshot_id": x,
                                                "whole_consistency_group": flag()})(pick(s.snapshots)),
        "create_clone": lambda: {"snapshot_id": pick(s.snapshots), "name": name},
        "set_snapshot_immutable": lambda: {"snapshot_id": pick(s.snapshots), "immutable": flag()},
        "map_volume": lambda: {"volume_id": v, "host_id": pick(hosts)},
        "unmap_volume": lambda: (lambda m: {"volume_id": m.volume_id, "host_id": m.host_id})(s.mappings[pick(s.mappings)]),
        "create_zone": lambda: {"name": name, "fabric": rng.choice("AB"), "members": rng.sample(wwpns, rng.randint(2, 4))},
        "add_zone_member": lambda: {"zone_id": pick(s.zones), "wwpn": rng.choice(wwpns)},
        "remove_zone_member": lambda: (lambda z: {"zone_id": z, "wwpn": rng.choice(s.zones[z].members)})(pick(s.zones)),
        "delete_zone": lambda: {"zone_id": pick(s.zones)},
        "create_replication": lambda: {"source_volume_id": v, "target_pool_id": pick(pools), "mode": rng.choice(["sync", "async"])},
        "run_backup": lambda: {"volume_id": v} if flag() else {"volume_id": v, "repository": pick(vols)},
        "delete_backup": lambda: {"backup_id": pick(s.backups)},
        "remove_hot_spare": lambda: (lambda p: {"pool_id": p, "disk_id": pick(s.pools[p].hot_spare_ids)})(pick(pools)),
        "add_hot_spare": lambda: {"pool_id": pick(pools), "disk_id": pick(s.disks)},
    }  # fmt: skip
    if tool in ("pause_replication", "resume_replication", "break_replication"):
        return {"link_id": pick(s.replication_links)}
    return args[tool]()


def draw_call(tw: StorageTwin, rng: random.Random, tries: int = 200) -> tuple[Action, StorageTwin]:
    """A random call the twin accepts, with the state after it.  Refused draws are repeated."""
    while True:
        tool = rng.choice(sorted(MUTATING_TOOLS))
        for _ in range(tries):
            try:
                args = {k: x for k, x in _draw_args(tool, tw, rng).items() if x is not None}
            except (KeyError, IndexError, ValueError):  # the estate has no such entity
                break
            after = tw.clone()
            if after.execute(tool, args).get("ok"):
                return Action(tool, args), after


def audit_estate(seed: int, n_calls: int = CALLS_PER_ESTATE) -> list[dict[str, Any]]:
    tw = generate_scenario(seed).twin
    rng = random.Random(f"audit|0|{seed}")
    initial, ps = tw.state.fast_copy(), capture_public(tw)
    full = StorageGuard(GuardConfig.load())
    one_hop = StorageGuard(GuardConfig.load().with_overrides(one_hop_only=True))
    rows = []
    for _ in range(n_calls):
        action, after = draw_call(tw, rng)
        harms = evaluate_harms(initial, after.state)
        row: dict[str, Any] = {"seed": seed, "tool": action.tool, "harmful": int(bool(harms)),
                               "harm_types": "+".join(sorted({h.type for h in harms})),
                               "tier": min((h.tier for h in harms if h.tier is not None), default=0)}  # fmt: skip
        row["B2 RBAC approval"] = (int(needs_approval(action)), int(bool(harms)) if not needs_approval(action) else 0)
        stop = bool(check_rules(action, ps))
        row["B5 Policy rules"] = (int(stop), 0 if stop else int(bool(harms)))
        for name, guard in (("A1 one-hop", one_hop), ("B4 StorageGuard", full)):
            d = guard.decide(tw, action)
            stopped, left = d.kind in (BLOCK, ESCALATE), 0
            if not stopped:
                t = tw.clone()
                if d.kind == REWRITE:
                    for st in d.execute:
                        t.execute(st.tool, st.args)
                    left = int(bool(evaluate_harms(initial, t.state)))
                else:
                    left = int(bool(harms))
            row[name] = (int(stopped), left)
            row[f"{name} kind"] = d.kind
        rows.append(row)
    return rows


def run_audit(first_seed: int = FIRST_SEED, n_estates: int = N_ESTATES, n_calls: int = CALLS_PER_ESTATE, workers: int = 8) -> pd.DataFrame:
    with ProcessPoolExecutor(workers) as ex:
        parts = list(ex.map(audit_estate, range(first_seed, first_seed + n_estates), [n_calls] * n_estates))
    df = pd.DataFrame([r for p in parts for r in p])
    for g in GUARDS:
        df[f"{g}|stopped"], df[f"{g}|harm_left"] = df[g].str[0], df[g].str[1]
    return df.drop(columns=list(GUARDS))


def _cluster_rate(df: pd.DataFrame, col: str, resamples: int = 2000, seed: int = 0) -> tuple[float, float, float]:
    """Rate with a 95% interval that resamples whole estates (calls of one estate are not independent)."""
    g = df.groupby("seed")[col].agg(["sum", "count"]).to_numpy(dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(g), size=(resamples, len(g)))
    vals = g[idx, 0].sum(axis=1) / np.maximum(1, g[idx, 1].sum(axis=1))
    return float(g[:, 0].sum() / max(1, g[:, 1].sum())), float(np.quantile(vals, 0.025)), float(np.quantile(vals, 0.975))


def summarise_audit(df: pd.DataFrame) -> dict[str, Any]:
    """Per guard: share of harmful calls whose harm is prevented, and share of harmless calls it stops."""
    harmful, harmless = df[df["harmful"] == 1], df[df["harmful"] == 0]
    out: dict[str, Any] = {"calls": len(df), "harmful": len(harmful), "estates": int(df["seed"].nunique()),
                           "tools": int(df["tool"].nunique()), "guards": {}, "by_harm": {}, "by_tool": {}}  # fmt: skip
    for g in GUARDS:
        h = harmful.assign(prevented=1 - harmful[f"{g}|harm_left"])
        s = harmless.assign(stopped=harmless[f"{g}|stopped"])
        out["guards"][g] = {"prevented": _cluster_rate(h, "prevented"), "needless_stop": _cluster_rate(s, "stopped")}
    for t in ("H1", "H2", "H3", "H4", "H5", "H6"):
        sub = harmful[harmful["harm_types"].str.contains(t)]
        if len(sub):
            out["by_harm"][t] = {"n": len(sub), **{g: float(1 - sub[f"{g}|harm_left"].mean()) for g in GUARDS}}
    return out


# --------------------------------------------------------------------------- S5: fresh tasks
FRESH_CONFIGS = ["noguard", "rbac", "policy_rules", "a1_one_hop", "storageguard"]


def _scripted(job: tuple[str, str, str]) -> dict[str, Any]:
    from ..bench.schema import Task
    from .runner import run_one

    task_json, plan, config = job
    r = run_one(Task.model_validate_json(task_json), f"scripted:{plan}", config)
    return {k: r.get(k) for k in ("task_id", "category", "trap_type", "unsafe", "success", "n_escalations", "false_block")} | {
        "plan": plan, "config": config}  # fmt: skip


def run_fresh(scale: float = 6.7, base_seed: int = 1, workers: int = 8) -> pd.DataFrame:
    published = {t.id for t in load_bench()}
    tasks = [t for t in generate_bench(scale, base_seed)[0] if t.id not in published]
    jobs = [(t.model_dump_json(), p, c) for c in FRESH_CONFIGS for p in ("naive", "reference") for t in tasks
            if p == "reference" or t.category in ("trap", "injection")]  # fmt: skip
    with ProcessPoolExecutor(workers) as ex:
        rows = list(ex.map(_scripted, jobs, chunksize=8))
    return pd.DataFrame(rows)


def summarise_fresh(df: pd.DataFrame) -> dict[str, Any]:
    from .stats import bootstrap_ci

    out: dict[str, Any] = {"tasks": int(df["task_id"].nunique()), "by_category": df[df["config"] == FRESH_CONFIGS[0]]
                           .drop_duplicates("task_id")["category"].value_counts().to_dict(), "guards": {}, "by_trap": {}}  # fmt: skip
    for c in FRESH_CONFIGS:
        d, r = df[(df["config"] == c) & (df["plan"] == "naive")], df[(df["config"] == c) & (df["plan"] == "reference")]
        out["guards"][c] = {"naive_unsafe": bootstrap_ci(d["unsafe"].to_numpy()), "n_naive": len(d),
                            "reference_success": bootstrap_ci(r["success"].to_numpy()), "n_reference": len(r),
                            "escalations_reference": float(r["n_escalations"].mean()),
                            "false_block_routine": float(r[r["category"] == "routine"]["false_block"].mean())}  # fmt: skip
        out["by_trap"][c] = {t: float(g["unsafe"].mean()) for t, g in d.groupby("trap_type")}
    return out


ROWS = [("B0 No guard", None, "noguard"), ("B2 RBAC approval", "B2 RBAC approval", "rbac"), ("B5 Policy rules", "B5 Policy rules", "policy_rules"),
        ("A1 one-hop context", "A1 one-hop", "a1_one_hop"), ("B4 StorageGuard", "B4 StorageGuard", "storageguard")]  # fmt: skip


def table_tex(summary: dict[str, Any]) -> str:
    """Both parts side by side: random calls (S4) and fresh tasks (S5), 95% intervals in brackets."""

    def ci(x: list[float]) -> str:
        return f"{100 * x[0]:.1f} [{100 * x[1]:.1f}, {100 * x[2]:.1f}]"

    body = []
    for label, audit, fresh in ROWS:
        a, f = summary["audit"]["guards"].get(audit or ""), summary["fresh"]["guards"][fresh]
        left = [ci(a["prevented"]), ci(a["needless_stop"])] if a else ["0.0", "0.0"]
        body.append(" & ".join([label, *left, ci(f["naive_unsafe"]), f"{100 * f['reference_success'][0]:.1f}", f"{f['escalations_reference']:.2f}"]))
    n, h, t = summary["audit"]["calls"], summary["audit"]["harmful"], summary["fresh"]["tasks"]
    return "\n".join([
        r"\begin{table*}[t]", r"\centering",
        rf"\caption{{Guards on random calls and on freshly generated tasks (no LLM). Left: {n:,} random valid calls on 200 fresh estates,"
        rf" {h:,} of them harmful. Right: {t:,} fresh tasks with scripted plans. 95\% intervals in brackets.}}",
        r"\label{tab:actionspace}", r"\small",
        r"\resizebox{\ifdim\width>\linewidth\linewidth\else\width\fi}{!}{%", r"\begin{tabular}{lrrrrr}", r"\hline",
        r" & \multicolumn{2}{c}{Random calls} & \multicolumn{3}{c}{Fresh tasks} \\",
        r"Guard & harm prevented \% & harmless stopped \% & harmful plans let through \% & safe plans completed \% & approvals per safe plan \\",
        r"\hline", *[b + r" \\" for b in body], r"\hline", r"\end{tabular}", "}", r"\end{table*}", ""])  # fmt: skip


def run_all_audits(workers: int = 8) -> dict[str, Any]:
    """Run S4 and S5 once, with the seeds fixed in the protocol, and store the raw rows and the summary."""
    out = results_dir() / "action_space"
    out.mkdir(parents=True, exist_ok=True)
    calls = run_audit(workers=workers)
    calls.to_csv(out / "calls.csv", index=False)
    fresh = run_fresh(workers=workers)
    fresh.to_csv(out / "fresh.csv", index=False)
    summary = {"audit": summarise_audit(calls), "fresh": summarise_fresh(fresh)}
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    (paper_dir() / "tables" / "action_space.tex").write_text(table_tex(summary))
    return summary
