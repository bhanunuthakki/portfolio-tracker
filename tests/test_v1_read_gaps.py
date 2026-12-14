"""v1 reads for after-tax, Brinson attribution, and the benchmark policy."""

from __future__ import annotations

from decimal import Decimal

from portfolio_tracker.services.after_tax import compute_after_tax


def test_after_tax_v1_envelope_and_methodology(client, session):
    resp = client.get("/api/v1/analytics/after-tax", params={"st_rate": 0.3, "lt_rate": 0.15})

    assert resp.status_code == 200
    body = resp.json()
    assert body["meta"]["methodology"] == "after_tax.realized_1099b"
    assert body["meta"]["methodology_version"] == "1"
    direct = compute_after_tax(session, None, Decimal("0.3"), Decimal("0.15"))
    assert body["after_tax"] == direct.model_dump(mode="json")


def test_attribution_v1_envelope_and_window_validation(client):
    resp = client.get(
        "/api/v1/analytics/attribution",
        params={"start_date": "2026-01-01", "end_date": "2026-06-30"},
    )

    assert resp.status_code == 200
    assert resp.json()["meta"]["methodology"] == "attribution.brinson_fachler_sector"
    bad = client.get(
        "/api/v1/analytics/attribution",
        params={"start_date": "2026-06-30", "end_date": "2026-01-01"},
    )
    assert bad.status_code == 422


def test_benchmark_policy_v1_matches_operator_read(client):
    resp = client.get("/api/v1/settings/benchmark-policy")

    assert resp.status_code == 200
    body = resp.json()
    assert body["meta"]["methodology"] == "benchmark_policy.weights"
    operator = client.get("/api/policy").json()
    # An empty policy stamps `as_of` at read time; every other field must match.
    assert {k: v for k, v in body["policy"].items() if k != "as_of"} == {
        k: v for k, v in operator.items() if k != "as_of"
    }
