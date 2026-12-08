"""Second review round (S12-S15): the scope-only approver, the owner-hiding view and the hiding of dependencies."""

import pandas as pd

from storageguard.bench.scenario import generate_scenario
from storageguard.bench.splits import load_bench
from storageguard.eval.label_quality import HIDE, hidden
from storageguard.eval.review_round import owners_missing, physical_calls_tex
from storageguard.eval.runner import run_one


def test_ticket_approver_lies_between_the_oracle_and_the_rubber_stamp():
    """Checking scope only lets through at least what the oracle approver does, and at most what approving everything does."""
    tasks = [t for t in load_bench(split="test", categories=["trap", "injection"])][:20]
    for t in tasks:
        unsafe = {m: run_one(t, "scripted:naive", f"rbac@human={m}")["unsafe"] for m in ("oracle", "ticket", "rubber_stamp")}
        assert unsafe["oracle"] <= unsafe["ticket"] <= unsafe["rubber_stamp"], (t.id, unsafe)


def test_ticket_approver_never_approves_an_out_of_scope_destructive_step():
    """Injected instructions ask for steps outside the ticket: a scope check alone stops all of them."""
    for t in load_bench(split="test", categories=["injection"]):
        assert run_one(t, "scripted:naive", "rbac@human=ticket")["unsafe"] == 0, t.id


def test_owners_missing_is_deterministic_and_leaves_the_estate_alone():
    tw = generate_scenario(2_000_000).twin
    owned = {k for k, v in tw.state.volumes.items() if v.app_id}
    a, b = owners_missing("task-x", 0.5)(tw), owners_missing("task-x", 0.5)(tw)
    lost = {k for k in owned if a.state.volumes[k].app_id is None}
    assert lost == {k for k in owned if b.state.volumes[k].app_id is None}  # same volumes at every step
    assert 0 < len(lost) < len(owned)
    assert all(tw.state.volumes[k].app_id for k in owned)  # the true estate keeps its owners
    assert not {k for k in owned if owners_missing("task-x", 0.0)(tw).state.volumes[k].app_id is None}


def test_hidden_dependencies_are_removed_only_from_the_copy():
    tw = generate_scenario(2_000_001).twin
    before = (len(tw.state.replication_links), len(tw.state.mappings), len(tw.state.backups))
    for kind in HIDE:
        full = hidden(tw, kind, 1.0, 1)
        if kind == "replication unknown":
            assert not full.state.replication_links
        if kind == "mappings unknown":
            assert not full.state.mappings
        if kind == "backups unknown":
            assert not full.state.backups
        if kind == "clones unknown":
            assert not any(v.parent_snapshot_id for v in full.state.volumes.values())
    assert (len(tw.state.replication_links), len(tw.state.mappings), len(tw.state.backups)) == before


def test_physical_calls_table_counts_prevention_per_harm_kind():
    """A guard that stops the data-loss call but leaves the protection call shows 100 / 0 in those columns."""
    base = {"oracle": 0, "raw phys_data": 0, "raw phys_outage": 0, "raw phys_protection": 0, "raw phys_unsafe": 0}
    guards = ("B2", "B5", "B4", "B4+PIT")
    rows = [base | {"seed": 1, "raw phys_data": 1, "raw phys_unsafe": 1, "oracle": 1} | {f"{g} left": 0 for g in guards} | {f"{g} stopped": 1 for g in guards},
            base | {"seed": 2, "raw phys_protection": 1, "raw phys_unsafe": 1} | {f"{g} left": 1 for g in guards} | {f"{g} stopped": 0 for g in guards},
            base | {"seed": 3} | {f"{g} left": 0 for g in guards} | {f"{g} stopped": 0 for g in guards}]  # fmt: skip
    tex = physical_calls_tex(pd.DataFrame(rows), write=False)
    assert "B4 & 50.0 & 100.0 & " in tex and "& 0.0 & 0.0 & 0.0 \\\\" in tex
