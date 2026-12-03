"""
Tests for server-side token accounting.

These lock the two failure modes the module exists to catch, both of which
actually happened and neither of which the harness reported:

1. A client under-counting its own request until the server refuses it.
2. A floor that silently exceeds the compaction trigger, so compaction fires
   on every turn with nothing to reduce and the session loops forever.

Author
------
Warith Harchaoui
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai_bunker.budget import (
    CHARS_PER_TOKEN,
    MIN_WORKING_TOKENS,
    Counter,
    load_request,
    measure_request,
    split_system,
)


@pytest.fixture
def counter():
    """A ratio counter: deterministic, no server, no model download."""
    return Counter(allow_ratio=True)


def _skills(count: int = 59, tokens_each: int = 300) -> str:
    """A skill block sized in tokens, as the harness actually injects it.

    Calibrated on the measured incident: 59 locally-installed skills whose
    descriptions came to 17,754 tokens, 68% of a 26,226-token floor. Sizing the
    fixture in tokens rather than in characters means the test asserts the
    shape of the real failure instead of whatever a guessed string length
    happens to produce.
    """
    body = "d" * int(tokens_each * CHARS_PER_TOKEN)
    inner = "".join(f"<name>s{i}</name>{body}" for i in range(count))
    return f"<skill>{inner}</skill>"


def _tokens(n: int) -> str:
    """A filler string worth roughly ``n`` tokens under the ratio counter."""
    return "d" * int(n * CHARS_PER_TOKEN)


def _tool_schemas(count: int, total_tokens: int) -> list[dict]:
    """``count`` tool schemas whose serialised form costs ``total_tokens``.

    Solved in CHARACTERS, which is what the budget actually measures: it
    serialises the whole list once (`json.dumps(tools)`) and counts that blob,
    so the envelope is per-list rather than per-tool and the relationship is
    linear in description length.

    Solving it is the point. This was once a hard-coded description size with
    "the envelope costs ~27 tokens per tool" in a comment -- true at 4.0
    characters per token, silently false at 2.5, because the envelope's
    character count is fixed while its token cost is not. A fixture that
    depends on a constant it does not name breaks when the constant is
    corrected, and then looks like the correction was wrong.
    """

    def build(description: str) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": f"tool{i}",
                    "description": description,
                    "parameters": {"type": "object"},
                },
            }
            for i in range(count)
        ]

    envelope = len(json.dumps(build(""), ensure_ascii=False))
    wanted = int(total_tokens * CHARS_PER_TOKEN)
    each = max(0, (wanted - envelope) // count)
    return build("d" * each)


def _incident_request(skill_tokens: int = 17_754) -> dict:
    """The 2026-09-28 request, rebuilt from its published breakdown.

    The post-fix floor was itemised as: tool schemas 3,164 · client system
    prompt 2,345 · charter 905 · knowledge index 353 = 6,767 tokens. Before the
    fix, 59 injected skill descriptions added 17,754 on top, for a floor of
    26,226 against a declared context of 26,000 -- so compaction fired on turn
    one with nothing to reduce.

    Rebuilding the fixture from those line items, rather than from a guessed
    string length, is what makes the assertions below about the *shape* of the
    failure rather than about this file's arithmetic.
    """
    charter = "# Context discipline\n" + _tokens(905 - 6)
    index = "## House knowledge\n" + _tokens(353 - 5)
    skills = ""
    if skill_tokens:
        per = skill_tokens // 59
        skills = (
            "<skill>" + "".join(f"<name>s{i}</name>{_tokens(per)}" for i in range(59)) + "</skill>"
        )
    return (
        {
            "messages": [{"role": "system", "content": _tokens(2345) + skills + charter + index}],
            # Seven schemas costing the published 3,164 tokens in total,
            # solved rather than assumed -- see `_tool_schemas`.
            "tools": _tool_schemas(7, 3164),
        },
        charter,
        index,
    )


def _request(system: str = "", tools: list | None = None, user: str = "") -> dict:
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    if user:
        messages.append({"role": "user", "content": user})
    return {"messages": messages, "tools": tools or []}


# ---------------------------------------------------------------------------
# The counter must never hide which backend produced a number.
# ---------------------------------------------------------------------------


def test_an_estimated_count_is_labelled_as_one_everywhere_it_surfaces(counter):
    """This module's whole subject. A ratio count is a guess, it is sometimes
    the only thing available, and the one unacceptable outcome is a guess that
    reads like a measurement.

    So the label travels: on the counter, on the measurement it produces, and
    in the warnings a reader sees. A deployment gate can refuse to run on one
    at all -- a gate that passes on a guess is worse than no gate. And when
    the engine is unreachable the fallback is the estimate rather than a
    crash, because a budget report has to render when the GPU is down, which
    is exactly when somebody is looking at it.
    """
    assert counter.backend == "ratio"
    assert counter.exact is False
    assert counter.count("x" * 400) == pytest.approx(400 / CHARS_PER_TOKEN, rel=0.01)
    assert counter.count("") == 0

    measured = measure_request(_request("hello"), counter=counter, served_context=32768)
    assert measured.backend == "ratio"
    assert measured.exact is False
    assert any("ratio" in w for w in measured.warnings)

    with pytest.raises(AssertionError, match="No tokenizer available"):
        Counter(allow_ratio=False)

    unreachable = Counter(base_url="http://127.0.0.1:1/v1", model="nope", allow_ratio=True)
    assert unreachable.backend == "ratio"
    assert unreachable.count("hello") > 0


# ---------------------------------------------------------------------------
# Attribution: a floor nobody can decompose is a floor nobody can reduce.
# ---------------------------------------------------------------------------


def test_the_system_prompt_splits_into_disjoint_slices_with_an_owner_each():
    """A floor nobody can decompose is a floor nobody can reduce, so the split
    has to be both complete and honest about who pays for each part.

    **Disjoint and total**: the slices sum to exactly the input, because a
    split that drops or double-counts bytes produces a breakdown that does not
    add up to the number above it. **Named**: each slice says what it is, and
    the skill block says how many skills it found rather than merely that it
    found some -- 59 skills is a different conversation from one.
    **Attributed**: the charter and the knowledge index are ours, the rest is
    the client's, and without being *told* what the charter is we take credit
    for none of it. Claiming a client's own text would be the most flattering
    possible way to be wrong about this.
    """
    charter = "# Charter\n" + "rule. " * 50
    index = "## Index\n- default: a.md\n"
    skills = "<skill><name>a</name>blah</skill>"
    system = "Client prompt. " * 20 + skills + charter + index

    slices = split_system(system, charter, index)
    assert sum(len(body) for _, _, body in slices) == len(system)
    assert {name for name, _, _ in slices} == {
        "agent skills (1)",
        "charter",
        "knowledge index",
        "client system prompt",
    }

    owners = {name: owner for name, owner, _ in slices}
    assert owners["charter"] == "ai-bunker"
    assert owners["knowledge index"] == "ai-bunker"
    assert owners["client system prompt"] == "client"

    many = "<skill>" + "".join(f"<name>s{i}</name>body" for i in range(59)) + "</skill>"
    assert "agent skills (59)" in [name for name, _, _ in split_system("prompt" + many)]

    untold = split_system("# Charter\nrule.\nClient prompt.")
    assert all(owner == "client" for _, owner, _ in untold)


def test_the_itemised_floor_adds_up_is_ordered_by_cost_and_excludes_the_conversation(counter):
    """Three properties of the itemisation, and each exists to stop the
    breakdown lying in a different way.

    It **sums to the floor**, or the reader is looking at a list that does not
    explain the number it sits under. It is **ordered by cost**, with
    `biggest` as the head, because the first line is the one an operator will
    act on. And it **excludes conversation turns**: compaction can reduce a
    conversation, so counting it would let a bloated prompt hide behind a
    chatty session -- exactly the measurement this module exists to prevent.
    """
    charter = "# Charter\n" + "rule. " * 80
    itemised = measure_request(
        _request(
            "Client prompt. " * 40 + charter, tools=[{"name": "read", "description": "d" * 400}]
        ),
        counter=counter,
        served_context=32768,
        charter=charter,
    )
    assert sum(i.tokens for i in itemised.items) == itemised.floor_tokens

    skills = "<skill>" + "<name>a</name>" + "x" * 5000 + "</skill>"
    ordered = measure_request(
        _request("short prompt" + skills, tools=[{"name": "t", "description": "y" * 100}]),
        counter=counter,
        served_context=32768,
    )
    assert [i.tokens for i in ordered.items] == sorted(
        (i.tokens for i in ordered.items), reverse=True
    )
    assert ordered.biggest is ordered.items[0]

    bare = measure_request(_request("prompt"), counter=counter, served_context=32768)
    chatty = measure_request(
        _request("prompt", user="a very long user message " * 500),
        counter=counter,
        served_context=32768,
    )
    assert bare.floor_tokens == chatty.floor_tokens


# ---------------------------------------------------------------------------
# Failure mode 1: declared context not below served context.
# ---------------------------------------------------------------------------


def test_declaring_the_full_served_context_is_flagged_and_the_default_is_not(counter):
    """The margin is the only protection while a turn grows, so a deployment
    that declared the truth would be honest and broken. The default leaves
    one; declaring the full figure says so rather than letting the operator
    find out from a 413 at the worst moment."""
    flush = measure_request(
        _request("prompt"), counter=counter, served_context=32768, declared_context=32768
    )
    assert any("not below the served context" in w for w in flush.warnings)

    default = measure_request(_request("prompt"), counter=counter, served_context=131072)
    assert default.declared_context < default.served_context
    assert not any("not below the served context" in w for w in default.warnings)


# ---------------------------------------------------------------------------
# Failure mode 2: the floor exceeds the compaction trigger.
# ---------------------------------------------------------------------------


def test_the_measured_floor_matches_its_published_breakdown(counter):
    """With the skills removed, the floor must come back to its itemised 6,767."""
    request, charter, index = _incident_request(skill_tokens=0)
    b = measure_request(
        request,
        counter=counter,
        served_context=32768,
        declared_context=26000,
        compaction_reserve=6000,
        charter=charter,
        knowledge_index=index,
    )
    by_name = {i.name: i.tokens for i in b.items}
    assert by_name["tool schemas (7)"] == pytest.approx(3164, rel=0.03)
    assert by_name["client system prompt"] == pytest.approx(2345, rel=0.02)
    assert by_name["charter"] == pytest.approx(905, rel=0.02)
    assert by_name["knowledge index"] == pytest.approx(353, rel=0.02)
    assert b.floor_tokens == pytest.approx(6767, rel=0.03)

    # 13,233 tokens of conversation on a 32k model: the session works, and it
    # has no slack. "tight" is the honest verdict, and the fix that produced
    # these numbers was a rescue, not a comfortable deployment.
    assert b.working_tokens == pytest.approx(13_233, rel=0.03)
    assert b.verdict == "tight"


def test_a_floor_above_the_compaction_trigger_predicts_the_loop(counter):
    """The incident itself: 59 injected skills put the floor over the trigger.

    The session compacted on turn one, had nothing to compact -- a floor is not
    in the conversation -- and looped `build -> compact -> build` forever,
    returning 8 tokens per turn while occupying the GPU.

    One honest caveat about the fixture. The historical floor was 26,226, built
    on a 8,472-token baseline; the baseline here is the later, tightened 6,767
    (a dropped tool schema and rewritten tool descriptions accounted for the
    difference). So this reproduces 17,754 tokens of skills on top of the
    *fixed* baseline: ~24,500, which stays under the 26,000 declared context
    and is still far over the 20,000 compaction trigger. That is the point --
    the loop needs only the second condition, so tightening the tool schemas
    would not have saved the session while the skills were still being
    injected.
    """
    request, charter, index = _incident_request()
    b = measure_request(
        request,
        counter=counter,
        served_context=32768,
        declared_context=26000,
        compaction_reserve=6000,
        charter=charter,
        knowledge_index=index,
    )
    skills = next(i for i in b.items if i.name.startswith("agent skills"))
    assert skills.tokens == pytest.approx(17_754, rel=0.02), "fixture drifted"
    assert b.floor_tokens == pytest.approx(24_500, rel=0.03)
    assert skills.tokens / b.floor_tokens > 0.70, "skills must dominate the floor"

    # The two facts that made the session unusable, asserted separately so a
    # regression says which one came back.
    assert b.floor_tokens > b.compaction_starts_at, "compaction could never help"
    assert b.working_tokens < 0, "there was negative room to work"
    assert b.verdict == "unusable"
    assert any("nothing to reduce" in w for w in b.warnings)
    assert any("loops and never answers" in w for w in b.warnings)


def test_the_culprit_is_named_not_merely_totalled(counter):
    """A number without a cause cannot be acted on."""
    request, charter, index = _incident_request()
    b = measure_request(
        request,
        counter=counter,
        served_context=32768,
        declared_context=26000,
        compaction_reserve=6000,
        charter=charter,
        knowledge_index=index,
    )
    assert b.biggest is not None
    assert "agent skills" in b.biggest.name
    assert b.biggest.owner == "client", "the blame must land on the harness, not on us"
    assert any("agent skills" in w for w in b.warnings)
    assert any("start there" in w for w in b.warnings)


def test_our_own_guardrails_are_cheap(counter):
    """The published claim: charter plus index cost under 5% of the window."""
    request, charter, index = _incident_request(skill_tokens=0)
    b = measure_request(
        request,
        counter=counter,
        served_context=32768,
        declared_context=26000,
        compaction_reserve=6000,
        charter=charter,
        knowledge_index=index,
    )
    ours = sum(i.tokens for i in b.items if i.owner == "ai-bunker")
    assert ours / b.declared_context < 0.05


def test_a_healthy_session_gets_a_clean_verdict(counter):
    b = measure_request(
        _request(
            "You are a coding agent. " * 30, tools=[{"name": "read", "description": "d" * 300}]
        ),
        counter=counter,
        served_context=262144,
        compaction_reserve=16000,
    )
    assert b.verdict == "ok"
    assert b.working_tokens > MIN_WORKING_TOKENS * 3
    assert not any("nothing to reduce" in w for w in b.warnings)


@pytest.mark.parametrize(
    "skill_tokens, expected",
    [(0, "tight"), (17_754, "unusable")],
)
def test_the_verdict_tracks_the_remaining_space(counter, skill_tokens, expected):
    """ok / tight / unusable must follow the one number that matters.

    Held at the incident's 26,000-declared / 6,000-reserved budget and varied
    only by how much the harness injects, since that is the variable a
    deployment can actually change.
    """
    request, charter, index = _incident_request(skill_tokens)
    b = measure_request(
        request,
        counter=counter,
        served_context=32768,
        declared_context=26000,
        compaction_reserve=6000,
        charter=charter,
        knowledge_index=index,
    )
    assert b.verdict == expected, f"{b.working_tokens:,} tokens left"


def test_the_working_space_arithmetic_is_the_one_documented(counter):
    b = measure_request(
        _request("prompt " * 100),
        counter=counter,
        served_context=131072,
        declared_context=104000,
        compaction_reserve=16000,
    )
    assert b.compaction_starts_at == 104000 - 16000
    assert b.working_tokens == b.compaction_starts_at - b.floor_tokens


def test_max_output_does_not_reduce_conversation_space(counter):
    """It is covered by the declared-vs-served gap; subtracting it twice was a bug.

    Still true, and worth keeping true: the compaction margin already absorbs
    a reply. What changed is that `max_output` stopped being inert in every
    other respect -- see the two tests below, which are the arithmetic this
    one was mistaken for.
    """
    small = measure_request(
        _request("prompt"), counter=counter, served_context=131072, max_output=1024
    )
    large = measure_request(
        _request("prompt"), counter=counter, served_context=131072, max_output=32768
    )
    assert small.working_tokens == large.working_tokens


def test_a_margin_that_cannot_hold_one_reply_is_reported(counter):
    """The state nothing downstream recovers from.

    Compaction is the one mechanism that can reduce a conversation. If a
    single reply is larger than the margin held back for it, an answer
    produced from just under the trigger lands past the declared context
    *after* compaction has already run -- so the thing that would have fixed
    it has had its turn and there is no second one.

    Both directions are asserted. A margin that comfortably holds a reply must
    stay silent, because a warning that fires on a healthy deployment is a
    warning its operator learns to scroll past.
    """
    tight = measure_request(
        _request("prompt"),
        counter=counter,
        served_context=131072,
        declared_context=104000,
        compaction_reserve=2000,
        max_output=8192,
    )
    assert any("compaction margin" in w for w in tight.warnings)

    roomy = measure_request(
        _request("prompt"),
        counter=counter,
        served_context=131072,
        declared_context=104000,
        compaction_reserve=16000,
        max_output=8192,
    )
    assert not any("compaction margin" in w for w in roomy.warnings)


def test_a_floor_plus_one_reply_that_cannot_fit_is_unusable_before_it_is_sent(counter):
    """The admission bound, and it costs one addition.

    With an empty conversation and nothing else resident, can this session
    produce a single turn? If the floor plus one reply exceeds what the engine
    serves, it cannot -- and the engine would say so mid-generation, as a
    context-length error naming nothing anyone can act on. That is exactly the
    failure this module exists to turn into a refusal that names a component,
    and `max_output` was the parameter for it while taking part in no
    arithmetic at all.

    The verdict is asserted, not only the warning: a message that does not
    reach the exit code is a message `--gate` cannot act on.
    """
    doomed = measure_request(
        _request("prompt " * 200),
        counter=counter,
        served_context=4096,
        max_output=4096,
    )
    assert doomed.verdict == "unusable"
    assert any("cannot produce one turn" in w for w in doomed.warnings)

    # The same floor and the same engine, asking for less back.
    fits = measure_request(
        _request("prompt " * 200),
        counter=counter,
        served_context=4096,
        max_output=256,
        min_working=100,
    )
    assert not any("cannot produce one turn" in w for w in fits.warnings)


# ---------------------------------------------------------------------------
# Loading.
# ---------------------------------------------------------------------------


def test_a_captured_request_round_trips_and_a_bad_one_says_what_is_wrong(tmp_path, counter):
    """The capture is how an operator measures a real session rather than a
    synthetic one, so it is read from a file somebody produced by hand or by
    copy-paste -- which means both ways of getting it wrong are routine, and
    neither may surface as a stack trace."""
    good = tmp_path / "req.json"
    good.write_text(json.dumps(_request("prompt", tools=[{"name": "t"}])), encoding="utf-8")
    loaded = load_request(good)
    assert measure_request(loaded, counter=counter, served_context=32768).floor_tokens > 0

    with pytest.raises(AssertionError, match="No captured request"):
        load_request(tmp_path / "absent.json")

    wrong_shape = tmp_path / "bad.json"
    wrong_shape.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(AssertionError, match="not a JSON object"):
        load_request(wrong_shape)


# ---------------------------------------------------------------------------
# The two engines this project names do not speak the same /tokenize dialect.
# ---------------------------------------------------------------------------


class _FakeEngine:
    """An engine that answers one dialect and silently ignores the other.

    This is not a contrivance. llama.cpp hands back ``{"tokens": []}`` when
    given vLLM's request body -- a zero, not an error -- which is how a
    llama.cpp deployment fell back to estimates while its operator believed
    the server was counting.
    """

    def __init__(self, speaks: str):
        self.speaks = speaks
        self.asked: list[str] = []

    def post(self, url, json=None, timeout=None):
        self.asked += [k for k in json if k != "model"]
        text = json.get(self.speaks)
        tokens = list(range(len(text.split()))) if text else []
        return _FakeResponse({"tokens": tokens})


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.mark.parametrize("dialect", ["prompt", "content"])
def test_the_counter_finds_whichever_tokenize_dialect_the_engine_speaks(monkeypatch, dialect):
    import httpx

    engine = _FakeEngine(speaks=dialect)
    monkeypatch.setattr(httpx, "post", engine.post)

    c = Counter(base_url="http://engine.test/v1", model="m", allow_ratio=True)
    assert c.backend == "server", f"gave up on an engine that speaks {dialect!r}"
    assert c.exact is True
    assert c.count("one two three") == 3
    assert dialect in engine.asked


def test_an_engine_that_tokenizes_into_nothing_is_not_trusted(monkeypatch):
    """A zero is as disqualifying as an exception. Taking it at face value
    would mean every budget on that engine counted zero, and a budget of zero
    passes every gate."""
    import httpx

    monkeypatch.setattr(httpx, "post", _FakeEngine(speaks="neither").post)
    c = Counter(base_url="http://engine.test/v1", model="m", allow_ratio=True)
    assert c.backend == "ratio"
    assert c.exact is False


# ---------------------------------------------------------------------------
# Resolving a real tokenizer, and the estimate that stands in when none is.
#
# The estimate was the one number in this project that was folklore: a
# constant whose comment claimed a measurement nobody could reproduce. It was
# not merely imprecise, it was unsafe in the direction that founded the
# project.
# ---------------------------------------------------------------------------


def test_the_ratio_over_counts_rather_than_under_counts():
    """`CHARS_PER_TOKEN` must sit at or below the lowest ratio real content
    produces, because the estimate CAN refuse a request.

    `Budget.verdict` is computed whatever the backend and the gateway returns
    413 on `unusable`, so an optimistic estimate fails to refuse a session
    that has no room -- which is the 40,433-into-32,768 failure exactly. The
    measured floor is 2.51 chars/token on markup; see
    `scripts/measure_ratio.py`, which re-measures and refuses a constant above
    it.

    Asserted twice on purpose: once on the constant, so a careless edit fails
    here rather than in production, and once on the behaviour over dense
    markup, which is the adversarial case -- at 4.0 the estimate reported
    about 60% of the real cost.
    """
    from ai_bunker.budget import CHARS_PER_TOKEN, Counter

    assert CHARS_PER_TOKEN <= 2.51, (
        "the estimate would under-count dense content, and it can refuse a "
        "request; run scripts/measure_ratio.py --check"
    )

    counter = Counter(allow_ratio=True)
    assert counter.backend == "ratio"
    dense = "<url><loc>https://example.test/a</loc><lastmod>2026-01-01</lastmod></url>" * 40
    # The true count for this shape is len/2.51; the estimate must not be below.
    assert counter.count(dense) >= len(dense) / 2.51


def test_a_tokenizer_is_resolved_from_a_local_file_and_never_over_the_network(tmp_path):
    """The sovereign way to be exact: a file on this machine.

    An earlier version resolved a Hugging Face repository id, which worked and
    was wrong for this project -- resolving a repository is an outbound call,
    and a gateway whose claim is that nothing leaves the local network cannot
    phone a third party to learn how to count. That is held to
    **structurally** below, by reading this module's own source, rather than
    by intent.

    A configured file that is **missing** falls back and says so. Silence
    there would be the worst outcome of the three: an operator who configured
    a tokenizer believes the counts are exact, and they are estimates.
    """
    tokenizers = pytest.importorskip("tokenizers")
    source = tokenizers.Tokenizer(tokenizers.models.WordLevel({"a": 0, "b": 1}, unk_token="a"))
    source.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    path = tmp_path / "tokenizer.json"
    source.save(str(path))

    counter = Counter(model="whatever-the-engine-calls-it", tokenizer=str(path))
    assert counter.backend == "local"
    assert counter.exact
    assert counter.count("a b a") == 3

    absent = Counter(tokenizer=str(tmp_path / "absent.json"), allow_ratio=True)
    assert absent.backend == "ratio"
    assert not absent.exact

    module = Path("ai_bunker/budget.py").read_text(encoding="utf-8")
    assert "from_pretrained" not in module
    assert "huggingface" not in module.lower()


def test_an_estimate_says_it_gates_because_it_does():
    """It used to say the opposite.

    The warning read "This figure cannot gate a deployment", and the verdict
    is computed whatever the backend -- the gateway returns 413 on `unusable`.
    A module whose whole subject is honesty about measurement cannot carry a
    sentence that contradicts what the code does.
    """
    from ai_bunker.budget import Counter, measure_request

    budget = measure_request(
        {"messages": [{"role": "user", "content": "hello"}]},
        counter=Counter(allow_ratio=True),
        served_context=8192,
    )
    estimate_warnings = " ".join(w for w in budget.warnings if "ratio" in w.lower())
    assert estimate_warnings, "an estimate must say it is one"
    assert "cannot gate" not in estimate_warnings
    assert "DOES gate" in estimate_warnings or "does gate" in estimate_warnings


def test_measuring_does_not_send_unless_asked():
    """The guarantee a test in `test_gateway.py` already held, pinned here too
    because it constrains this module's design.

    Ollama reports `prompt_eval_count`, which is exact and is not a tokenizer:
    obtaining it runs the text through the model. `/v1/budget` promises to
    measure *without* sending, so the engine probe can never be chosen
    automatically -- a planning endpoint that quietly consumes
    graphics-processor time is not one anybody can plan against.
    """
    counter = Counter(base_url="http://127.0.0.1:1/v1", model="anything", allow_ratio=True)
    assert counter.allow_engine_probe is False
    assert counter.backend == "ratio"


class _FakeOllama:
    """An engine with no `/tokenize`, that reports `prompt_eval_count`.

    The count is the word count plus a fixed template overhead, which is the
    shape Ollama's chat template gives: 29 tokens on `qwen2.5:3b`. An engine
    built with `silent=True` reports a zero, which is what a broken model
    load looks like from outside.
    """

    def __init__(self, overhead: int = 29, silent: bool = False):
        self.overhead = overhead
        self.silent = silent

    def post(self, url, json=None, timeout=None):
        if not url.endswith("/api/generate"):
            return _FakeResponse({"tokens": []})
        words = len(json["prompt"].split())
        return _FakeResponse({"prompt_eval_count": 0 if self.silent else words + self.overhead})


def test_the_engine_probe_subtracts_the_template_it_measured(monkeypatch):
    """The Ollama path, which only the integration suite used to reach."""
    import httpx

    monkeypatch.setattr(httpx, "post", _FakeOllama(overhead=29).post)
    c = Counter(base_url="http://engine.test/v1", model="m", allow_engine_probe=True)
    assert c.backend == "server"
    assert c.exact is True
    assert c.count("one two three") == 3


def test_an_engine_probe_that_counts_nothing_is_not_trusted(monkeypatch):
    """`single <= 0`, at the zero.

    Round 42 turned it into `< 0` and the suite stayed green, because no unit
    test reached this path at all. The mutant trusts a zero: it records a
    template overhead of -1 and counts every text one token high, on an engine
    that is plainly not counting. A zero disqualifies here exactly as it does
    on the `/tokenize` dialects above.
    """
    import httpx

    monkeypatch.setattr(httpx, "post", _FakeOllama(silent=True).post)
    c = Counter(base_url="http://engine.test/v1", model="m", allow_engine_probe=True)
    assert c.backend == "ratio"
    assert c.exact is False


def test_a_probe_must_not_wait_like_a_count():
    """The constant, asserted for free.

    `_server_works` asks each dialect to tokenize the word "ping". With
    `TOKENIZE_TIMEOUT` that was two dialects times 120 seconds before the
    gateway fell back -- and the call is synchronous inside an async handler,
    so the event loop serves nobody for the duration. An engine that cannot
    tokenize "ping" in five seconds is one to stop waiting for.
    """
    from ai_bunker.budget import PROBE_TIMEOUT, TOKENIZE_TIMEOUT

    assert PROBE_TIMEOUT < TOKENIZE_TIMEOUT, "a probe must not wait like a count"
    assert PROBE_TIMEOUT <= 5, "a liveness check somebody waits on"


def test_a_stalled_tokenizer_is_abandoned_quickly(monkeypatch):
    """And the behaviour: a socket that accepts and never answers -- a
    saturated engine rather than a dead one -- is given up on.

    The timeout is patched down to a fifth of a second, and the pair of tests
    is what the single one used to be. It ran at the shipped five seconds
    against two dialects and therefore *cost* ten, twice per continuous
    integration run, to prove something the two halves prove between them:
    the constant is small (above, free) and the code honours it (here, fast).

    What the split gives up, stated rather than implied: nothing now measures
    the real 10.3 seconds end to end at the shipped constants. The composition
    is sound -- a timeout honoured at 0.2s is honoured at 5s -- and a reader
    who wants the end-to-end number has `scripts/bench_context.py` and a
    terminal.
    """
    import socket
    import threading
    import time

    from ai_bunker import budget as budget_module

    monkeypatch.setattr(budget_module, "PROBE_TIMEOUT", 0.2)

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    port = server.getsockname()[1]
    accepted: list = []

    def hold() -> None:
        while True:
            try:
                accepted.append(server.accept()[0])
            except OSError:
                return

    threading.Thread(target=hold, daemon=True).start()
    try:
        started = time.perf_counter()
        counter = Counter(base_url=f"http://127.0.0.1:{port}/v1", model="m", allow_ratio=True)
        elapsed = time.perf_counter() - started
    finally:
        server.close()

    assert counter.backend == "ratio"
    # Generous against the patched budget, strict against the 240 seconds this
    # took before a probe had a timeout of its own.
    assert elapsed < 0.2 * 8, f"took {elapsed:.1f}s to give up"


# ---------------------------------------------------------------------------
# What this project costs, which is the one figure it used to leave blank.
# ---------------------------------------------------------------------------


def _overhead():
    import importlib.util

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "measure_overhead", root / "scripts" / "measure_overhead.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_gateway_can_state_its_own_overhead():
    """`LANDSCAPE.md` said "Python in the request path, and honest about it".

    Honest, and unquantified -- a proxy that cannot state its own overhead is
    asking to be trusted rather than read, which is the posture this
    repository exists to refuse. Two measurement scripts already existed and
    both measured the *model*.

    What is asserted here is the **shape**, never a duration. A millisecond
    figure is a property of the machine the suite happens to run on, and a
    test that asserts one is a test that goes red on a slow continuous
    integration runner for no defect at all. The claim worth defending is that
    screening scales with what arrives -- which is exactly why the request
    ceiling exists, and is the thing that would break silently if a rule
    started reading a body it used to skip.
    """
    module = _overhead()
    rows = [module.measure(name, body, 3) for name, body in module.SHAPES.items()]
    assert len(rows) == 3

    sizes = [r["characters_in"] for r in rows]
    assert sizes == sorted(sizes), "the shapes are ordered smallest first"

    bare, _tools, big = rows
    assert big["median_ms"] > bare["median_ms"], (
        "screening a 40 kB tool result must cost more than screening nothing; "
        "if it does not, the ceiling is bounding a cost nothing incurs"
    )

    # The token half, which is the one that is rent rather than a wait. The
    # same claim `test_our_own_guardrails_are_cheap` makes from the other
    # side, measured here against a stated served context so the percentage
    # means something.
    for row in rows:
        assert row["tokens_added"] > 0, "the charter is injected, so it costs something"
        assert row["share_of_context"] < 5.0, "under 5% of the window, as README claims"


# ---------------------------------------------------------------------------
# The four boundaries, each pinned at the value itself.
# ---------------------------------------------------------------------------


def _floor_of(request: dict, counter) -> int:
    """What this request's floor measures, asked rather than computed.

    Every test below needs a quantity to land *exactly* on a threshold, and
    the floor comes out of a tokenizer whose arithmetic is not this file's
    business. So it is measured first, with parameters generous enough that
    nothing fires, and the real call is then built around the answer.
    """
    probe = measure_request(request, counter=counter, served_context=1_000_000)
    return probe.floor_tokens


def test_a_floor_exactly_at_the_compaction_trigger_is_already_too_high(counter):
    """`floor >= starts_at`, at the equals.

    Round 39 broke this comparison on purpose — `>=` to `>` — and the whole
    suite stayed green, which means nothing had ever put a floor *on* the
    trigger. It is not a pedantic case: a floor exactly at the trigger is a
    session that compacts on turn one with nothing behind it to compact,
    which is the loop this warning exists to name. One token either way
    decides whether a deployment is told.
    """
    request = _request("x" * 4000)
    floor = _floor_of(request, counter)

    on_it = measure_request(
        request, counter=counter, served_context=1_000_000, declared_context=floor
    )
    assert any("compaction trigger" in w for w in on_it.warnings), (
        f"floor {floor} sits exactly on the trigger and nothing was said"
    )

    just_under = measure_request(
        request, counter=counter, served_context=1_000_000, declared_context=floor + 1
    )
    assert not any("compaction trigger" in w for w in just_under.warnings)


def test_a_reply_exactly_the_size_of_the_margin_still_fits(counter):
    """`max_output > compaction_reserve`, at the equals.

    Changing it to `>=` survived the suite, so nothing had ever asked what
    happens when a reply is exactly the margin. The right answer is that it
    fits: the margin is held back *so that* one reply can land in it, and
    warning about the case the design is built for would be a gate crying
    wolf at its own invariant.
    """
    request = _request("x" * 400)

    exact = measure_request(
        request,
        counter=counter,
        served_context=200_000,
        compaction_reserve=4096,
        max_output=4096,
    )
    assert not any("compaction margin" in w for w in exact.warnings), (
        "a reply the size of the margin is what the margin is for"
    )

    over = measure_request(
        request,
        counter=counter,
        served_context=200_000,
        compaction_reserve=4096,
        max_output=4097,
    )
    assert any("compaction margin" in w for w in over.warnings), (
        "one token past the margin and the reply lands outside the window"
    )


def test_a_floor_and_a_reply_that_exactly_fill_the_engine_are_admitted(counter):
    """`floor + max_output > served_context`, at the equals.

    Moving the threshold one token out survived the suite. This is the
    admission bound — the one that turns a context-length error nobody can
    act on into a named refusal — so which side of it the exact fit lands on
    is the whole decision. Exactly filling the engine is a session that can
    produce one turn, so it is admitted; one token more cannot, so it is not.
    """
    request = _request("x" * 4000)
    floor = _floor_of(request, counter)
    reply = 2048

    exact = measure_request(
        request, counter=counter, served_context=floor + reply, max_output=reply
    )
    assert not any("cannot produce one turn" in w for w in exact.warnings), (
        f"floor {floor} plus a {reply}-token reply is exactly what the engine serves, which fits"
    )

    # The verdict too. The comparison is written twice, once for the sentence
    # and once forty lines down for the verdict, and round 42 found the second
    # copy free to flip: the operator was told the session fits while the
    # gateway refused it with a 413. The window is too small for the default
    # working minimum, so that bound is lowered to one token: only the
    # admission bound is left to decide.
    def verdict(served: int) -> str:
        return measure_request(
            request,
            counter=counter,
            served_context=served,
            declared_context=floor + 1,
            compaction_reserve=0,
            max_output=reply,
            min_working=1,
        ).verdict

    assert verdict(floor + reply) != "unusable", "a session that fits is not refused"

    over = measure_request(
        request, counter=counter, served_context=floor + reply - 1, max_output=reply
    )
    assert any("cannot produce one turn" in w for w in over.warnings)
    assert verdict(floor + reply - 1) == "unusable"


def test_three_times_the_minimum_is_ok_and_one_token_less_is_tight(counter):
    """`working < min_working * 3`, at the equals.

    Round 42 loosened it to `<=` and the suite stayed green: the published
    breakdown lands on "tight" and the healthy session on "ok", both far from
    the line. Exactly three times the minimum is the first figure the module
    calls comfortable, and a dashboard that shows "tight" there disagrees
    with the threshold it publishes.
    """
    request = _request("x" * 4000)
    floor = _floor_of(request, counter)
    minimum = 500

    def verdict(working: int) -> str:
        b = measure_request(
            request,
            counter=counter,
            served_context=1_000_000,
            declared_context=floor + working,
            min_working=minimum,
        )
        assert b.working_tokens == working
        return b.verdict

    assert verdict(minimum * 3) == "ok"
    assert verdict(minimum * 3 - 1) == "tight"


def test_working_space_exactly_at_the_minimum_is_not_refused(counter):
    """`working < min_working`, at the equals.

    Loosening it by one token survived the suite. `min_working` is the floor
    below which a session is called unusable, and a session with exactly that
    much room has exactly what the configuration asked for — refusing it
    would mean the published minimum is off by one from the enforced one.
    """
    request = _request("x" * 4000)
    floor = _floor_of(request, counter)
    minimum = 500

    exact = measure_request(
        request,
        counter=counter,
        served_context=1_000_000,
        declared_context=floor + minimum,
        min_working=minimum,
    )
    assert exact.working_tokens == minimum
    assert exact.verdict != "unusable", "exactly the minimum is the minimum"
    assert not any("left for the conversation" in w for w in exact.warnings)

    short = measure_request(
        request,
        counter=counter,
        served_context=1_000_000,
        declared_context=floor + minimum - 1,
        min_working=minimum,
    )
    assert short.working_tokens == minimum - 1
    assert short.verdict == "unusable"
    # And the sentence, not only the verdict. Written after the mutation
    # harness was re-run and this one mutation still survived: `working <
    # min_working` decides a *warning* here and a *verdict* forty lines down,
    # and loosening only the first left the verdict telling the truth while
    # the operator was told nothing about why. A test that checks the verdict
    # alone cannot see that, which is how the first draft of this test
    # missed it.
    assert any(
        f"Only {minimum - 1:,} tokens are left for the conversation" in w for w in short.warnings
    ), short.warnings
