"""
Tests for the sizing model.

These lock the *claims*, not the implementation. Every number asserted here is
one the documentation states out loud, so a change that quietly invalidates a
published figure fails the suite instead of shipping.

Author
------
Warith Harchaoui
"""

from __future__ import annotations

import pytest

from ai_bunker.sizing import (
    Assumptions,
    find_accelerator,
    find_model,
    kv_gib,
    load_catalog,
    recommend_for_team,
    serve_command,
    sessions_for_team,
    size_machine,
    team_for_sessions,
    weights_gib,
)


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


# ---------------------------------------------------------------------------
# The catalogue is a published artifact: it has to stay well-formed.
# ---------------------------------------------------------------------------


def test_catalog_entries_are_complete(catalog):
    for m in catalog["models"]:
        assert m["id"] and m["role"] in {"code", "vision", "embed"}
        assert m["license"], f"{m['id']} has no licence"
        assert m["weights"], f"{m['id']} has no weight table"
        assert m["recommended_quant"] in m["weights"], (
            f"{m['id']} recommends a quantization it does not list"
        )
        kv = m.get("kv") or {}
        assert "gib_per_1k" in kv or all(k in kv for k in ("layers", "kv_heads", "head_dim")), (
            f"{m['id']} has neither KV geometry nor a measured rate"
        )

    for a in catalog["accelerators"]:
        assert a["vram_gib"] > 0 and a["bandwidth_gbs"] > 0
        assert a.get("batching") in {"vllm", "basic", "none"}, f"{a['id']} must grade its batching"


def test_every_accelerator_is_priced(catalog):
    """Cost per person is a headline figure; an unpriced card makes it a lie."""
    for a in catalog["accelerators"]:
        assert "price_usd" in a, f"{a['id']} has no price"
        assert a["price_usd"] >= 0


# ---------------------------------------------------------------------------
# KV geometry, checked against the figures the documentation publishes.
# ---------------------------------------------------------------------------


def test_the_kv_cache_arithmetic_reproduces_the_figures_the_docs_publish(catalog):
    """Every concurrency number in `docs/SIZING.md` rests on this function, so
    it is checked against the measurements those pages quote rather than
    against itself.

    Both shapes the catalogue carries are exercised: published geometry
    (40 layers x 8 key-value heads x 128 head_dim -> 5.0 GiB at 32k and
    20.0 GiB at 128k) and, where the geometry is unpublished, a measured rate
    per thousand tokens -- about 6 GiB at 256k for the mixture-of-experts
    model. The fp8 relation is exact by construction and worth pinning,
    because halving the storage is what buys the context the gateway serves.
    """
    dense = find_model(catalog, "devstral-small-2-24b")
    assert kv_gib(dense, 32768, "bf16") == pytest.approx(5.0, abs=0.05)
    assert kv_gib(dense, 131072, "bf16") == pytest.approx(20.0, abs=0.1)
    assert kv_gib(dense, 65536, "fp8") == pytest.approx(kv_gib(dense, 65536, "bf16") / 2)

    moe = find_model(catalog, "qwen3-coder-next")
    assert kv_gib(moe, 262144, "fp8") == pytest.approx(6.0, abs=0.3)


def test_weights_follow_the_recommended_quant_and_refuse_an_invented_one(catalog):
    """The default is the quantization this catalogue actually serves at, so a
    plan sized without naming one is sized at the right footprint. A name the
    model has no table for is refused with the names it does have, because the
    realistic mistake is a typo and the fix is seeing the options."""
    m = find_model(catalog, "devstral-small-2-24b")
    assert weights_gib(m) == (25, "fp8")
    assert weights_gib(m, "bf16") == (48, "bf16")
    with pytest.raises(AssertionError, match="bf16"):
        weights_gib(m, "int2")


# ---------------------------------------------------------------------------
# The roofline, validated against published DGX Spark measurements.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "weights_gib_value, measured_tps",
    [
        (16.0, 13.6),  # Qwen3 8B bf16 on a GB10
        (40.0, 4.4),  # Llama 3.1 70B Q4 on a GB10
    ],
)
def test_roofline_brackets_published_spark_measurements(weights_gib_value, measured_tps):
    """The model must not promise more than a real GB10 delivers, nor wildly less.

    Published figures put the Spark at 65-80% of its theoretical roofline. The
    model assumes 70%, so its prediction has to land within that band of the
    measurement -- otherwise every recommendation built on it is suspect.
    """
    from ai_bunker.sizing import GB, GIB, _tps

    predicted = _tps(273.0, 0.70, weights_gib_value * GB / GIB)
    assert 0.80 * measured_tps <= predicted <= 1.30 * measured_tps


def test_moe_active_weights_are_floored_not_taken_at_face_value(catalog):
    """A 3.75%-active model must not be credited with 3.75% of the memory traffic.

    Batching widens the set of experts touched per step, so the floor keeps the
    sizing honest for a shared server.
    """
    from ai_bunker.sizing import active_weights_gib

    m = find_model(catalog, "qwen3-coder-next")
    total, _ = weights_gib(m)
    active = active_weights_gib(m)
    assert active == pytest.approx(total * 0.20)
    assert active > total * m["active_fraction"]


def test_dense_models_read_all_their_weights(catalog):
    from ai_bunker.sizing import active_weights_gib

    m = find_model(catalog, "devstral-small-2-24b")
    assert active_weights_gib(m) == weights_gib(m)[0]


# ---------------------------------------------------------------------------
# Team sizing: the two directions must agree.
# ---------------------------------------------------------------------------


def test_team_size_and_sequence_count_convert_both_ways_without_disagreeing(catalog):
    """`sizing` answers "what does this machine carry" and `recommend` answers
    "what do I buy for N people". They are the same arithmetic read in two
    directions, and they disagree the moment the conversion stops being
    monotone and invertible -- which is a contradiction a reader would find in
    two published tables rather than in a traceback.

    The floor of two is the one deliberate kink: with a single sequence, one
    colleague's long generation blocks the other entirely, so a pair is never
    sized down to one.
    """
    assert sessions_for_team(1) == 1
    for n in (2, 3, 4, 5):
        assert sessions_for_team(n) >= 2, "one long generation must not block a colleague"

    previous = 0
    for n in (1, 2, 5, 10, 30, 100):
        current = sessions_for_team(n)
        assert current >= previous, f"{n} people needed fewer sequences than fewer people"
        previous = current

    for sequences in range(1, 25):
        team = team_for_sessions(sequences)
        assert sessions_for_team(team) <= sequences
        assert sessions_for_team(team + 1) > sequences


def test_sizing_for_the_mean_would_be_optimistic():
    """The documented reason for using a percentile rather than an average."""
    a = Assumptions()
    mean_based = 30 * a.duty_cycle * a.simultaneity
    assert sessions_for_team(30, a) > mean_based


# ---------------------------------------------------------------------------
# Machine sizing.
# ---------------------------------------------------------------------------


def test_a_plan_that_exceeds_the_card_says_so_rather_than_guessing(catalog):
    s = size_machine(accelerator="rtx-4090", catalog=catalog)  # 24 GiB, full plan
    assert s.verdict == "does-not-fit"
    assert s.concurrent_sessions == 0
    assert any("GiB" in w for w in s.warnings)


def test_the_spark_hits_a_bandwidth_wall_not_a_capacity_one(catalog):
    """128 GiB of memory and still unusable: the warning has to name the reason."""
    s = size_machine(accelerator="dgx-spark", catalog=catalog)
    assert s.verdict == "unusable-for-agents"
    assert s.sessions_by_memory > 0, "memory is not what is short here"
    assert s.sessions_by_speed == 0
    assert any("bandwidth wall" in w for w in s.warnings)


def test_moe_beats_dense_on_the_same_card(catalog):
    """The documented inversion: the better model is also the faster one."""
    dense = size_machine(
        accelerator="rtx-pro-5000-72", primary="devstral-small-2-24b", catalog=catalog
    )
    moe = size_machine(
        accelerator="rtx-pro-5000-72",
        primary="qwen3-coder-next",
        with_vision="qwen3-vl-8b",
        catalog=catalog,
    )
    assert moe.single_stream_tps > 2 * dense.single_stream_tps


def test_declared_context_sits_below_served_context(catalog):
    """A client that estimates its own tokens under-counts; the margin absorbs it."""
    s = size_machine(accelerator="rtx-pro-6000-blackwell", catalog=catalog)
    assert s.declared_context < s.served_context
    assert s.declared_context == int(s.served_context * s.assumptions["declared_fraction"])


def test_halving_the_live_context_roughly_doubles_the_sessions(catalog):
    """The published claim that harness discipline is worth hardware."""
    lean = size_machine(
        accelerator="rtx-pro-6000-blackwell",
        assumptions=Assumptions(avg_live_context=32768),
        catalog=catalog,
    )
    fat = size_machine(
        accelerator="rtx-pro-6000-blackwell",
        assumptions=Assumptions(avg_live_context=65536),
        catalog=catalog,
    )
    assert lean.concurrent_sessions >= 2 * fat.concurrent_sessions - 1


def test_a_machine_outside_the_catalogue_is_sized_and_a_misspelled_one_is_named(catalog):
    """Two answers to "this card is not in your catalogue", and which one you
    get depends on how you asked. Given **figures**, it sizes the machine --
    the catalogue is a convenience, not the set of machines that exist. Given
    a **name** it does not know, it refuses and lists the ones it does, since
    a user who typed a card name wrong is one list away from typing it right.
    """
    measured = size_machine(vram_gib=96, bandwidth_gbs=1792, catalog=catalog)
    assert measured.concurrent_sessions > 0
    assert measured.vram_gib == 96

    with pytest.raises(AssertionError, match="dgx-spark"):
        find_accelerator(catalog, "no-such-card")


# ---------------------------------------------------------------------------
# Recommendation.
# ---------------------------------------------------------------------------


def test_a_runtime_without_paged_attention_is_disqualified_by_team_size(catalog):
    """Not by speed, which is the point. An Ollama-class machine can be fast
    and still wrong for a team: without paged attention the sessions queue, so
    the second user waits for the first to finish. That makes it a function of
    how many people share the machine -- fine for a pair, disqualifying at
    thirty -- and irrelevant entirely for a workstation one person uses, which
    is what `shared_server=False` says.
    """
    crowd = [r for r in recommend_for_team(30, catalog=catalog) if r.batching == "basic"]
    assert crowd, "the catalogue should carry at least one Ollama-class machine"
    assert all(r.disqualified and not r.fits for r in crowd)

    pair = recommend_for_team(2, primary="qwen3-coder-next", catalog=catalog)
    assert any(r.fits for r in pair if r.batching == "basic")

    solo = recommend_for_team(30, catalog=catalog, shared_server=False)
    assert not any(r.disqualified for r in solo)


def test_the_recommendation_is_ordered_by_fit_and_then_by_what_the_money_buys(catalog):
    """Two rules, and the second only applies inside the first.

    A card that **fits** outranks one that does not, whatever it costs:
    cheaper and unusable is not a trade. Among those that fit, two machines
    within a few percent are the **same budget decision**, so the one that
    carries more people wins rather than the one that saves a rounding error.
    """
    ordered = recommend_for_team(2, primary="qwen3-coder-next", catalog=catalog)
    fits = [r.fits for r in ordered]
    assert fits == sorted(fits, reverse=True), "a non-fitting card outranked a fitting one"

    recs = recommend_for_team(2, with_vision="qwen3-vl-8b", catalog=catalog)
    winners = [r for r in recs if r.fits]
    assert winners
    best = winners[0]
    cheapest = min(winners, key=lambda r: r.total_usd)
    if best is not cheapest:
        assert best.total_usd <= cheapest.total_usd * 1.15
        assert best.sizing.concurrent_sessions > cheapest.sizing.concurrent_sessions


# ---------------------------------------------------------------------------
# The serve command has to be usable, not merely plausible.
# ---------------------------------------------------------------------------


def test_serve_command_carries_the_tool_call_parser(catalog):
    """Without a tool-call parser a coding agent cannot call a tool at all."""
    s = size_machine(accelerator="rtx-pro-6000-blackwell", catalog=catalog)
    cmd = serve_command(s, catalog=catalog)
    assert "--tool-call-parser" in cmd
    assert "--enable-auto-tool-choice" in cmd
    assert f"--max-model-len {s.served_context}" in cmd
    assert "--kv-cache-dtype fp8" in cmd


def test_serve_command_uses_the_awq_reference_for_awq_models(catalog):
    s = size_machine(
        accelerator="rtx-pro-6000-blackwell", primary="qwen3-coder-next", catalog=catalog
    )
    cmd = serve_command(s, catalog=catalog)
    assert find_model(catalog, "qwen3-coder-next")["awq"] in cmd


# ---------------------------------------------------------------------------
# The two thresholds the command actually prints, at the value itself.
# ---------------------------------------------------------------------------


# The verdict ladder -- `single >= comfort_tps and sessions >= 8` -- is left
# untested at its thresholds, and that is a decision rather than an oversight.
# `single_stream_tps` is published rounded to one decimal, so feeding the
# reported figure back as `comfort_tps` does not land on the unrounded
# comparison the ladder actually makes, and the session count comes out of
# whichever card the catalogue happens to describe. Pinning either would mean
# a test contorted around today's catalogue, which breaks on the next entry
# and gets deleted -- the kind of gate this repository has three comments
# about. The sweep that found it is in the handoff with the command; if the
# ladder ever decides something expensive, expose the unrounded figure first
# and test it then.


def test_a_machine_with_exactly_the_sessions_asked_for_fits(catalog):
    """`concurrent_sessions >= needed`, at the equals.

    This is the whole output of `recommend_for_team`: whether a card is
    offered or struck out. Exactly enough sessions is enough — a
    recommendation that refused the machine sized precisely for the team
    would be telling somebody to buy the next one up for nothing.
    """
    offers = recommend_for_team(team_size=4, catalog=catalog)
    assert offers, "nothing was recommended; this test has nothing to read"

    for offer in offers:
        sizing = offer.sizing
        if offer.fits:
            assert sizing.concurrent_sessions >= offer.sessions_needed, (
                f"{offer.accelerator_id} is offered with {sizing.concurrent_sessions} "
                f"sessions against {offer.sessions_needed} needed"
            )
        elif offer.disqualified is None:
            assert (
                sizing.concurrent_sessions < offer.sessions_needed
                or sizing.verdict == "does-not-fit"
            ), f"{offer.accelerator_id} was struck out with room to spare and no reason"

    exact = [o for o in offers if o.sizing.concurrent_sessions == o.sessions_needed]
    for offer in exact:
        assert offer.fits or offer.disqualified is not None, (
            f"{offer.accelerator_id} carries exactly the {offer.sessions_needed} sessions "
            "asked for and was refused without a reason"
        )


# ---------------------------------------------------------------------------
# Bounds pinned on both sides. A catalogue rarely lands exactly on one, so
# each is set up by hand or read from the helper that holds it.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "single, sessions, verdict",
    [
        (20.0, 8, "comfortable"),
        (19.99, 8, "workable"),
        (20.0, 7, "workable"),
        (12.0, 2, "workable"),
        (11.99, 2, "single-user"),
        (20.0, 1, "single-user"),
        (20.0, 0, "unusable-for-agents"),
    ],
)
def test_every_verdict_bound_is_inclusive(single, sessions, verdict):
    from ai_bunker.sizing import _verdict

    assert _verdict(single, sessions, comfort_tps=20.0) == verdict


def test_a_machine_exactly_at_the_price_tie_is_ranked_by_capacity():
    """Within PRICE_TIE of the cheapest, the machine with more sequences goes
    first; the bound itself is inside, one cent past it is not."""
    from types import SimpleNamespace

    from ai_bunker.sizing import PRICE_TIE, _rank_fitting

    def machine(usd: float, sessions: int):
        return SimpleNamespace(total_usd=usd, sizing=SimpleNamespace(concurrent_sessions=sessions))

    cheap = machine(1000.0, 2)
    at_tie = machine(1000.0 * (1.0 + PRICE_TIE), 9)
    past = machine(1000.0 * (1.0 + PRICE_TIE) + 0.01, 20)
    assert _rank_fitting([past, cheap, at_tie]) == [at_tie, cheap, past]
    assert _rank_fitting([]) == []


def test_a_zero_byte_read_is_infinitely_fast_rather_than_a_crash():
    from ai_bunker.sizing import _tps

    assert _tps(1000.0, 0.7, 0.0) == float("inf")
    assert _tps(1000.0, 0.7, 1.0) < float("inf")


@pytest.mark.parametrize("vram, bandwidth", [(0, 1000), (96, 0)])
def test_a_machine_with_no_memory_or_no_bandwidth_is_refused(vram, bandwidth, catalog):
    with pytest.raises(AssertionError, match="must be positive"):
        size_machine(vram_gib=vram, bandwidth_gbs=bandwidth, catalog=catalog)


def test_fp8_weights_on_a_card_without_fp8_are_warned_about(catalog):
    def warnings(primary: str) -> list[str]:
        return size_machine(
            accelerator="a100-80",
            primary=primary,
            with_vision=None,
            with_embeddings=None,
            catalog=catalog,
        ).warnings

    assert any("no FP8 compute" in w for w in warnings("devstral-small-2-24b"))
    assert not any("no FP8 compute" in w for w in warnings("qwen3-coder-next"))


def _coder(catalog, vram: float, **over):
    return size_machine(
        vram_gib=vram,
        bandwidth_gbs=1000,
        primary="qwen3-coder-next",
        with_vision=None,
        with_embeddings=None,
        catalog=catalog,
        **over,
    )


def test_the_served_context_is_halved_down_to_8192_and_no_further(catalog):
    """A pool too small for even 8,192 tokens still serves 8,192: below that
    an agent cannot work, and the verdict says so rather than the context."""
    assert _coder(catalog, 49.05).served_context == 8192


def test_the_context_warnings_speak_only_when_something_was_given_up(catalog):
    full = _coder(catalog, 60)
    assert full.served_context == find_model(catalog, "qwen3-coder-next")["max_context"]
    assert not any(w.startswith("Serving") for w in full.warnings)

    exact = _coder(catalog, 50)
    assert exact.served_context == Assumptions().avg_live_context
    assert not any(w.startswith("Assumed live context") for w in exact.warnings)


def test_a_session_that_holds_no_context_is_sized_rather_than_divided_by(catalog):
    sized = _coder(catalog, 200, assumptions=Assumptions(avg_live_context=0))
    assert sized.concurrent_sessions == 10_000


@pytest.mark.parametrize(
    "platform, vram, role",
    [("linux", 40, "server"), ("linux", 39, "client"), ("darwin", 80, "client")],
)
def test_a_linux_box_with_forty_gigabytes_is_a_server(platform, vram, role, monkeypatch):
    from ai_bunker import sizing

    info = {
        "platform": platform,
        "cpu": {"model": "cpu", "logical_cores": 8},
        "ram_gb": 64,
        "gpu_vendor": "nvidia",
        "gpus": [{"memory_gb": vram}],
    }
    monkeypatch.setattr(sizing.osh, "hardware_info", lambda: info)
    assert sizing.detect_machine()["role"] == role


def test_no_sessions_serve_nobody():
    from ai_bunker.sizing import _sessions_needed

    assert team_for_sessions(0) == 0
    assert team_for_sessions(1) >= 1
    # Nobody ever decoding needs no sequence, even at the 100th percentile.
    assert _sessions_needed(5, 0.0, 1.0) == 0


def test_basic_batching_is_credible_up_to_its_bound_and_not_past_it(catalog):
    from ai_bunker.sizing import BASIC_BATCHING_MAX_TEAM

    def basic(team: int):
        return [r for r in recommend_for_team(team, catalog=catalog) if r.batching == "basic"]

    assert not any(
        r.disqualified and "Ollama-class" in r.disqualified for r in basic(BASIC_BATCHING_MAX_TEAM)
    )
    assert all("Ollama-class" in (r.disqualified or "") for r in basic(BASIC_BATCHING_MAX_TEAM + 1))


def test_a_card_the_weights_fill_exactly_does_not_fit(catalog):
    """No room left for a single token of KV cache is a plan that does not
    fit, even though the weights themselves do."""
    weights, _ = weights_gib(find_model(catalog, "qwen3-coder-next"))
    exact = _coder(catalog, weights + Assumptions().vram_overhead_gib)
    assert exact.verdict == "does-not-fit"


@pytest.mark.parametrize("team, p", [(2, 0.15), (3, 0.3), (4, 0.03)])
def test_never_more_sequences_than_people_even_at_the_hundredth_percentile(team, p):
    """Summing the binomial terms in floating point can stop a hair under
    1.0, so a quantile of 1.0 is never reached by the sum itself."""
    from ai_bunker.sizing import _sessions_needed

    assert _sessions_needed(team, p, 1.0) == team
