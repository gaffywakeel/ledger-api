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
- Balances and trial balance derived from entries, never stored counters,
  with per currency debit and credit totals
- Account statements with running balances and pagination
- Paginated account and entry lists, oldest first, with account
  filtering by type and currency and entry filtering by account,
  currency, and created date range
- API keys hashed at rest, shown once, per key rate limiting, with read
  and write scopes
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

## API key scopes

Every key carries scopes. `read` covers the GET routes: accounts, entries,
balances, statements, and trial balance. `write` covers creating accounts,
posting entries, and reversing entries. Write implies read, so a key
granted only `write` is stored and returned with both scopes.

A sandbox key is full access by default, so the plain call with no body
works exactly as before:

```bash
curl -X POST http://localhost:8000/sandbox/api-keys
# {"api_key": "lk_...", "scopes": ["read", "write"], "note": "Shown once. Store it safely."}
```

Ask for a read only key with an optional body:

```bash
curl -X POST http://localhost:8000/sandbox/api-keys \
  -H "Content-Type: application/json" \
  -d '{"scopes": ["read"]}'
```

An unknown scope, or an empty list, is rejected with 422. Using a key
without the scope a route needs returns 403 with the usual error shape,
for example `{"detail": "API key does not have the 'write' scope"}`.
Scopes are stored with the hashed key record, and the key hash itself is
never returned. Keys issued before scopes existed keep full access, so
nothing already in use breaks. Per key isolation still applies on top of
scopes: a read only key only sees its own books.

## Listing accounts and entries

`GET /accounts` and `GET /entries` return one page at a time, oldest
first: accounts in creation order, entries in posting order. The order
is stable, so paging through with a fixed `limit` never repeats or
skips an item. The list itself stays under the same `accounts` or
`entries` key as before, with page details alongside it:

```json
{
  "accounts": [{"id": "...", "name": "Cash", "type": "asset",
                "currency": "NGN", "balance_minor": 0,
                "created_at": "2026-12-22T10:00:00+00:00"}],
  "total": 5,
  "limit": 2,
  "offset": 0,
  "has_more": true
}
```

`total` counts everything the key owns, not just the page, and
`has_more` says whether another page follows. Pagination is `limit`
(default 50, min 1, max 200) and `offset` (default 0, min 0), the same
as statements. Out of range values are rejected with 422. Calling
without parameters returns the first 50, so small books read exactly
as before apart from the extra page fields. A page past the end, or a
key with no books yet, returns an empty list with `total` as counted
and `has_more` false, not an error. Both lists need the `read` scope
and only ever count and return the calling key's own books.

```bash
curl -H "X-API-Key: $KEY" "http://localhost:8000/entries?limit=2&offset=2"
```

`GET /accounts` also takes exact `type` and `currency` filters, alone
or together. `type` must be one of asset, liability, equity, revenue,
or expense. `currency` must be a 3 letter code, the same rule as
account creation, and lowercase is fine since codes are stored
uppercase. An invalid filter is rejected with 422, not an empty page.
Filtering runs before pagination, so `total` and `has_more` count only
the filtered accounts. A filter with no match returns an empty list
with `total` 0 and `has_more` false, in the same shape as above.
Filtering never widens what a key can see: it only narrows the calling
key's own accounts, and the `read` scope still applies.

```bash
curl -H "X-API-Key: $KEY" \
  "http://localhost:8000/accounts?type=asset&currency=NGN&limit=2"
```

`GET /entries` takes `account_id` and `currency` filters, alone or
together. `account_id` keeps only entries with a line on that account,
debit or credit. `currency` must be a 3 letter code, the same rule as
account creation, and lowercase is fine since codes are stored
uppercase; an entry matches when its lines are in that currency, and
all lines of an entry already share one. An invalid currency is
rejected with 422, not an empty page. Both filters together intersect,
so an account in one currency filtered by another returns nothing.
Filtering runs before pagination, so `total` and `has_more` count only
the filtered entries, still oldest first in the same shape as above.
Filtering never widens what a key can see: it only narrows the calling
key's own entries, the `read` scope still applies, and an account owned
by another key, or an unknown one, returns an empty page with `total`
0, exactly like a filter with no match, so ids do not leak.

```bash
curl -H "X-API-Key: $KEY" \
  "http://localhost:8000/entries?account_id=$ACCOUNT_ID&currency=NGN&limit=2"
```

`GET /entries` also takes `created_after` and `created_before`
bounds on the entry `created_at`, alone or together, and they
intersect with the account and currency filters. Bounds are ISO 8601
datetimes, so a time part is required and a bare date or epoch number
is rejected with 422. `created_after` is inclusive and
`created_before` is exclusive, so a day reads as after midnight and
before the next midnight with no overlap between days. A bound with
no offset is read as UTC, the clock `created_at` is reported in, and
a bound with an offset is converted, so `2026-12-20T11:00:00+01:00`
means 10:00 UTC. Equal bounds, or `created_after` at or after
`created_before`, are an empty or reversed range and are rejected
with 422, not an empty page. A valid range with nothing in it
returns an empty list with `total` 0 and `has_more` false, in the
same shape as above. Filtering runs before pagination, so `total`
and `has_more` count only the entries in range, and it only ever
narrows the calling key's own entries under the `read` scope.

```bash
curl -H "X-API-Key: $KEY" \
  "http://localhost:8000/entries?created_after=2026-12-20T00:00:00Z&created_before=2026-12-21T00:00:00Z"
```

## Account statements

`GET /accounts/{account_id}/statement` returns the account history oldest
first, one line per journal line that touched the account. Each line carries
its debit, credit, and the running balance after it, signed the way the
account type grows. The response also carries `opening_balance_minor` (the
balance before the first line on the page), `closing_balance_minor` (after
the last line on the page), `total`, and `has_more`.

Pagination is `limit` (default 50, max 200) and `offset` (default 0).
Running balances cover the full history, so page two opens where page one
closed. An account with no entries returns an empty statement with zero
balances. Statements are scoped to the API key like everything else, so
another key's account reads as not found.

```bash
curl -H "X-API-Key: $KEY" \
  "http://localhost:8000/accounts/$ACCOUNT_ID/statement?limit=2&offset=0"
```

## Trial balance

`GET /trial-balance` returns every account with its balance under
`accounts`, as before, plus `totals`: one row per currency with
`total_debit_minor`, `total_credit_minor`, and `balanced`. A positive
balance counts on the side its account type grows with. A negative,
abnormal balance counts on the opposite side, the way a trial balance
is drawn up. Currencies are never mixed into one total, and a key only
ever sees its own books. Empty books return empty `accounts` and
`totals` lists.

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests -q
.venv/bin/ruff check app tests
```

## Deploy on Render

`render.yaml` in the repo root is a Render blueprint: one free Python web
service, `pip install -r requirements.txt` to build, uvicorn on `$PORT` to
start, `/health` as the health check. Point Render at the repo and apply
the blueprint. Keep it at one instance, since SQLite and the in process
rate limiter do not share state across instances.

The free plan has no persistent disk, so the blueprint leaves
`LEDGER_DB_PATH` unset and the ledger runs in memory. Keys, accounts, and
entries reset on restart or redeploy, and a sleeping free instance takes a
moment to wake. That is fine for a sandbox. For durable state, add a
persistent disk mounted at `/var/data` and set
`LEDGER_DB_PATH=/var/data/ledger.db`.

### Sandbox seed

There is no seed data. A fresh deploy starts empty, and each sandbox key
gets its own isolated books, so seed your own demo data after deploy:

```bash
BASE=https://your-service.onrender.com
KEY=$(curl -s -X POST $BASE/sandbox/api-keys | python3 -c "import sys,json;print(json.load(sys.stdin)['api_key'])")
curl -s -X POST $BASE/accounts -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"Cash","type":"asset","currency":"NGN"}'
curl -s -X POST $BASE/accounts -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"Sales","type":"revenue","currency":"NGN"}'
# Post a balanced entry with the two account ids from above, then read
# GET $BASE/accounts/<cash id>/statement with the same key.
```

The key is shown once, so store it when you create it. Or skip the shell
and use the interactive docs at `$BASE/docs`.

## Design notes

SQLite is deliberate for a single instance demo: no external database to
provision, and the schema is plain tables that port to PostgreSQL when the
service needs more than one instance. Rate limiting is in process for the
same reason. A multi instance deployment would move both to PostgreSQL
and Redis.

## Roadmap

Webhooks on entry posting and a small demo dashboard.
