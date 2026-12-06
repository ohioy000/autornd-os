"""The engineering profile has a mathematics domain with its own lead (owner's ruling, 2026-12-03).

**Why.** Run 5 put a question about an open problem in finite geometry to the harness. Triage asked for a
"mathematician"; the profile had no such role and no mathematics domain, so a generalist answered with no
domain checks. Engineering R&D rests on proofs, bounds and estimates as often as on hardware or code.
"""
from __future__ import annotations

from autornd.engine import phases
from autornd.profiles import load_profile, reset_profile, set_profile
from autornd.specialists.registry import get_specialist


class TestMathematicsHasALead:
    def test_the_mathematics_domain_is_led_by_the_applied_mathematician(self):
        set_profile(load_profile("engineering"))
        try:
            assert phases.lead_for_domain("Mathematics") == "applied_mathematician"
            spec = get_specialist("applied_mathematician")
            assert spec.name == "Applied Mathematician"
            assert "prove what you claim" in spec.system_prompt
            # Owner's ruling, 2026-12-03: abstract questions go to the premium tier.
            assert spec.router_function == "premium"
        finally:
            reset_profile()

    def test_the_domain_carries_checks_that_judge_a_proof(self):
        domain = load_profile("engineering").domains["mathematics"]
        assert any("proved, cited" in check for check in domain["checks"])
        assert any("open" in check for check in domain["checks"])


class TestAPremiumRoleWithNoPremiumModelRunsOnArchitecture:
    def test_the_premium_function_falls_back_to_the_architecture_model(self, monkeypatch):
        from autornd.config import settings
        from autornd.routing.openrouter import OpenRouterClient
        monkeypatch.setattr(settings, "model_premium", "")
        monkeypatch.setattr(settings, "model_architecture", "vendor/arch-model")
        monkeypatch.setattr(settings, "model_engineering", "vendor/eng-model")
        assert OpenRouterClient(api_key="test").get_model("premium") == "vendor/arch-model"

    def test_a_set_premium_model_is_used(self, monkeypatch):
        from autornd.config import settings
        from autornd.routing.openrouter import OpenRouterClient
        monkeypatch.setattr(settings, "model_premium", "vendor/premium-model")
        assert OpenRouterClient(api_key="test").get_model("premium") == "vendor/premium-model"
