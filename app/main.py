"""Ledger API. Sandbox demo of a double entry ledger engine."""
from __future__ import annotations

import os
from collections import defaultdict, deque
from time import time

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app.ledger import AccountType, Ledger, LedgerError, Line

app = FastAPI(title="Ledger API", version="0.1.0")
ledger = Ledger()

# Simple per key rate limit. A real deployment would use Redis.
_hits: dict[str, deque] = defaultdict(deque)
RATE_LIMIT = int(os.environ.get("RATE_LIMIT_PER_MINUTE", "120"))


def require_key(x_api_key: str = Header(default="")) -> str:
    if not x_api_key or not ledger.verify_api_key(x_api_key):
        raise HTTPException(status_code=401, detail="invalid or missing API key")
    now = time()
    window = _hits[x_api_key]
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= RATE_LIMIT:
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    window.append(now)
    return x_api_key


class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    type: AccountType
    currency: str = Field(min_length=3, max_length=3)


class LineIn(BaseModel):
    account_id: str
    debit_minor: int = Field(default=0, ge=0)
    credit_minor: int = Field(default=0, ge=0)


class EntryIn(BaseModel):
    description: str = Field(min_length=1, max_length=300)
    lines: list[LineIn] = Field(min_length=2)
    idempotency_key: str = Field(min_length=8, max_length=200)


class ReverseIn(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=200)


def account_out(a) -> dict:
    return {
        "id": a.id,
        "name": a.name,
        "type": a.type.value,
        "currency": a.currency,
        "balance_minor": ledger.balance_minor(a.id),
        "created_at": a.created_at.isoformat(),
    }


def entry_out(e) -> dict:
    return {
        "id": e.id,
        "description": e.description,
        "lines": [
            {
                "account_id": l.account_id,
                "debit_minor": l.debit_minor,
                "credit_minor": l.credit_minor,
            }
            for l in e.lines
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
def create_sandbox_key() -> dict:
    """Demo only. Issues a sandbox key so visitors can try the API."""
    key, raw = ledger.create_api_key("sandbox")
    return {"api_key": raw, "note": "Shown once. Store it safely."}


@app.post("/accounts", status_code=201)
def create_account(body: AccountIn, _=Depends(require_key)) -> dict:
    try:
        return account_out(ledger.create_account(body.name, body.type, body.currency))
    except LedgerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.get("/accounts/{account_id}")
def get_account(account_id: str, _=Depends(require_key)) -> dict:
    try:
        return account_out(ledger.get_account(account_id))
    except LedgerError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@app.post("/entries", status_code=201)
def post_entry(body: EntryIn, _=Depends(require_key)) -> dict:
    try:
        entry = ledger.post_entry(
            body.description,
            [Line(l.account_id, l.debit_minor, l.credit_minor) for l in body.lines],
            body.idempotency_key,
        )
        return entry_out(entry)
    except LedgerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.post("/entries/{entry_id}/reverse", status_code=201)
def reverse_entry(entry_id: str, body: ReverseIn, _=Depends(require_key)) -> dict:
    try:
        return entry_out(ledger.reverse_entry(entry_id, body.idempotency_key))
    except LedgerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.get("/trial-balance")
def trial_balance(_=Depends(require_key)) -> dict:
    return {
        "accounts": [account_out(a) for a in ledger.accounts.values()],
    }
