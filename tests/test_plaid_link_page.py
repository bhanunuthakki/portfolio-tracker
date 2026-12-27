"""The served Plaid Link page: the only way to link or repair a Plaid login locally."""

from __future__ import annotations

from fastapi.testclient import TestClient

from portfolio_tracker.api.main import create_app


def test_link_page_serves_plaid_link_and_its_endpoints() -> None:
    response = TestClient(create_app()).get("/api/plaid/link")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    for reference in (
        "https://cdn.plaid.com/link/v2/stable/link-initialize.js",
        "/api/plaid/link-token",
        "/api/plaid/exchange-token",
        "/api/plaid/items",
    ):
        assert reference in response.text


def test_link_page_never_renders_provider_names_as_markup() -> None:
    response = TestClient(create_app()).get("/api/plaid/link")

    assert "innerHTML" not in response.text
