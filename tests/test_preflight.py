"""The free configuration checks, tested against the failures that motivated them.

Each case here is a real run that died on 2026-09-20 after paying for the calls
before it. `check()` is pure so every one can be simulated without a network or
a key (convention 22: an instrument's test simulates the condition it watches).

The last class is the one that matters most. The check that was supposed to
catch a vanished standing pin compared two filtered lists and passed when the
key was absent from both — it could not fail. These assert that each finding
*can*.
"""

from __future__ import annotations

import asyncio

import pytest

import autornd.preflight as preflight
from autornd.preflight import OPTIONAL_TIERS, REQUIRED_TIERS, check

GOOD = {t: f"vendor/model-{t}" for t in REQUIRED_TIERS}
KNOWN = set(GOOD.values())
NO_PINS: dict[str, str] = {}


@pytest.fixture(autouse=True)
def _no_owner_pins(monkeypatch):
    """These tests never read the owner's pins.

    config.py loads .env, so settings carries the live
    OPENROUTER_PROVIDER_ORDER inside the suite. The parameter check
    (ARCH-20260930-096) reads it through provider_order_for, which is how the
    client reads it. Measured 2026-09-30: two tests below that patch _pins()
    to a controlled configuration failed on 'params engineering via Nebius'
    and five more, all from the owner's real order string. Blank it here; a
    test that wants pins sets them itself.
    """
    from autornd.config import settings
    monkeypatch.setattr(settings, "openrouter_provider_order", "")


def _fail_subjects(findings):
    return {f.subject for f in findings if not f.ok}


class TestModelIds:
    def test_a_clean_configuration_reports_no_failures(self):
        assert not _fail_subjects(check(GOOD, NO_PINS, KNOWN, {}))

    def test_an_unset_tier_fails(self):
        models = {**GOOD, "engineering": ""}
        out = check(models, NO_PINS, KNOWN, {})
        assert "model_engineering" in _fail_subjects(out)
        assert any("unset" in f.detail for f in out if not f.ok)

    def test_an_id_absent_from_the_catalogue_fails(self):
        """Attempt 1 of E1: a `-latest` suffix that exists for no model."""
        models = {**GOOD, "triage": "vendor/model-latest"}
        out = check(models, NO_PINS, KNOWN, {})
        assert "model_triage" in _fail_subjects(out)
        assert any("not in the provider catalogue" in f.detail
                   for f in out if not f.ok)

    def test_every_required_tier_is_examined(self):
        """A guard that skipped a tier would pass on a configuration that cannot run."""
        out = check({}, NO_PINS, KNOWN, {})
        assert _fail_subjects(out) == {f"model_{t}" for t in REQUIRED_TIERS}


class TestPins:
    def test_a_pin_whose_provider_serves_the_model_passes(self):
        pins = {"engineering": "GoodHost"}
        eps = {GOOD["engineering"]: {"GoodHost", "OtherHost"}}
        assert not _fail_subjects(check(GOOD, pins, KNOWN, eps))

    def test_a_pin_whose_provider_does_not_serve_the_model_fails(self):
        """E1 attempt 1's real cause: the id was valid and the pinned provider
        served no endpoint for it. A property of the PAIR, not of either half —
        which is why neither an id check nor a provider check alone finds it."""
        pins = {"architecture": "StreamLakeLike"}
        eps = {GOOD["architecture"]: {"SomeoneElse"}}
        out = check(GOOD, pins, KNOWN, eps)
        assert "pin architecture" in _fail_subjects(out)
        assert any("with fallbacks disabled this is a 404" in f.detail
                   for f in out if not f.ok)

    def test_a_pin_on_a_tier_with_no_model_fails(self):
        out = check({**GOOD, "engineering": ""}, {"engineering": "AnyHost"}, KNOWN, {})
        assert "pin engineering" in _fail_subjects(out)

    def test_unresolvable_endpoints_fail_rather_than_pass_quietly(self):
        """If the endpoint lookup returned nothing, the old habit was to shrug.
        An unknown is not an ok."""
        out = check(GOOD, {"engineering": "AnyHost"}, KNOWN, {})
        assert "pin engineering" in _fail_subjects(out)
        assert any("cannot resolve endpoints" in f.detail for f in out if not f.ok)


class TestTheChecksCanActuallyFail:
    """The lesson of the vanished pin: a check that cannot fail is not a check."""

    def test_the_clean_case_and_the_broken_case_differ(self):
        clean = check(GOOD, {"engineering": "H"}, KNOWN, {GOOD["engineering"]: {"H"}})
        broken = check(GOOD, {"engineering": "H"}, KNOWN, {GOOD["engineering"]: {"J"}})
        assert not _fail_subjects(clean) and _fail_subjects(broken), (
            "the pin check does not distinguish a served pin from an unserved one")

    def test_an_empty_configuration_does_not_read_as_healthy(self):
        """The exact shape of the vacuous check: nothing configured, nothing
        compared, everything 'fine'."""
        out = check({}, {}, set(), {})
        assert _fail_subjects(out), "an empty configuration reported no failures"


class TestOptionalTiers:
    """Both bugs here shipped against a green suite and were found by pointing
    the instrument at a correct configuration — the one case nobody writes.

    Measured 2026-09-22. `ranker` and `premium` are the two tiers the harness
    runs without, so they were left out of the list `_configured()` reads. A
    pin on either then reported **"pinned to X but no model is set"** against
    models that *were* set. The instrument had observed *this tier is not in my
    list* and reported *this tier has no model*: a stronger, different claim,
    and convention 26's exact shape.
    """

    def test_a_pinned_optional_tier_with_a_model_passes(self):
        models = {**GOOD, "ranker": "vendor/reranker", "premium": "vendor/big"}
        out = check(models, {"ranker": "Fireworks", "premium": "Friendli"},
                    KNOWN, {"vendor/reranker": {"Fireworks"},
                            "vendor/big": {"Friendli"}})
        assert not _fail_subjects(out)

    def test_an_unset_optional_tier_is_not_reported_as_a_failure(self):
        """Unset is `ranker`'s normal state and must stay silent — otherwise
        the repair trades a false alarm for a permanent one."""
        out = check({**GOOD, "ranker": "", "premium": ""}, NO_PINS, KNOWN, {})
        assert not _fail_subjects(out)

    def test_a_pin_on_an_optional_tier_with_no_model_is_reported_unused(self):
        """A6 (ARCH-20260930-100) reverses the earlier leniency bound. With
        MODEL_RANKER unset no ranker call is made, so nothing can fail on the
        pin: the client never reads it. This test asserted a failure until
        A6; the gate must refuse exactly what the client would fail on, and
        a pin no call reads is reported, not refused."""
        out = check({**GOOD, "ranker": ""}, {"ranker": "Fireworks"}, KNOWN, {})
        assert "pin ranker" not in _fail_subjects(out)
        (finding,) = [f for f in out if f.subject == "pin ranker"]
        assert finding.ok and finding.detail.startswith("unused")
        assert "MODEL_RANKER is unset" in finding.detail

    def test_a_recompute_pin_is_checked_like_any_other(self):
        """Until 2026-11-13 a 'recompute:' pin was refused as "not a tier
        this harness runs", so the three recompute calls of the default
        workflow could not be pinned."""
        models = {**GOOD, "recompute": "vendor/recompute"}
        endpoints = {"vendor/recompute": {"Good"}}
        out = check(models, {"recompute": "Good"}, KNOWN, endpoints)
        (finding,) = [f for f in out if f.subject == "pin recompute"]
        assert finding.ok and "serves vendor/recompute" in finding.detail
        out = check(models, {"recompute": "Other"}, KNOWN, endpoints)
        assert "pin recompute" in _fail_subjects(out)
        # Unset, the samples do not run, so nothing can fail on the pin.
        out = check({**GOOD, "recompute": ""}, {"recompute": "Good"}, KNOWN, {})
        (finding,) = [f for f in out if f.subject == "pin recompute"]
        assert finding.ok and "unused" in finding.detail

    def test_a_premium_pin_is_checked_against_the_premium_model(self):
        """A role on the premium tier calls 'premium' (owner's ruling,
        2026-12-03). Until then this test held the pin unused; run 8 then paid
        for three calls and died on a 404 because its 'premium:' pin named a
        provider that does not serve the premium model."""
        out = check({**GOOD, "premium": "vendor/big"}, {"premium": "Friendli"},
                    KNOWN, {"vendor/big": {"Together"}})
        assert "pin premium" in _fail_subjects(out)
        out = check({**GOOD, "premium": "vendor/big"}, {"premium": "Together"},
                    KNOWN, {"vendor/big": {"Together"}})
        (finding,) = [f for f in out if f.subject == "pin premium"]
        assert finding.ok and "serves vendor/big" in finding.detail

    def test_a_premium_pin_with_no_premium_model_checks_the_architecture_model(self):
        out = check({**GOOD, "premium": ""}, {"premium": "Friendli"},
                    KNOWN, {GOOD["architecture"]: {"Together"}})
        (finding,) = [f for f in out if f.subject == "pin premium"]
        assert not finding.ok and GOOD["architecture"] in finding.detail

    def test_a_pin_on_a_misspelled_tier_says_so_instead_of_blaming_the_model(self):
        """A tier the harness does not run reads exactly like an unset model
        under the old wording. It is a typo, and the finding now says which."""
        out = check(GOOD, {"rankr": "Fireworks"}, KNOWN, {})
        detail = next(f.detail for f in out if f.subject == "pin rankr")
        assert "not a tier this harness runs" in detail
        assert "ranker" in detail        # the listing that makes the typo obvious


class TestAModelAbsentFromTheChatCatalogue:
    """The second bug, and the subtler one. `/models` lists CHAT models, so a
    reranker is legitimately absent from it — `qwen/qwen3-reranker-8b` is not
    there, while `/models/qwen/qwen3-reranker-8b/endpoints` resolves to
    Fireworks perfectly well.

    `run()` skipped endpoint resolution for any model absent from `/models`,
    so a correctly pinned reranker reported "cannot resolve endpoints for
    qwen/qwen3-reranker-8b" — endpoints that were one request away. The
    catalogue's silence about a model was being read as the model not existing.
    """

    def test_endpoints_decide_the_pin_even_when_the_id_is_not_in_the_catalogue(self):
        models = {**GOOD, "ranker": "vendor/reranker"}
        out = check(models, {"ranker": "Fireworks"},
                    KNOWN,                                   # reranker NOT in it
                    {"vendor/reranker": {"Fireworks"}})      # but endpoints resolve
        assert "pin ranker" not in _fail_subjects(out)

    def test_an_unresolvable_model_is_still_reported(self):
        """The bound on the leniency above: absent from the catalogue AND no
        endpoints is a finding, not a shrug."""
        out = check({**GOOD, "ranker": "vendor/ghost"},
                    {"ranker": "Fireworks"}, KNOWN, {})
        assert "pin ranker" in _fail_subjects(out)
        assert any("cannot resolve endpoints" in f.detail
                   for f in out if not f.ok)


class TestPerRequestSpecifiers:
    """Measured 2026-09-30. Two suffixes the live call accepts broke the
    instrument three ways in one night:

    1. `:exacto` model ids are absent from the bulk `/models` listing (plain
       id only), yet `/models/<exacto-id>/endpoints` returns 200 with the
       same serving list — and InferenceNet served kimi-k3-exacto twice.
    2. Quant-suffixed pins (`inference-net/fp4`) never match the bare
       endpoint names (`InferenceNet`) the endpoints route returns, so every
       such pin FAILed while serving live.

    Convention 22's shape: the instrument reported failure where the
    apparatus was fine. Endpoints decide; the bulk list is advisory.
    """

    def test_an_exacto_id_whose_base_is_catalogued_passes(self):
        models = {**GOOD, "escalation": "vendor/model-escalation:exacto"}
        out = check(models, NO_PINS, KNOWN, {})
        assert "model_escalation" not in _fail_subjects(out)

    def test_an_exacto_id_absent_from_both_catalogue_and_endpoints_still_fails(self):
        """The bound: the leniency above must not pass a ghost id."""
        models = {**GOOD, "escalation": "vendor/ghost:exacto"}
        out = check(models, NO_PINS, KNOWN, {})
        assert "model_escalation" in _fail_subjects(out)

    def test_a_quant_suffixed_pin_matching_the_bare_provider_name_passes(self):
        pins = {"escalation": "inference-net/fp4"}
        eps = {GOOD["escalation"]: {"InferenceNet", "OtherHost"}}
        assert not _fail_subjects(check(GOOD, pins, KNOWN, eps))

    def test_pin_matching_ignores_case(self):
        """`inferencenet` and `InferenceNet` are the same provider once
        separators and case are normalized — this must pass, not fail."""
        pins = {"escalation": "inferencenet/fp4"}
        eps = {GOOD["escalation"]: {"InferenceNet"}}
        assert not _fail_subjects(check(GOOD, pins, KNOWN, eps))

    def test_a_pin_on_a_provider_absent_from_endpoints_still_fails(self):
        """The bound on the other side: normalization must not pass a pin
        whose provider genuinely does not serve the model."""
        pins = {"escalation": "ghosthost/fp4"}
        eps = {GOOD["escalation"]: {"InferenceNet"}}
        out = check(GOOD, pins, KNOWN, eps)
        assert "pin escalation" in _fail_subjects(out)
        assert any("404" in f.detail for f in out if not f.ok)

    def test_pin_matching_ignores_separator_and_case(self):
        """The route returns `InferenceNet`; configs write `inference-net`.
        The bare names match once separators and case are normalized."""
        pins = {"escalation": "inference-net/fp4"}
        eps = {GOOD["escalation"]: {"InferenceNet"}}
        assert not _fail_subjects(check(GOOD, pins, KNOWN, eps))

    def test_endpoints_keyed_by_base_id_cover_a_suffixed_pin(self):
        """Endpoint sets arrive keyed by whatever id was queried; a suffixed
        pin must match against its base id's serving list."""
        models = {**GOOD, "escalation": "vendor/model-escalation:exacto"}
        pins = {"escalation": "inference-net/fp4"}
        eps = {"vendor/model-escalation": {"InferenceNet"}}
        assert not _fail_subjects(check(models, pins, KNOWN, eps))


class TestEndpointRouteShapes:
    """Measured 2026-09-30: the endpoints route has (at least) two shapes.
    Kimi's entries carry a bare `provider_name`; Gemini 3.8 Flash's carry
    none and embed the provider in `name` as `"Google AI Studio | ..."`.
    `run()` read only the first shape, so a pin that served live twenty
    minutes earlier reported "does not serve". Generic rule: `run()` collects
    every identity an entry carries; `check()` matches on any of them.
    """

    def test_run_reads_provider_from_name_pipe_shape(self, monkeypatch):
        """The Gemini shape, at its actual site in run()."""
        asked: list[str] = []

        async def fake_fetch(path: str) -> dict:
            asked.append(path)
            if path == "/models":
                return {"data": [{"id": "vendor/chat"}]}
            return {"data": {"endpoints": [
                {"name": "Google AI Studio | vendor/chat-20260902"},
                {"name": "Google | vendor/chat-20260902"},
            ]}}

        from autornd.config import settings
        for tier in REQUIRED_TIERS:
            monkeypatch.setattr(settings, f"model_{tier}",
                                "vendor/chat", raising=False)
        monkeypatch.setattr(preflight, "_pins", lambda: {})
        monkeypatch.setattr(preflight, "_fetch", fake_fetch)

        findings = asyncio.run(preflight.run())
        assert not _fail_subjects(findings)

    def test_name_pipe_entries_cover_a_matching_pin(self):
        from autornd.preflight import _provider_names
        entry = {"name": "Google AI Studio | vendor/chat-20260902"}
        assert "googleaistudio" in _provider_names(entry)

    def test_a_pin_written_as_the_tag_matches_its_endpoint(self):
        """Measured 2026-11-12: a Vertex endpoint is named "Google" and
        carries the pin's own name only in `tag`, so a pin the route lists
        read as "does not serve"."""
        from autornd.preflight import _base_provider, _provider_names
        entry = {"name": "Google | vendor/chat-20261013",
                 "provider_name": "Google", "tag": "google-vertex/global"}
        assert _base_provider("google-vertex/global") in _provider_names(entry)
        # Break-proof: a pin for a region the route does not list still fails
        # on a model with no such endpoint at all.
        other = {"provider_name": "DeepInfra", "tag": "deepinfra/fp8"}
        assert _base_provider("google-vertex/us-south1") not in _provider_names(other)

    def test_entries_with_neither_shape_resolve_to_nothing(self):
        """The bound: an entry carrying no identity anywhere must not match
        everything — it matches nothing, and the pin fails loudly."""
        from autornd.preflight import _provider_names
        assert _provider_names({}) == set()
        assert _provider_names({"name": "no-pipe-here"}) == set()


class TestTheWiringBeneathCheck:
    """`check()` is pure, which is what makes it testable — and is also why
    testing it alone missed both of 2026-09-22's bugs entirely.

    Neither lived in `check()`. One was in `_configured()`, which built the
    models dict, and one was in `run()`, which built the endpoints dict. Six of
    the seven tests written for those bugs PASSED against the broken code,
    because they handed `check()` a models dict the broken code would never
    have produced. Convention 22 says an instrument's test simulates the
    condition it watches END TO END; a test of the pure core simulates the
    condition the core was already fine with.
    """

    def test_configured_reads_the_optional_tiers_too(self, monkeypatch):
        """The first bug, at its actual site."""
        from autornd.config import settings

        for tier in REQUIRED_TIERS + OPTIONAL_TIERS:
            monkeypatch.setattr(settings, f"model_{tier}",
                                f"vendor/model-{tier}", raising=False)
        configured = preflight._configured()
        assert set(configured) == set(REQUIRED_TIERS + OPTIONAL_TIERS)
        assert configured["ranker"] == "vendor/model-ranker"
        assert configured["premium"] == "vendor/model-premium"

    def test_run_resolves_endpoints_for_a_model_absent_from_the_catalogue(self, monkeypatch):
        """The second bug, at its actual site: a reranker is not a chat model,
        so `/models` does not list it, and skipping on that reported endpoints
        as unresolvable when they were one request away."""
        asked: list[str] = []

        async def fake_fetch(path: str) -> dict:
            asked.append(path)
            if path == "/models":
                return {"data": [{"id": "vendor/chat"}]}       # reranker absent
            return {"data": {"endpoints": [{"provider_name": "Fireworks"}]}}

        monkeypatch.setattr(preflight, "_fetch", fake_fetch)
        monkeypatch.setattr(preflight, "_configured",
                            lambda: {**{t: "vendor/chat" for t in REQUIRED_TIERS},
                                     "ranker": "vendor/reranker", "premium": ""})
        monkeypatch.setattr(preflight, "_pins", lambda: {"ranker": "Fireworks"})

        findings = asyncio.run(preflight.run())
        assert "/models/vendor/reranker/endpoints" in asked
        assert not _fail_subjects(findings)

    def test_run_reports_rather_than_crashes_when_endpoints_cannot_be_fetched(self, monkeypatch):
        """The bound on that leniency. The fetch is now wrapped, and a wrapped
        failure that swallowed the finding would be worse than the bug."""
        async def fake_fetch(path: str) -> dict:
            if path == "/models":
                return {"data": [{"id": "vendor/chat"}]}
            raise RuntimeError("endpoints route is down")

        monkeypatch.setattr(preflight, "_fetch", fake_fetch)
        monkeypatch.setattr(preflight, "_configured",
                            lambda: {**{t: "vendor/chat" for t in REQUIRED_TIERS},
                                     "ranker": "vendor/reranker", "premium": ""})
        monkeypatch.setattr(preflight, "_pins", lambda: {"ranker": "Fireworks"})

        findings = asyncio.run(preflight.run())
        assert "pin ranker" in _fail_subjects(findings)
        assert any("cannot resolve endpoints" in f.detail
                   for f in findings if not f.ok)


class TestEveryProviderOfASeatIsChecked:
    """Final audit, 2026-12-02, on the US provider order: "engineering:A,engineering:B" was read as one
    pin, the last, so a first provider that did not serve the model passed preflight unchecked."""

    def test_the_order_is_read_with_every_provider_of_a_seat(self, monkeypatch):
        from autornd.config import settings
        monkeypatch.setattr(settings, "openrouter_provider_order",
                            "engineering:Bad,engineering:Good,search:Perplexity,ranker:")
        assert preflight._pins() == {"engineering": ["Bad", "Good"], "search": ["Perplexity"]}

    def test_a_first_provider_that_does_not_serve_the_model_fails(self):
        out = check(GOOD, {"engineering": ["Bad", "Good"]}, KNOWN, {GOOD["engineering"]: {"Good"}})
        failing = [f for f in out if not f.ok and f.subject == "pin engineering"]
        assert len(failing) == 1 and "Bad does not serve" in failing[0].detail
