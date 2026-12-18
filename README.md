# Ledger API

A double entry ledger engine with a clean API, built by Abdulwakeel Abdulgafar.

Real money systems never edit history. This service follows that rule: every
journal entry balances, amounts are integer minor units, mistakes are fixed
with reversing entries, and idempotency keys make retries safe.

## What it does

- Accounts by type: asset, liability, equity, revenue, expense
- Balanced journal entries only, mixed currencies rejected
- Append only history with reversals, never edits or deletes
- Idempotent posting, safe to retry after a network failure
- Balances and trial balance derived from entries, never stored counters
- API keys hashed at rest, shown once, per key rate limiting

## Run it

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --reload
```

Open http://localhost:8000/docs, create a sandbox key with
`POST /sandbox/api-keys`, then use it as the `X-API-Key` header.

## Tests

```bash
.venv/bin/python -m pytest tests -q
```

## Roadmap

PostgreSQL persistence, account statements, multi tenant keys with scopes,
webhooks on entry posting, and a small demo dashboard.
