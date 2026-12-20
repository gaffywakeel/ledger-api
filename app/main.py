"""Ledger API. Sandbox demo of a double entry ledger engine.

Set LEDGER_DB_PATH to a file path to persist state across restarts.
Without it the ledger runs in memory and resets on restart.
"""
from __future__ import annotations

import os
from collections import defaultdict, deque
from time import time
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.ledger import (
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


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/sandbox/api-keys", status_code=201)
def create_sandbox_key(request: Request) -> dict:
    """Demo only. Issues a sandbox key so visitors can try the API.

    Each key gets its own isolated set of accounts and entries.
    """
    client = request.client.host if request.client else "unknown"
    _check_rate_limit(f"sandbox:{client}", SANDBOX_RATE_LIMIT)
    _key, raw = ledger.create_api_key("sandbox")
    return {"api_key": raw, "note": "Shown once. Store it safely."}


@app.post("/accounts", status_code=201)
def create_account(body: AccountIn, key: Annotated[ApiKey, Depends(require_key)]) -> dict:
    try:
        account = ledger.create_account(
            body.name, body.type, body.currency, owner_key_id=key.id
        )
        return account_out(account, key.id)
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.get("/accounts")
def list_accounts(key: Annotated[ApiKey, Depends(require_key)]) -> dict:
    return {
        "accounts": [
            account_out(a, key.id) for a in ledger.list_accounts(key.id)
        ]
    }


@app.get("/accounts/{account_id}")
def get_account(account_id: str, key: Annotated[ApiKey, Depends(require_key)]) -> dict:
    try:
        return account_out(ledger.get_account(account_id, key.id), key.id)
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.get("/accounts/{account_id}/statement")
def get_statement(
    account_id: str,
    key: Annotated[ApiKey, Depends(require_key)],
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
def post_entry(body: EntryIn, key: Annotated[ApiKey, Depends(require_key)]) -> dict:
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
def list_entries(key: Annotated[ApiKey, Depends(require_key)]) -> dict:
    return {"entries": [entry_out(e) for e in ledger.list_entries(key.id)]}


@app.get("/entries/{entry_id}")
def get_entry(entry_id: str, key: Annotated[ApiKey, Depends(require_key)]) -> dict:
    try:
        return entry_out(ledger.get_entry(entry_id, key.id))
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.post("/entries/{entry_id}/reverse", status_code=201)
def reverse_entry(
    entry_id: str, body: ReverseIn, key: Annotated[ApiKey, Depends(require_key)]
) -> dict:
    try:
        return entry_out(
            ledger.reverse_entry(entry_id, body.idempotency_key, owner_key_id=key.id)
        )
    except LedgerError as exc:
        raise _raise_for(exc) from None


@app.get("/trial-balance")
def trial_balance(key: Annotated[ApiKey, Depends(require_key)]) -> dict:
    return {
        "accounts": [
            account_out(a, key.id) for a in ledger.list_accounts(key.id)
        ]
    }
