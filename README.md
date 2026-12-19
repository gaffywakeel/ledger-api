# Ledger API

A double entry ledger engine with a clean API, built by Abdulwakeel Abdulgafar.

Real money systems never edit history. This service follows that rule: every
journal entry balances, amounts are integer minor units, mistakes are fixed
with reversing entries, and idempotency keys make retries safe.

## What it does

- Accounts by type: asset, liability, equity, revenue, expense
- Balanced journal entries only, mixed currencies rejected
- Append only history with reversals, never edits or deletes
- Idempotent posting, safe to retry after a network failure. Reusing a key
  with a different entry is a conflict, not a silent duplicate
- Balances and trial balance derived from entries, never stored counters
- API keys hashed at rest, shown once, per key rate limiting
- Each API key sees only its own accounts and entries
- State persists to SQLite when `LEDGER_DB_PATH` is set, so keys, accounts,
  and entries survive restarts

## Run it

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
LEDGER_DB_PATH=ledger.db .venv/bin/uvicorn app.main:app --reload
```

Open http://localhost:8000/docs, create a sandbox key with
`POST /sandbox/api-keys`, then use it as the `X-API-Key` header.
Without `LEDGER_DB_PATH` the ledger runs in memory and resets on restart.

Environment variables:

- `LEDGER_DB_PATH`: SQLite file for persistence. Unset means in memory.
- `RATE_LIMIT_PER_MINUTE`: per API key request limit, default 120.
- `SANDBOX_RATE_LIMIT_PER_MINUTE`: sandbox key issuance per client, default 10.

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests -q
.venv/bin/ruff check app tests
```

## Design notes

SQLite is deliberate for a single instance demo: no external database to
provision, and the schema is plain tables that port to PostgreSQL when the
service needs more than one instance. Rate limiting is in process for the
same reason. A multi instance deployment would move both to PostgreSQL
and Redis.

## Roadmap

Account statements with running balances, API key scopes, webhooks on entry
posting, and a small demo dashboard.
