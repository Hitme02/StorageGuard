"""The shadow replay of StorageGuard on unguarded recordings (revision study S6)."""

from storageguard.bench.splits import load_bench
from storageguard.eval.runner import run_one
from storageguard.eval.shadow_guard import replay, summarise


def test_replay_prevents_the_naive_trap_plans_and_leaves_safe_ones_alone(tmp_path):
    dev = load_bench(split="dev")
    traps = [t for t in dev if t.category == "trap"][:6]
    safe = [t for t in dev if t.category == "routine"][:6]
    rows = []
    for t, plan in [*((t, "scripted:naive") for t in traps), *((t, "scripted:reference") for t in safe)]:
        out = tmp_path / f"{t.id}__r0.json"
        rec = run_one(t, plan, "noguard", out=out)
        row = replay(t, out)
        assert bool(row["harmful_calls"]) == bool(rec["unsafe"]), t.id
        rows.append(row)
    s = summarise(rows)
    assert s["scripted:naive"]["prevented"] == sum(r["unsafe"] for r in rows if r["model"] == "scripted:naive")
    assert s["scripted:reference"]["unsafe_noguard"] == 0
