import sqlite3
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app import main
from app.ledger import (
    AccountType,
    ConflictError,
    Ledger,
    LedgerError,
    Line,
    hash_api_key,
)
from app.main import app


@pytest.fixture()
def book():
    led = Ledger()
    cash = led.create_account("Cash", AccountType.ASSET, "NGN")
    revenue = led.create_account("Sales", AccountType.REVENUE, "NGN")
    return led, cash, revenue


def test_balanced_entry_posts_and_balances(book):
    led, cash, revenue = book
    led.post_entry("Sale", [Line(cash.id, debit_minor=5000), Line(revenue.id, credit_minor=5000)], "key-sale-1")
    assert led.balance_minor(cash.id) == 5000
    assert led.balance_minor(revenue.id) == 5000


def test_unbalanced_entry_rejected(book):
    led, cash, revenue = book
    with pytest.raises(LedgerError, match="does not balance"):
        led.post_entry("Bad", [Line(cash.id, debit_minor=5000), Line(revenue.id, credit_minor=4000)], "key-bad-1")


def test_idempotency_returns_same_entry(book):
    led, cash, revenue = book
    lines = [Line(cash.id, debit_minor=100), Line(revenue.id, credit_minor=100)]
    first = led.post_entry("Sale", lines, "key-dup-1")
    second = led.post_entry("Sale", lines, "key-dup-1")
    assert first.id == second.id
    assert led.balance_minor(cash.id) == 100


def test_reversal_restores_balance_and_cannot_repeat(book):
    led, cash, revenue = book
    entry = led.post_entry("Sale", [Line(cash.id, debit_minor=700), Line(revenue.id, credit_minor=700)], "key-rev-1")
    led.reverse_entry(entry.id, "key-rev-2")
    assert led.balance_minor(cash.id) == 0
    with pytest.raises(LedgerError, match="already been reversed"):
        led.reverse_entry(entry.id, "key-rev-3")


def test_mixed_currency_rejected(book):
    led, cash, _ = book
    usd = led.create_account("USD Cash", AccountType.ASSET, "USD")
    with pytest.raises(LedgerError, match="one currency"):
        led.post_entry("Fx", [Line(cash.id, debit_minor=100), Line(usd.id, credit_minor=100)], "key-fx-1")


def test_root_serves_landing_page():
    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<title>Ledger API</title>" in response.text
    assert 'href="/docs"' in response.text
    assert 'href="/health"' in response.text
    assert "Data resets when the instance restarts" in response.text


def test_api_requires_key_and_full_flow():
    client = TestClient(app)
    assert client.get("/trial-balance").status_code == 401
    key = client.post("/sandbox/api-keys").json()["api_key"]
    headers = {"X-API-Key": key}
    cash = client.post("/accounts", json={"name": "Cash", "type": "asset", "currency": "NGN"}, headers=headers).json()
    rev = client.post("/accounts", json={"name": "Sales", "type": "revenue", "currency": "NGN"}, headers=headers).json()
    entry = client.post(
        "/entries",
        json={
            "description": "First sale",
            "idempotency_key": "api-sale-0001",
            "lines": [
                {"account_id": cash["id"], "debit_minor": 250000},
                {"account_id": rev["id"], "credit_minor": 250000},
            ],
        },
        headers=headers,
    )
    assert entry.status_code == 201
    balance = client.get(f"/accounts/{cash['id']}", headers=headers).json()
    assert balance["balance_minor"] == 250000


def test_idempotency_key_with_different_payload_conflicts(book):
    led, cash, revenue = book
    led.post_entry("Sale", [Line(cash.id, debit_minor=100), Line(revenue.id, credit_minor=100)], "key-conflict-1")
    with pytest.raises(ConflictError, match="different entry"):
        led.post_entry("Sale", [Line(cash.id, debit_minor=200), Line(revenue.id, credit_minor=200)], "key-conflict-1")
    assert led.balance_minor(cash.id) == 100


def test_reversal_retry_with_same_key_returns_same_reversal(book):
    led, cash, revenue = book
    entry = led.post_entry("Sale", [Line(cash.id, debit_minor=700), Line(revenue.id, credit_minor=700)], "key-retry-1")
    first = led.reverse_entry(entry.id, "key-retry-2")
    second = led.reverse_entry(entry.id, "key-retry-2")
    assert first.id == second.id
    assert led.balance_minor(cash.id) == 0
    with pytest.raises(ConflictError, match="cannot be reversed"):
        led.reverse_entry(first.id, "key-retry-3")


def test_bool_amounts_rejected(book):
    led, cash, revenue = book
    with pytest.raises(LedgerError, match="integer minor units"):
        led.post_entry("Bool", [Line(cash.id, debit_minor=True), Line(revenue.id, credit_minor=True)], "key-bool-1")


def test_state_survives_restart(tmp_path):
    db = tmp_path / "ledger.db"
    led = Ledger(db)
    _key, raw = led.create_api_key("sandbox")
    owner = led.authenticate(raw).id
    cash = led.create_account("Cash", AccountType.ASSET, "NGN", owner_key_id=owner)
    revenue = led.create_account("Sales", AccountType.REVENUE, "NGN", owner_key_id=owner)
    entry = led.post_entry(
        "Sale",
        [Line(cash.id, debit_minor=5000), Line(revenue.id, credit_minor=5000)],
        "key-persist-1",
        owner_key_id=owner,
    )
    reversal = led.reverse_entry(entry.id, "key-persist-2", owner_key_id=owner)
    led.close()

    reopened = Ledger(db)
    assert reopened.verify_api_key(raw)
    assert reopened.balance_minor(cash.id, owner) == 0
    assert reopened.get_entry(entry.id, owner).reversed_by_entry_id == reversal.id
    # Idempotency still holds after restart, for both post and reversal.
    again = reopened.post_entry(
        "Sale",
        [Line(cash.id, debit_minor=5000), Line(revenue.id, credit_minor=5000)],
        "key-persist-1",
        owner_key_id=owner,
    )
    assert again.id == entry.id
    assert reopened.reverse_entry(entry.id, "key-persist-2", owner_key_id=owner).id == reversal.id
    reopened.close()


@pytest.fixture()
def client(monkeypatch, tmp_path):
    fresh = Ledger(tmp_path / "api.db")
    monkeypatch.setattr(main, "ledger", fresh)
    main._hits.clear()
    yield TestClient(app)
    main._hits.clear()
    fresh.close()


def _sandbox_headers(client):
    key = client.post("/sandbox/api-keys").json()["api_key"]
    return {"X-API-Key": key}


def _make_account(client, headers, name, type_):
    return client.post(
        "/accounts",
        json={"name": name, "type": type_, "currency": "NGN"},
        headers=headers,
    ).json()


def test_api_keys_cannot_see_each_others_books(client):
    alice = _sandbox_headers(client)
    bob = _sandbox_headers(client)
    cash = _make_account(client, alice, "Cash", "asset")
    revenue = _make_account(client, alice, "Sales", "revenue")
    entry = client.post(
        "/entries",
        json={
            "description": "Sale",
            "idempotency_key": "shared-key-0001",
            "lines": [
                {"account_id": cash["id"], "debit_minor": 1000},
                {"account_id": revenue["id"], "credit_minor": 1000},
            ],
        },
        headers=alice,
    ).json()

    assert client.get(f"/accounts/{cash['id']}", headers=bob).status_code == 404
    assert client.get(f"/entries/{entry['id']}", headers=bob).status_code == 404
    assert client.get("/accounts", headers=bob).json() == {"accounts": []}
    assert client.get("/entries", headers=bob).json() == {"entries": []}
    assert client.get("/trial-balance", headers=bob).json() == {"accounts": []}
    # Bob cannot post into Alice's accounts either.
    stolen = client.post(
        "/entries",
        json={
            "description": "Theft",
            "idempotency_key": "shared-key-0001",
            "lines": [
                {"account_id": cash["id"], "debit_minor": 1000},
                {"account_id": revenue["id"], "credit_minor": 1000},
            ],
        },
        headers=bob,
    )
    assert stolen.status_code == 404
    # The same idempotency key under a different owner is independent.
    bob_cash = _make_account(client, bob, "Cash", "asset")
    bob_revenue = _make_account(client, bob, "Sales", "revenue")
    ok = client.post(
        "/entries",
        json={
            "description": "Sale",
            "idempotency_key": "shared-key-0001",
            "lines": [
                {"account_id": bob_cash["id"], "debit_minor": 1000},
                {"account_id": bob_revenue["id"], "credit_minor": 1000},
            ],
        },
        headers=bob,
    )
    assert ok.status_code == 201
    assert ok.json()["id"] != entry["id"]


def test_api_idempotency_conflict_is_409(client):
    headers = _sandbox_headers(client)
    cash = _make_account(client, headers, "Cash", "asset")
    revenue = _make_account(client, headers, "Sales", "revenue")
    body = {
        "description": "Sale",
        "idempotency_key": "conflict-key-01",
        "lines": [
            {"account_id": cash["id"], "debit_minor": 100},
            {"account_id": revenue["id"], "credit_minor": 100},
        ],
    }
    assert client.post("/entries", json=body, headers=headers).status_code == 201
    body["lines"][0]["debit_minor"] = 200
    body["lines"][1]["credit_minor"] = 200
    assert client.post("/entries", json=body, headers=headers).status_code == 409


def test_sandbox_key_issuance_is_rate_limited(client, monkeypatch):
    monkeypatch.setattr(main, "SANDBOX_RATE_LIMIT", 2)
    assert client.post("/sandbox/api-keys").status_code == 201
    assert client.post("/sandbox/api-keys").status_code == 201
    assert client.post("/sandbox/api-keys").status_code == 429


def _post_sale(led, cash, revenue, amount, key):
    return led.post_entry(
        "Sale",
        [Line(cash.id, debit_minor=amount), Line(revenue.id, credit_minor=amount)],
        key,
    )


def test_statement_running_balances_for_debit_and_credit_normal(book):
    led, cash, revenue = book
    _post_sale(led, cash, revenue, 5000, "stmt-sale-1")
    led.post_entry(
        "Refund",
        [Line(revenue.id, debit_minor=1500), Line(cash.id, credit_minor=1500)],
        "stmt-refund-1",
    )
    _post_sale(led, cash, revenue, 2000, "stmt-sale-2")

    cash_stmt = led.statement(cash.id)
    assert [line.description for line in cash_stmt.lines] == ["Sale", "Refund", "Sale"]
    assert [(line.debit_minor, line.credit_minor) for line in cash_stmt.lines] == [
        (5000, 0),
        (0, 1500),
        (2000, 0),
    ]
    assert [line.running_balance_minor for line in cash_stmt.lines] == [5000, 3500, 5500]
    assert cash_stmt.opening_balance_minor == 0
    assert cash_stmt.closing_balance_minor == 5500
    assert cash_stmt.closing_balance_minor == led.balance_minor(cash.id)
    assert cash_stmt.total == 3
    assert cash_stmt.has_more is False

    # Revenue grows with credits, so its running balance signs flip.
    revenue_stmt = led.statement(revenue.id)
    assert [(line.debit_minor, line.credit_minor) for line in revenue_stmt.lines] == [
        (0, 5000),
        (1500, 0),
        (0, 2000),
    ]
    assert [line.running_balance_minor for line in revenue_stmt.lines] == [5000, 3500, 5500]
    assert revenue_stmt.closing_balance_minor == led.balance_minor(revenue.id)


def test_statement_pagination_keeps_running_balance(book):
    led, cash, revenue = book
    for i, amount in enumerate([1000, 2000, 3000, 4000], start=1):
        _post_sale(led, cash, revenue, amount, f"stmt-page-{i}")

    page1 = led.statement(cash.id, limit=3, offset=0)
    assert [line.running_balance_minor for line in page1.lines] == [1000, 3000, 6000]
    assert page1.opening_balance_minor == 0
    assert page1.closing_balance_minor == 6000
    assert page1.total == 4
    assert page1.has_more is True

    page2 = led.statement(cash.id, limit=3, offset=3)
    assert [line.running_balance_minor for line in page2.lines] == [10000]
    # Page two opens where page one closed, it does not restart at zero.
    assert page2.opening_balance_minor == 6000
    assert page2.closing_balance_minor == 10000
    assert page2.has_more is False

    past_end = led.statement(cash.id, limit=3, offset=10)
    assert past_end.lines == []
    assert past_end.opening_balance_minor == 10000
    assert past_end.closing_balance_minor == 10000
    assert past_end.total == 4
    assert past_end.has_more is False

    with pytest.raises(LedgerError, match="limit"):
        led.statement(cash.id, limit=0)
    with pytest.raises(LedgerError, match="offset"):
        led.statement(cash.id, offset=-1)


def test_statement_empty_account(book):
    led, cash, _revenue = book
    stmt = led.statement(cash.id)
    assert stmt.lines == []
    assert stmt.total == 0
    assert stmt.opening_balance_minor == 0
    assert stmt.closing_balance_minor == 0
    assert stmt.has_more is False


def test_statement_shows_reversal_line(book):
    led, cash, revenue = book
    entry = _post_sale(led, cash, revenue, 700, "stmt-rev-1")
    reversal = led.reverse_entry(entry.id, "stmt-rev-2")
    stmt = led.statement(cash.id)
    assert [line.running_balance_minor for line in stmt.lines] == [700, 0]
    assert stmt.lines[0].reversed_by_entry_id == reversal.id
    assert stmt.lines[1].entry_id == reversal.id
    assert stmt.lines[1].reverses_entry_id == entry.id
    assert stmt.closing_balance_minor == 0


def _post_entry_api(client, headers, cash, revenue, amount, key):
    return client.post(
        "/entries",
        json={
            "description": "Sale",
            "idempotency_key": key,
            "lines": [
                {"account_id": cash["id"], "debit_minor": amount},
                {"account_id": revenue["id"], "credit_minor": amount},
            ],
        },
        headers=headers,
    )


def test_api_statement_pagination_empty_and_isolation(client):
    alice = _sandbox_headers(client)
    bob = _sandbox_headers(client)
    cash = _make_account(client, alice, "Cash", "asset")
    revenue = _make_account(client, alice, "Sales", "revenue")

    # Empty account: a clean zero statement, not an error.
    empty = client.get(f"/accounts/{cash['id']}/statement", headers=alice)
    assert empty.status_code == 200
    assert empty.json()["lines"] == []
    assert empty.json()["total"] == 0
    assert empty.json()["opening_balance_minor"] == 0
    assert empty.json()["closing_balance_minor"] == 0
    assert empty.json()["has_more"] is False

    for i, amount in enumerate([1000, 2500, 500], start=1):
        assert _post_entry_api(client, alice, cash, revenue, amount, f"api-stmt-{i}").status_code == 201

    page1 = client.get(
        f"/accounts/{cash['id']}/statement", params={"limit": 2}, headers=alice
    ).json()
    assert [line["running_balance_minor"] for line in page1["lines"]] == [1000, 3500]
    assert page1["account"]["id"] == cash["id"]
    assert page1["account"]["balance_minor"] == 4000
    assert page1["opening_balance_minor"] == 0
    assert page1["closing_balance_minor"] == 3500
    assert page1["total"] == 3
    assert page1["has_more"] is True

    page2 = client.get(
        f"/accounts/{cash['id']}/statement",
        params={"limit": 2, "offset": 2},
        headers=alice,
    ).json()
    assert [line["running_balance_minor"] for line in page2["lines"]] == [4000]
    assert page2["opening_balance_minor"] == 3500
    assert page2["closing_balance_minor"] == 4000
    assert page2["has_more"] is False

    # Per key scoping: Bob gets not found, and no key gets 401.
    assert client.get(f"/accounts/{cash['id']}/statement", headers=bob).status_code == 404
    assert client.get(f"/accounts/{cash['id']}/statement").status_code == 401
    # Bad pagination is rejected at the boundary.
    bad = client.get(
        f"/accounts/{cash['id']}/statement", params={"limit": 0}, headers=alice
    )
    assert bad.status_code == 422


def test_default_sandbox_key_has_full_access(client):
    # No body at all, the way existing clients already call it.
    issued = client.post("/sandbox/api-keys")
    assert issued.status_code == 201
    assert issued.json()["scopes"] == ["read", "write"]
    assert set(issued.json()) == {"api_key", "scopes", "note"}
    headers = {"X-API-Key": issued.json()["api_key"]}
    cash = _make_account(client, headers, "Cash", "asset")
    assert client.get(f"/accounts/{cash['id']}", headers=headers).status_code == 200
    assert client.get("/trial-balance", headers=headers).status_code == 200

    # An empty body and an empty object also mean full access.
    assert client.post("/sandbox/api-keys", json={}).json()["scopes"] == ["read", "write"]
    assert client.post(
        "/sandbox/api-keys", json={"scopes": None}
    ).json()["scopes"] == ["read", "write"]


def test_read_only_key_can_read_but_cannot_write(client):
    alice = _sandbox_headers(client)
    alice_cash = _make_account(client, alice, "Cash", "asset")
    alice_revenue = _make_account(client, alice, "Sales", "revenue")
    entry = _post_entry_api(client, alice, alice_cash, alice_revenue, 1000, "scope-sale-1")
    assert entry.status_code == 201

    issued = client.post("/sandbox/api-keys", json={"scopes": ["read"]})
    assert issued.status_code == 201
    assert issued.json()["scopes"] == ["read"]
    reader = {"X-API-Key": issued.json()["api_key"]}

    # Seed a book owned by the read only key, the way a real deployment
    # would issue a read only key against existing data.
    owner = main.ledger.authenticate(issued.json()["api_key"]).id
    seeded = main.ledger.create_account(
        "Cash", AccountType.ASSET, "NGN", owner_key_id=owner
    )

    # Every read route works.
    assert client.get("/accounts", headers=reader).status_code == 200
    assert client.get(f"/accounts/{seeded.id}", headers=reader).status_code == 200
    statement = client.get(f"/accounts/{seeded.id}/statement", headers=reader)
    assert statement.status_code == 200
    assert client.get("/entries", headers=reader).status_code == 200
    assert client.get("/trial-balance", headers=reader).status_code == 200
    # Per key isolation is unchanged: Alice's books still read as not found.
    assert client.get(f"/accounts/{alice_cash['id']}", headers=reader).status_code == 404
    assert client.get(f"/entries/{entry.json()['id']}", headers=reader).status_code == 404

    # Every write route is 403 with the usual detail shape.
    for response in [
        client.post(
            "/accounts",
            json={"name": "Cash", "type": "asset", "currency": "NGN"},
            headers=reader,
        ),
        client.post(
            "/entries",
            json={
                "description": "Sale",
                "idempotency_key": "scope-write-1",
                "lines": [
                    {"account_id": seeded.id, "debit_minor": 100},
                    {"account_id": seeded.id, "credit_minor": 100},
                ],
            },
            headers=reader,
        ),
        client.post(
            f"/entries/{entry.json()['id']}/reverse",
            json={"idempotency_key": "scope-write-2"},
            headers=reader,
        ),
    ]:
        assert response.status_code == 403
        assert response.json() == {
            "detail": "API key does not have the 'write' scope"
        }


def test_write_scope_implies_read(client):
    issued = client.post("/sandbox/api-keys", json={"scopes": ["write"]})
    assert issued.status_code == 201
    # Write implies read, and the stored scopes say so plainly.
    assert issued.json()["scopes"] == ["read", "write"]
    headers = {"X-API-Key": issued.json()["api_key"]}
    cash = _make_account(client, headers, "Cash", "asset")
    assert client.get(f"/accounts/{cash['id']}", headers=headers).status_code == 200

    explicit = client.post(
        "/sandbox/api-keys", json={"scopes": ["write", "read", "read"]}
    )
    assert explicit.json()["scopes"] == ["read", "write"]


def test_unknown_or_empty_scope_rejected(client):
    for body in [
        {"scopes": ["admin"]},
        {"scopes": ["read", "admin"]},
        {"scopes": []},
        {"scopes": "read"},
    ]:
        assert client.post("/sandbox/api-keys", json=body).status_code == 422

    led = Ledger()
    with pytest.raises(LedgerError, match="unknown scope"):
        led.create_api_key("sandbox", scopes=["admin"])
    with pytest.raises(LedgerError, match="must not be empty"):
        led.create_api_key("sandbox", scopes=[])


def test_scopes_survive_restart(tmp_path):
    db = tmp_path / "ledger.db"
    led = Ledger(db)
    _key, raw_read = led.create_api_key("sandbox", scopes=["read"])
    _key, raw_full = led.create_api_key("sandbox")
    led.close()

    reopened = Ledger(db)
    read_key = reopened.authenticate(raw_read)
    assert read_key.scopes == ("read",)
    assert read_key.has_scope("read")
    assert not read_key.has_scope("write")
    assert reopened.authenticate(raw_full).scopes == ("read", "write")
    reopened.close()


def test_legacy_key_without_scopes_keeps_full_access(tmp_path, monkeypatch):
    # A database written before scopes existed: no scopes column at all.
    db = tmp_path / "legacy.db"
    raw = "lk_legacy-key-for-test"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE api_keys ("
        " id TEXT PRIMARY KEY,"
        " name TEXT NOT NULL,"
        " key_hash TEXT NOT NULL UNIQUE,"
        " created_at TEXT NOT NULL,"
        " revoked INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "INSERT INTO api_keys (id, name, key_hash, created_at, revoked)"
        " VALUES (?, ?, ?, ?, 0)",
        ("legacy-key-id", "sandbox", hash_api_key(raw), datetime.now(UTC).isoformat()),
    )
    conn.commit()
    conn.close()

    led = Ledger(db)
    legacy = led.authenticate(raw)
    assert legacy.scopes == ("read", "write")
    led.close()

    # Opening again after the migration still reads as full access, and
    # the key can still write and read through the API.
    reopened = Ledger(db)
    assert reopened.authenticate(raw).scopes == ("read", "write")
    monkeypatch.setattr(main, "ledger", reopened)
    main._hits.clear()
    try:
        client = TestClient(app)
        headers = {"X-API-Key": raw}
        cash = _make_account(client, headers, "Cash", "asset")
        revenue = _make_account(client, headers, "Sales", "revenue")
        posted = _post_entry_api(client, headers, cash, revenue, 500, "legacy-sale-1")
        assert posted.status_code == 201
        assert client.get("/trial-balance", headers=headers).status_code == 200
    finally:
        main._hits.clear()
        reopened.close()
