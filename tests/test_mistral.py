# SPDX-License-Identifier: GPL-3.0-or-later
"""Mistral allowance probe on recorded admin-console responses — no network."""
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiu import notify, routing  # noqa: E402
from aiu.probes import mistral  # noqa: E402


def group(metric, billing, value, usage="vibe", zone="global"):
    return {"billingMetric": metric, "billingGroup": billing, "usageType": usage,
            "apiZone": zone, "serviceTier": "standard", "value": value}


def price(metric, billing, value, event="api_tokens", zone="global", tier="standard"):
    return {"billingMetric": metric, "billingGroup": billing, "eventType": event,
            "apiZone": zone, "serviceTier": tier, "price": value}


# October 2026, Free plan: the dashboard showed "Total Estimated Cost 0.32€".
GROUPS = [
    group("mistral-large-4-0-a", "cached", 1282816),
    group("mistral-large-4-0-a", "input", 207696),
    group("mistral-large-4-0-a", "output", 35099),
    group("mistral-medium-3-5", "cached", 112512),
    group("mistral-medium-3-5", "input", 22603),
    group("mistral-medium-3-5", "output", 2008),
]
# Decoys: same metric priced per audio second, in the EU zone, and at priority tier.
PRICES = [
    price("mistral-medium-3-5", "input", 0.00014166666666666668, event="api_audio_seconds"),
    price("mistral-medium-3-5", "cached", 1.275e-7),
    price("mistral-medium-3-5", "input", 0.000001275),
    price("mistral-medium-3-5", "output", 0.000006375),
    price("mistral-medium-3-5", "input", 0.0000014025, zone="eu"),
    price("mistral-medium-3-5", "input", 0.00000223125, tier="priority"),
    price("mistral-large-4-0-a", "cached", 5.95e-8),
    price("mistral-large-4-0-a", "input", 5.95e-7),
    price("mistral-large-4-0-a", "output", 0.000001785),
]


def test_spend_matches_dashboard():
    spend, unpriced = mistral._mistral_spend(GROUPS, PRICES)
    assert round(spend["vibe"], 2) == 0.32
    assert spend["api"] == 0 and unpriced == 0


def test_api_usage_and_unpriced_groups():
    extra = [group("mistral-medium-3-5", "input", 1_000_000, usage="usage"),
             group("unknown-model", "input", 5, usage="ocr")]
    spend, unpriced = mistral._mistral_spend(GROUPS + extra, PRICES)
    assert spend["api"] == pytest.approx(1.275)
    assert unpriced == 1


CREDITS = {"wallet_amount": 0, "credit_notes_amount": 0, "ongoing_usage_balance": 0, "currency": "EUR",
           "minimum_credits_purchase": 10, "maximum_credits_purchase": 25000}


def fake_trpc(groups, has_more=False, credits=CREDITS):
    def call(proc, payload, cookie):
        if proc == "usage.costBreakdown":
            return {"groups": groups, "metadata": {"hasMore": has_more}}
        if proc == "billing.credits":
            assert payload is None
            if isinstance(credits, Exception):
                raise credits
            return credits
        return {"prices": PRICES}
    return call


def test_probe_rows(monkeypatch):
    monkeypatch.setenv("MISTRAL_ADMIN_COOKIE", "session=x")
    monkeypatch.setattr(mistral, "_mistral_trpc", fake_trpc(GROUPS))
    vibe, api, credits = mistral.probe_mistral({"key_env": "MISTRAL_ADMIN_COOKIE"})
    assert (vibe.metric, vibe.kind) == ("Vibe Monthly", "quota")
    assert (credits.metric, credits.kind, credits.used, credits.limit) == ("Credits", "balance", 0, None)
    assert vibe.used == pytest.approx(0.3185 / 8.5, abs=1e-4)
    assert vibe.note == "€0.32 / €8.50"
    assert api.used == 0 and api.note == "€0.00 / €8.50"
    assert vibe.window_secs > routing.RATE_WINDOW_MAX  # a volume budget for routing
    assert vibe.reset_epoch > time.time()


def test_allowance_override_and_partial(monkeypatch):
    monkeypatch.setenv("MISTRAL_ADMIN_COOKIE", "session=x")
    monkeypatch.setattr(mistral, "_mistral_trpc", fake_trpc(GROUPS, has_more=True))
    rows = mistral.probe_mistral({"key_env": "MISTRAL_ADMIN_COOKIE",
                                  "vibe_allowance_eur": 20, "api_allowance_eur": 0})
    assert [r.metric for r in rows] == ["Vibe Monthly", "Credits"]
    assert rows[0].note == "€0.32 / €20.00 ; partial (more pages)"


def test_missing_and_rejected_cookie(monkeypatch):
    # No default key_env: a MISTRAL_ADMIN_COOKIE the config does not name is not read.
    monkeypatch.setenv("MISTRAL_ADMIN_COOKIE", "session=x")
    [row] = mistral.probe_mistral({})
    assert row.kind == "error" and row.note == "no session: run `aiu cookie import mistral`"

    def rejected(proc, payload, cookie):
        raise PermissionError(302)
    monkeypatch.setenv("MISTRAL_ADMIN_COOKIE", "session=expired")
    monkeypatch.setattr(mistral, "_mistral_trpc", rejected)
    [row] = mistral.probe_mistral({"key_env": "MISTRAL_ADMIN_COOKIE"})
    assert row.kind == "error" and "session rejected (302)" in row.note


# Free's API budget ends on FREE_API_ENDS (Mistral's notice, December 2026):
# Vibe stays, the API draws on prepaid credits only and pauses at zero.
API_USE = GROUPS + [group("mistral-medium-3-5", "input", 1_000_000, usage="usage")]  # €1.28 of API


def free_probe(monkeypatch, ends_in, groups=API_USE, credits=CREDITS, plan="Free", cfg=None):
    monkeypatch.setenv("MISTRAL_ADMIN_COOKIE", "session=x")
    monkeypatch.setattr(mistral, "_mistral_trpc", fake_trpc(groups, credits=credits))
    monkeypatch.setattr(mistral, "_vibe_plan", lambda cfg: plan)
    monkeypatch.setattr(mistral, "FREE_API_ENDS", datetime.now() + ends_in)
    return mistral.probe_mistral({"key_env": "MISTRAL_ADMIN_COOKIE", **(cfg or {})})


def test_free_after_the_api_budget_ends(monkeypatch):
    # Even a configured API allowance is gone: Free has none any more.
    vibe, credits = free_probe(monkeypatch, -timedelta(days=1), cfg={"api_allowance_eur": 8.5})
    assert vibe.metric == "Vibe Monthly" and vibe.note == "€0.32 / €8.50"
    assert (credits.kind, credits.used, credits.limit) == ("balance", 0, 0.0)
    assert credits.note == "API requests are paused until you add credits"
    assert {r.plan for r in (vibe, credits)} == {"Free"}
    assert notify.alert([vibe, credits], notify=False) == 1


def test_free_without_api_use_is_not_alarmed(monkeypatch, capsys):
    # A zero balance matters only to someone who uses the API.
    _, credits = free_probe(monkeypatch, -timedelta(days=1), groups=GROUPS)
    assert credits.used == 0 and credits.limit is None and credits.note == ""
    notify.alert([credits], notify=False)
    assert "Credits" not in capsys.readouterr().out


def test_free_with_credits_left(monkeypatch):
    _, credits = free_probe(monkeypatch, -timedelta(days=1),
                            credits={**CREDITS, "wallet_amount": 7.5, "credit_notes_amount": 2.5,
                                     "ongoing_usage_balance": 1.25})
    assert credits.used == 10 and credits.limit is None
    assert credits.note == "1.25 EUR of usage not yet deducted"


def test_free_shortly_before_the_end(monkeypatch, capsys):
    vibe, api, credits = free_probe(monkeypatch, timedelta(days=5))
    assert api.note.startswith("€1.28 / €8.50 ; Free's API budget ends ")
    assert credits.limit == 0.0 and credits.note.startswith("from ") and "draws only on these credits" in credits.note
    assert notify.alert([credits], notify=False) == 1
    assert "mistral · Credits: 0.00 EUR left" in capsys.readouterr().out


def test_free_long_before_the_end(monkeypatch):
    _, api, credits = free_probe(monkeypatch, timedelta(days=60))
    assert api.metric == "API Monthly" and credits.limit is None


@pytest.mark.parametrize("plan", ["Pro", "Team", ""])
def test_paid_or_unknown_plan_keeps_the_api_allowance(monkeypatch, plan):
    vibe, api, credits = free_probe(monkeypatch, -timedelta(days=1), plan=plan)
    assert api.metric == "API Monthly" and api.note == "€1.28 / €8.50"
    assert credits.limit is None


@pytest.mark.parametrize("failure, note", [
    (PermissionError(302), "session rejected (302)"),
    (mistral.Malformed("not a tRPC result"), "malformed response: not a tRPC result"),
])
def test_unreadable_credits_keep_the_allowances(monkeypatch, failure, note):
    vibe, credits = free_probe(monkeypatch, -timedelta(days=1), credits=failure)
    assert vibe.used is not None
    assert (credits.kind, credits.used, credits.note) == ("balance", None, note)


def test_credits_answer_without_a_balance(monkeypatch):
    _, credits = free_probe(monkeypatch, -timedelta(days=1), credits={"currency": "EUR"})
    assert credits.used is None and credits.note == "malformed response (KeyError)"
