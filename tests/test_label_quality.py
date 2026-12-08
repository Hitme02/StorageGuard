"""Incomplete records (revision study S8): only what the guards see may change, never the estate itself."""

from storageguard.bench.scenario import generate_scenario
from storageguard.eval.label_quality import DEGRADE, cautious_view, degraded


def test_degrading_the_records_leaves_the_real_estate_untouched():
    tw = generate_scenario(1_999_998).twin
    before = tw.state.content_hash()
    for kind in DEGRADE:
        view = degraded(tw, kind, 1.0, seed=1)
        cautious_view(view)
        assert set(view.state.volumes) == set(tw.state.volumes)
    assert tw.state.content_hash() == before
    assert all(v.app_id is None for v in degraded(tw, "ownership missing", 1.0, 1).state.volumes.values())


def test_idle_estate_idles_only_mapped_volumes_and_is_nested():
    from storageguard.bench.scenario import generate_scenario
    from storageguard.eval.label_quality import idle_estate

    tw = generate_scenario(2_000_000).twin
    mapped = {m.volume_id for m in tw.state.mappings.values()}

    def idle(share):
        return {k for k, v in idle_estate(tw, share, 7).state.volumes.items() if v.iops_7d == 0 and tw.state.volumes[k].iops_7d > 0}

    none, some, more, every = idle(0.0), idle(0.2), idle(0.5), idle(1.0)
    assert none == set() and some <= more <= every
    assert every == {k for k in mapped if tw.state.volumes[k].iops_7d > 0}

