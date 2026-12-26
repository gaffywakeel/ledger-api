"""Ledger API. Sandbox demo of a double entry ledger engine.

Set LEDGER_DB_PATH to a file path to persist state across restarts.
Without it the ledger runs in memory and resets on restart.
"""
from __future__ import annotations

import os
from collections import defaultdict, deque
from time import time
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.ledger import (
    READ_SCOPE,
    WRITE_SCOPE,
    AccountType,
    ApiKey,
    ConflictError,
    Ledger,
    LedgerError,
    Line,
    NotFoundError,
    hash_api_key,
)

app = FastAPI(title="Ledger API", version="0.2.0")
ledger = Ledger(os.environ.get("LEDGER_DB_PATH") or None)

# Simple in process rate limits. A multi instance deployment would use Redis.
_hits: dict[str, deque] = defaultdict(deque)
RATE_LIMIT = int(os.environ.get("RATE_LIMIT_PER_MINUTE", "120"))
SANDBOX_RATE_LIMIT = int(os.environ.get("SANDBOX_RATE_LIMIT_PER_MINUTE", "10"))


def _check_rate_limit(bucket: str, limit: int) -> None:
    now = time()
    window = _hits[bucket]
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= limit:
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    window.append(now)


def require_key(x_api_key: str = Header(default="")) -> ApiKey:
    key = ledger.authenticate(x_api_key) if x_api_key else None
    if key is None:
        raise HTTPException(status_code=401, detail="invalid or missing API key")
    # Bucket by hash so raw keys are never kept in memory as dict keys.
    _check_rate_limit(f"key:{hash_api_key(x_api_key)}", RATE_LIMIT)
    return key


def _require_scope(scope: str):
    def dependency(key: Annotated[ApiKey, Depends(require_key)]) -> ApiKey:
        if not key.has_scope(scope):
            raise HTTPException(
                status_code=403,
                detail=f"API key does not have the '{scope}' scope",
            )
        return key

    return dependency


require_read = _require_scope(READ_SCOPE)
require_write = _require_scope(WRITE_SCOPE)


class SandboxKeyIn(BaseModel):
    # Optional. No body, an empty body, or no scopes all mean full access
    # (read and write), so existing clients keep working unchanged.
    # Unknown scopes are rejected with 422 by the Literal type.
    scopes: list[Literal["read", "write"]] | None = Field(
        default=None, min_length=1
    )


class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    type: AccountType
    currency: str = Field(min_length=3, max_length=3)


class LineIn(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    debit_minor: int = Field(default=0, ge=0)
    credit_minor: int = Field(default=0, ge=0)


class EntryIn(BaseModel):
    description: str = Field(min_length=1, max_length=300)
    lines: list[LineIn] = Field(min_length=2, max_length=100)
    idempotency_key: str = Field(min_length=8, max_length=200)


class ReverseIn(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=200)


def _raise_for(exc: LedgerError) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


def account_out(a, owner_key_id: str) -> dict:
    return {
        "id": a.id,
        "name": a.name,
        "type": a.type.value,
        "currency": a.currency,
        "balance_minor": ledger.balance_minor(a.id, owner_key_id),
        "created_at": a.created_at.isoformat(),
    }


def entry_out(e) -> dict:
    return {
        "id": e.id,
        "description": e.description,
        "lines": [
            {
                "account_id": line.account_id,
                "debit_minor": line.debit_minor,
                "credit_minor": line.credit_minor,
            }
            for line in e.lines
        ],
        "idempotency_key": e.idempotency_key,
        "reverses_entry_id": e.reverses_entry_id,
        "reversed_by_entry_id": e.reversed_by_entry_id,
        "created_at": e.created_at.isoformat(),
    }


LANDING_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="A double-entry ledger API with balanced entries, append-only reversals, idempotency, statements, and derived balances.">
<title>Ledger API</title>
<style>
body{margin:0;font-family:Inter,system-ui,sans-serif;background:#0b1220;color:#eef2f7}
main{max-width:760px;margin:0 auto;padding:72px 24px}
.badge{display:inline-block;color:#7dd3a8;border:1px solid #245c43;padding:6px 10px;border-radius:999px;font-size:13px}
h1{font-size:56px;line-height:1;margin:22px 0 14px;letter-spacing:-2px}
p{color:#aeb9c8;font-size:19px;line-height:1.6;max-width:620px}
.row{display:flex;gap:12px;flex-wrap:wrap;margin-top:30px}
a{padding:13px 18px;border-radius:10px;text-decoration:none;font-weight:650}
.primary{background:#2f6bff;color:white}.ghost{border:1px solid #33415c;color:#eef2f7}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-top:48px}
.card{background:#111a2c;border:1px solid #22304d;border-radius:14px;padding:18px}
.card b{display:block;margin-bottom:6px}.card span{color:#93a2b8;font-size:14px;line-height:1.5}
code{color:#9fc1ff}
footer{margin-top:44px;color:#718096;font-size:14px}
</style>
</head>
<body>
<main>
<span class="badge">● Live sandbox</span>
<h1>Ledger API</h1>
<p>A double-entry ledger API. Balanced entries only, append-only reversals, idempotency, statements, and derived balances.</p>
<div class="row"><a class="primary" href="/docs">Open API docs</a><a class="ghost" href="/health">Check health</a><a class="ghost" href="https://github.com/gaffywakeel/ledger-api">GitHub</a></div>
<div class="grid">
<div class="card"><b>Balanced only</b><span>Debits must equal credits. Mixed currencies are rejected.</span></div>
<div class="card"><b>Append-only</b><span>Fix mistakes with reversals. History stays intact.</span></div>
<div class="card"><b>Safe retries</b><span>Idempotency keys stop duplicate entries.</span></div>
</div>
<footer>Free sandbox. Data resets when the instance restarts. Built by Abdulwakeel Abdulgafar.</footer>
</main>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def landing_page() -> HTMLResponse:
    return HTMLResponse(LANDING_PAGE)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/sandbox/api-keys", status_code=201)
def create_sandbox_key(request: Request, body: SandboxKeyIn | None = None) -> dict:
    """Demo only. Issues a sandbox key so visitors can try the API.

    Each key gets its own isolated set of accounts and entries. Send no
    body for a full access key, or {"scopes": ["read"]} for a read only
    key. Write implies read.
    """
    client = request.client.host if request.client else "unknown"
    _check_rate_limit(f"sandbox:{client}", SANDBOX_RATE_LIMIT)
    scopes = body.scopes if body is not None else None
    try:
        key, raw = ledger.create_api_key("sandbox", scopes=scopes)
    except LedgerError as exc:
        raise _raise_for(exc) from None
    return {
        "api_key": raw,
        "scopes": list(key.scopes),
        "note": "Shown once. Store it safely.",
    }


@app.post("/accounts", status_code=201)
def create_account(body: AccountIn, key: Annotated[ApiKey, Depends(require_write)]) -> dict:
    try:
        account = ledger.create_account(
            body.name, body.type, body.currency, owner_key_id=key.id
        )
        return account_out(account, key.id)
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.get("/accounts")
def list_accounts(
    key: Annotated[ApiKey, Depends(require_read)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    type: Annotated[AccountType | None, Query()] = None,
    currency: Annotated[
        str | None, Query(min_length=3, max_length=3)
    ] = None,
) -> dict:
    # type is validated against the account types by the enum, and
    # currency by the same 3 letter rule as account creation, so an
    # invalid filter is a 422 rather than an empty page. Filters run
    # before pagination, so total and has_more count filtered accounts.
    try:
        page = ledger.list_accounts_page(
            key.id,
            limit=limit,
            offset=offset,
            account_type=type,
            currency=currency,
        )
    except LedgerError as exc:
        raise _raise_for(exc) from None
    return {
        "accounts": [account_out(a, key.id) for a in page.items],
        "total": page.total,
        "limit": page.limit,
        "offset": page.offset,
        "has_more": page.has_more,
    }


@app.get("/accounts/{account_id}")
def get_account(account_id: str, key: Annotated[ApiKey, Depends(require_read)]) -> dict:
    try:
        return account_out(ledger.get_account(account_id, key.id), key.id)
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.get("/accounts/{account_id}/statement")
def get_statement(
    account_id: str,
    key: Annotated[ApiKey, Depends(require_read)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    try:
        statement = ledger.statement(
            account_id, owner_key_id=key.id, limit=limit, offset=offset
        )
    except LedgerError as exc:
        raise _raise_for(exc) from None
    return {
        "account": account_out(statement.account, key.id),
        "opening_balance_minor": statement.opening_balance_minor,
        "closing_balance_minor": statement.closing_balance_minor,
        "total": statement.total,
        "limit": statement.limit,
        "offset": statement.offset,
        "has_more": statement.has_more,
        "lines": [
            {
                "entry_id": line.entry_id,
                "description": line.description,
                "debit_minor": line.debit_minor,
                "credit_minor": line.credit_minor,
                "running_balance_minor": line.running_balance_minor,
                "reverses_entry_id": line.reverses_entry_id,
                "reversed_by_entry_id": line.reversed_by_entry_id,
                "created_at": line.created_at.isoformat(),
            }
            for line in statement.lines
        ],
    }


@app.post("/entries", status_code=201)
def post_entry(body: EntryIn, key: Annotated[ApiKey, Depends(require_write)]) -> dict:
    try:
        entry = ledger.post_entry(
            body.description,
            [
                Line(line.account_id, line.debit_minor, line.credit_minor)
                for line in body.lines
            ],
            body.idempotency_key,
            owner_key_id=key.id,
        )
        return entry_out(entry)
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.get("/entries")
def list_entries(
    key: Annotated[ApiKey, Depends(require_read)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    account_id: Annotated[
        str | None, Query(min_length=1, max_length=64)
    ] = None,
    currency: Annotated[
        str | None, Query(min_length=3, max_length=3)
    ] = None,
    created_after: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=64,
            description=(
                "ISO 8601 datetime, inclusive. "
                "No offset means UTC."
            ),
        ),
    ] = None,
    created_before: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=64,
            description=(
                "ISO 8601 datetime, exclusive. "
                "No offset means UTC."
            ),
        ),
    ] = None,
) -> dict:
    # Currency is validated by the same 3 letter rule as account
    # creation, and the created bounds must be ISO 8601 datetimes
    # forming a non empty range, so an invalid filter is a 422
    # rather than an empty page. An account owned by another key, or
    # an unknown one, simply matches nothing. Filters intersect and
    # run before pagination, so total and has_more count filtered
    # entries.
    try:
        page = ledger.list_entries_page(
            key.id,
            limit=limit,
            offset=offset,
            account_id=account_id,
            currency=currency,
            created_after=created_after,
            created_before=created_before,
        )
    except LedgerError as exc:
        raise _raise_for(exc) from None
    return {
        "entries": [entry_out(e) for e in page.items],
        "total": page.total,
        "limit": page.limit,
        "offset": page.offset,
        "has_more": page.has_more,
    }


@app.get("/entries/{entry_id}")
def get_entry(entry_id: str, key: Annotated[ApiKey, Depends(require_read)]) -> dict:
    try:
        return entry_out(ledger.get_entry(entry_id, key.id))
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.post("/entries/{entry_id}/reverse", status_code=201)
def reverse_entry(
    entry_id: str, body: ReverseIn, key: Annotated[ApiKey, Depends(require_write)]
) -> dict:
    try:
        return entry_out(
            ledger.reverse_entry(entry_id, body.idempotency_key, owner_key_id=key.id)
        )
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.get("/trial-balance")
def trial_balance(key: Annotated[ApiKey, Depends(require_read)]) -> dict:
    return {
        "accounts": [
            account_out(a, key.id) for a in ledger.list_accounts(key.id)
        ],
        "totals": [
            {
                "currency": t.currency,
                "total_debit_minor": t.total_debit_minor,
                "total_credit_minor": t.total_credit_minor,
                "balanced": t.balanced,
            }
            for t in ledger.trial_balance_totals(key.id)
        ],
    }
