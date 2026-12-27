"""Plaid Link bootstrap + account management endpoints.

Four responsibilities:
  1. serve a local page that runs Plaid Link (link a login, or repair one)
  2. mint a Link token for a client to open Plaid Link
  3. exchange the public_token returned by Link for a permanent access_token
  4. expose the list of currently-linked Items (and let the user unlink)
"""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from portfolio_tracker import plaid_client
from portfolio_tracker.crypto import decrypt_token, encrypt_token
from portfolio_tracker.db import get_session
from portfolio_tracker.jobs._helpers import is_investment_account, upsert_account
from portfolio_tracker.models import (
    Account,
    CashFlowSourceAttestation,
    Item,
    ItemSource,
    ProviderTransactionCorrectionReceipt,
)
from portfolio_tracker.schemas import (
    AccountOut,
    ExchangePublicTokenIn,
    ExchangePublicTokenOut,
    ItemDataActiveIn,
    ItemOut,
    LinkTokenOut,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/plaid", tags=["plaid"])


class LinkProfile(StrEnum):
    """Selects which Plaid `client_user_id` to use when minting a link_token.

    Plaid caches the phone number for "Returning User Experience" per
    client_user_id. Different profiles → distinct caches, so a fresh phone-
    number flow runs for each. Useful when linking accounts that belong to
    a different person (e.g., spouse) on the same machine.
    """

    PRIMARY = "primary"
    SPOUSE = "spouse"


# Stable mapping from profile → client_user_id. New profiles can be added
# here; the value is opaque to Plaid but must remain stable across sessions
# so the user gets the "Returning User" experience for that profile.
_CLIENT_USER_IDS: dict[LinkProfile, str] = {
    LinkProfile.PRIMARY: "local-user-primary",
    LinkProfile.SPOUSE: "local-user-spouse",
}

# Provider-supplied names reach the page through `textContent` only, never as markup.
_LINK_PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Plaid accounts - Portfolio Tracker</title>
<style>
  body { font: 16px/1.5 system-ui, sans-serif; max-width: 42rem; margin: 2rem auto;
         padding: 0 1rem; background: #f8fafc; color: #0f172a; }
  button { font: inherit; padding: .4rem .8rem; margin: 0 .5rem .5rem 0; cursor: pointer; }
  li { margin-bottom: .75rem; }
  li span { display: block; }
  #status { min-height: 1.5rem; padding: .75rem; background: #e2e8f0; border-radius: 6px; }
  #status.error { background: #fee2e2; color: #991b1b; }
</style>
</head>
<body>
<h1>Plaid accounts</h1>
<button type="button" id="link-primary">Link New Account (Primary)</button>
<button type="button" id="link-spouse">Link New Account (Spouse)</button>
<p id="status" role="status">Ready.</p>
<h2>Linked logins</h2>
<ul id="items"></ul>
<script src="https://cdn.plaid.com/link/v2/stable/link-initialize.js"></script>
<script>
const statusBox = document.getElementById("status");
const itemList = document.getElementById("items");

function showStatus(message, isError = false) {
  statusBox.textContent = message;
  statusBox.className = isError ? "error" : "";
}

async function request(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = typeof body?.detail === "string" ? body.detail : response.statusText;
    throw new Error(`${response.status} ${detail}`);
  }
  return body;
}

async function openLink(query, onLinked) {
  try {
    if (!window.Plaid) throw new Error("Plaid Link did not load. Check the connection and reload.");
    showStatus("Opening Plaid Link...");
    const { link_token } = await request(`/api/plaid/link-token?${query}`, { method: "POST" });
    const handler = Plaid.create({
      token: link_token,
      onSuccess: (publicToken, metadata) =>
        Promise.resolve(onLinked(publicToken, metadata))
          .catch((error) => showStatus(error.message, true)),
      onExit: (error) => error
        ? showStatus(error.display_message || error.error_message || "Plaid Link failed.", true)
        : showStatus("Plaid Link closed. Nothing changed."),
    });
    handler.open();
  } catch (error) {
    showStatus(error.message, true);
  }
}

function linkNew(profile) {
  return openLink(`profile=${profile}`, async (publicToken, metadata) => {
    showStatus("Saving the new login...");
    const result = await request("/api/plaid/exchange-token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        public_token: publicToken,
        institution_id: metadata?.institution?.institution_id ?? null,
        institution_name: metadata?.institution?.name ?? null,
      }),
    });
    showStatus(result.accounts_linked > 0
      ? `Linked. Accounts found: ${result.accounts_linked}.`
      : "Linked. No investment accounts yet; the next snapshot run checks again.");
    await loadItems();
  });
}

// Update mode keeps the stored access token, so there is no public token to exchange.
function repair(item, name) {
  return openLink(`profile=primary&item_id=${encodeURIComponent(item.item_id)}`,
    () => showStatus(`${name} is re-authenticated.`));
}

function itemRow(item) {
  const name = item.institution_name ?? "Unknown institution";
  const row = document.createElement("li");
  const label = document.createElement("span");
  label.textContent = `${name} (accounts: ${item.accounts.length})`;
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Repair / Re-authenticate";
  button.addEventListener("click", () => repair(item, name));
  row.append(label, button);
  return row;
}

// Failures show in the list, so they never replace the result of a link that was saved.
async function loadItems() {
  try {
    const items = (await request("/api/plaid/items")).filter((item) => item.source === "plaid");
    itemList.replaceChildren(...items.map(itemRow));
    if (items.length === 0) itemList.textContent = "No Plaid logins are linked.";
  } catch (error) {
    itemList.textContent = `The linked logins did not load: ${error.message}`;
  }
}

document.getElementById("link-primary").addEventListener("click", () => linkNew("primary"));
document.getElementById("link-spouse").addEventListener("click", () => linkNew("spouse"));
loadItems();
</script>
</body>
</html>
"""


@router.get("/link", response_class=HTMLResponse)
def link_page() -> HTMLResponse:
    """Local page that links a new Plaid login or repairs an existing one."""
    return HTMLResponse(_LINK_PAGE_HTML)


@router.post("/link-token", response_model=LinkTokenOut)
def create_link_token(
    session: Annotated[Session, Depends(get_session)],
    profile: Annotated[LinkProfile, Query()] = LinkProfile.PRIMARY,
    item_id: Annotated[int | None, Query()] = None,
) -> LinkTokenOut:
    if item_id is not None:
        item = session.get(Item, item_id)
        if item is None or item.source != ItemSource.PLAID.value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Plaid item not found")
        if item.plaid_access_token_encrypted is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Plaid item has no stored access token"
            )
        token = decrypt_token(item.plaid_access_token_encrypted)
        return LinkTokenOut(
            link_token=plaid_client.create_link_token(_CLIENT_USER_IDS[profile], access_token=token)
        )
    return LinkTokenOut(link_token=plaid_client.create_link_token(_CLIENT_USER_IDS[profile]))


@router.post("/exchange-token", response_model=ExchangePublicTokenOut)
def exchange_public_token(
    body: ExchangePublicTokenIn,
    session: Annotated[Session, Depends(get_session)],
) -> ExchangePublicTokenOut:
    access_token, plaid_item_id = plaid_client.exchange_public_token(body.public_token)

    existing = session.execute(
        select(Item).where(Item.plaid_item_id == plaid_item_id)
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This institution login is already linked.",
        )

    item = Item(
        plaid_item_id=plaid_item_id,
        plaid_access_token_encrypted=encrypt_token(access_token),
        plaid_institution_id=body.institution_id,
        institution_name=body.institution_name,
    )
    session.add(item)
    # Persist the newly exchanged access token BEFORE fetching holdings so a
    # transient PRODUCT_NOT_READY or network failure never orphans the Plaid Item.
    session.commit()
    session.refresh(item)

    try:
        holdings = plaid_client.get_holdings(access_token)
    except Exception:
        logger.warning(
            "Initial Plaid holdings fetch failed after committing item_id=%s; "
            "accounts will populate on the next snapshot run.",
            item.item_id,
        )
        return ExchangePublicTokenOut(item_id=item.item_id, accounts_linked=0)

    accounts_linked = 0
    for plaid_account in holdings.accounts:
        if not is_investment_account(plaid_account):
            continue
        upsert_account(session, item.item_id, plaid_account)
        accounts_linked += 1

    session.commit()
    return ExchangePublicTokenOut(item_id=item.item_id, accounts_linked=accounts_linked)


@router.get("/items", response_model=list[ItemOut])
def list_items(session: Annotated[Session, Depends(get_session)]) -> list[ItemOut]:
    rows = session.execute(select(Item).options(selectinload(Item.accounts))).scalars().all()
    return [_item_to_out(item) for item in rows]


def _item_to_out(item: Item) -> ItemOut:
    """Derive a friendly institution name when none was captured at link time.

    Older Items linked before we passed Plaid Link metadata to the backend
    have `institution_name=None`. Falling back to "Unknown Institution" in
    the UI is unhelpful when the account names plainly say "Robinhood
    Roth IRA" / "SoFi Self-directed". We extract the prefix shared across
    every account name in the Item — that's almost always the brokerage.
    """
    name = item.institution_name or _derive_institution_name(item.accounts)
    return ItemOut(
        item_id=item.item_id,
        source=item.source,
        institution_name=name,
        plaid_institution_id=item.plaid_institution_id,
        linked_at=item.linked_at,
        last_refreshed_at=item.last_refreshed_at,
        is_data_active=item.is_data_active,
        accounts=[AccountOut.model_validate(a) for a in item.accounts],
    )


def _derive_institution_name(accounts: list[Account]) -> str | None:
    """Common-prefix-of-first-word heuristic.

    "Robinhood Spending" + "Robinhood Roth IRA" → "Robinhood".
    "SoFi Self-directed" + "SoFi Self-directed Traditional IRA" → "SoFi".
    Returns None when there's no clear shared prefix.
    """
    names = [a.name for a in accounts if a.name]
    if not names:
        return None
    first_words = [n.split(maxsplit=1)[0] for n in names]
    if all(w == first_words[0] for w in first_words) and first_words[0]:
        return first_words[0]
    return None


@router.delete("/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def unlink_item(item_id: int, session: Annotated[Session, Depends(get_session)]) -> None:
    item = session.execute(
        select(Item).options(selectinload(Item.accounts)).where(Item.item_id == item_id)
    ).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    account_ids = [account.account_id for account in item.accounts]
    if account_ids:
        has_attestations = (
            session.execute(
                select(CashFlowSourceAttestation.attestation_id)
                .where(CashFlowSourceAttestation.account_id.in_(account_ids))
                .limit(1)
            ).first()
            is not None
        )
        has_corrections = (
            session.execute(
                select(ProviderTransactionCorrectionReceipt.run_id)
                .where(ProviderTransactionCorrectionReceipt.account_id.in_(account_ids))
                .limit(1)
            ).first()
            is not None
        )
        if has_attestations or has_corrections:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Item has immutable provenance attestations or correction receipts; "
                    "archive it via PATCH /api/plaid/items/{item_id}/data-active instead "
                    "of deleting ledger evidence."
                ),
            )
    try:
        session.delete(item)
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Item is referenced by immutable provenance records; archive it via "
                "PATCH /api/plaid/items/{item_id}/data-active instead of deleting."
            ),
        ) from exc


@router.patch("/items/{item_id}/data-active", response_model=ItemOut)
def set_item_data_active(
    item_id: int,
    body: ItemDataActiveIn,
    session: Annotated[Session, Depends(get_session)],
) -> ItemOut:
    """Toggle whether this Item's data is used in aggregations.

    Setting `is_data_active=False` is the right move when you have the
    same brokerage connected via two aggregators (e.g., Plaid + SnapTrade
    for Robinhood) and don't want the data double-counted, but want to
    keep the redundant connection linked so the aggregator slot isn't
    surrendered. The snapshot job continues to refresh the inactive item
    so its access_token stays alive — only the aggregation queries skip
    it.
    """
    item = session.execute(
        select(Item).options(selectinload(Item.accounts)).where(Item.item_id == item_id)
    ).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    item.is_data_active = body.is_data_active
    session.commit()
    session.refresh(item)
    return _item_to_out(item)
