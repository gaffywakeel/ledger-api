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


def _make_account(client, headers, name, type_, currency="NGN"):
    return client.post(
        "/accounts",
        json={"name": name, "type": type_, "currency": currency},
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
    assert client.get("/accounts", headers=bob).json() == {
        "accounts": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }
    assert client.get("/entries", headers=bob).json() == {
        "entries": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }
    assert client.get("/trial-balance", headers=bob).json() == {
        "accounts": [],
        "totals": [],
    }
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


def test_api_accounts_pagination_pages_without_overlap_or_gaps(client):
    headers = _sandbox_headers(client)
    created = [
        _make_account(client, headers, f"Account {i}", "asset")["id"]
        for i in range(5)
    ]

    # No params keeps the old call working: first page, default limit 50.
    default = client.get("/accounts", headers=headers).json()
    assert [a["id"] for a in default["accounts"]] == created
    assert default["total"] == 5
    assert default["limit"] == 50
    assert default["offset"] == 0
    assert default["has_more"] is False

    pages = [
        client.get(
            "/accounts", params={"limit": 2, "offset": offset}, headers=headers
        ).json()
        for offset in (0, 2, 4)
    ]
    paged_ids = [a["id"] for page in pages for a in page["accounts"]]
    # Oldest first, in creation order, with no overlap and no gaps.
    assert paged_ids == created
    assert [len(page["accounts"]) for page in pages] == [2, 2, 1]
    assert [page["total"] for page in pages] == [5, 5, 5]
    assert [page["limit"] for page in pages] == [2, 2, 2]
    assert [page["offset"] for page in pages] == [0, 2, 4]
    assert [page["has_more"] for page in pages] == [True, True, False]

    # A page past the end is empty, not an error, and total still counts all.
    past_end = client.get(
        "/accounts", params={"limit": 2, "offset": 99}, headers=headers
    ).json()
    assert past_end["accounts"] == []
    assert past_end["total"] == 5
    assert past_end["has_more"] is False


def test_api_entries_pagination_pages_without_overlap_or_gaps(client):
    headers = _sandbox_headers(client)
    cash = _make_account(client, headers, "Cash", "asset")
    revenue = _make_account(client, headers, "Sales", "revenue")
    posted = []
    for i in range(5):
        response = _post_entry_api(
            client, headers, cash, revenue, 100 * (i + 1), f"page-entry-{i}"
        )
        assert response.status_code == 201
        posted.append(response.json()["id"])

    default = client.get("/entries", headers=headers).json()
    assert [e["id"] for e in default["entries"]] == posted
    assert default["total"] == 5
    assert default["limit"] == 50
    assert default["offset"] == 0
    assert default["has_more"] is False

    pages = [
        client.get(
            "/entries", params={"limit": 2, "offset": offset}, headers=headers
        ).json()
        for offset in (0, 2, 4)
    ]
    paged_ids = [e["id"] for page in pages for e in page["entries"]]
    # Oldest first, in posting order, with no overlap and no gaps.
    assert paged_ids == posted
    assert [len(page["entries"]) for page in pages] == [2, 2, 1]
    assert [page["total"] for page in pages] == [5, 5, 5]
    assert [page["has_more"] for page in pages] == [True, True, False]

    past_end = client.get(
        "/entries", params={"limit": 2, "offset": 99}, headers=headers
    ).json()
    assert past_end["entries"] == []
    assert past_end["total"] == 5
    assert past_end["has_more"] is False


def test_api_list_pagination_rejects_out_of_range_params(client):
    headers = _sandbox_headers(client)
    _make_account(client, headers, "Cash", "asset")
    for path in ("/accounts", "/entries"):
        for params in (
            {"limit": 0},
            {"limit": 201},
            {"limit": -1},
            {"offset": -1},
            {"limit": "abc"},
            {"offset": "abc"},
        ):
            response = client.get(path, params=params, headers=headers)
            assert response.status_code == 422, (path, params)
        # The bounds themselves are fine.
        assert (
            client.get(path, params={"limit": 1}, headers=headers).status_code
            == 200
        )
        assert (
            client.get(path, params={"limit": 200}, headers=headers).status_code
            == 200
        )


def test_api_list_pagination_keeps_per_key_isolation(client):
    alice = _sandbox_headers(client)
    bob = _sandbox_headers(client)
    cash = _make_account(client, alice, "Cash", "asset")
    revenue = _make_account(client, alice, "Sales", "revenue")
    assert (
        _post_entry_api(client, alice, cash, revenue, 1000, "iso-page-1").status_code
        == 201
    )

    # Bob paging his own empty books sees nothing, and total does not
    # leak how much Alice has.
    accounts = client.get(
        "/accounts", params={"limit": 1, "offset": 0}, headers=bob
    ).json()
    assert accounts == {
        "accounts": [],
        "total": 0,
        "limit": 1,
        "offset": 0,
        "has_more": False,
    }
    entries = client.get(
        "/entries", params={"limit": 1, "offset": 0}, headers=bob
    ).json()
    assert entries == {
        "entries": [],
        "total": 0,
        "limit": 1,
        "offset": 0,
        "has_more": False,
    }
    # Alice's total counts only her own books too.
    assert client.get("/accounts", headers=alice).json()["total"] == 2
    assert client.get("/entries", headers=alice).json()["total"] == 1


def test_read_only_key_can_page_accounts_and_entries(client):
    issued = client.post("/sandbox/api-keys", json={"scopes": ["read"]})
    assert issued.status_code == 201
    reader = {"X-API-Key": issued.json()["api_key"]}

    # Seed books owned by the read only key, like the scope test above.
    owner = main.ledger.authenticate(issued.json()["api_key"]).id
    cash = main.ledger.create_account(
        "Cash", AccountType.ASSET, "NGN", owner_key_id=owner
    )
    revenue = main.ledger.create_account(
        "Sales", AccountType.REVENUE, "NGN", owner_key_id=owner
    )
    for i in range(3):
        main.ledger.post_entry(
            "Sale",
            [Line(cash.id, debit_minor=100), Line(revenue.id, credit_minor=100)],
            f"reader-page-{i}",
            owner_key_id=owner,
        )

    accounts_page1 = client.get(
        "/accounts", params={"limit": 1, "offset": 0}, headers=reader
    )
    assert accounts_page1.status_code == 200
    assert [a["id"] for a in accounts_page1.json()["accounts"]] == [cash.id]
    assert accounts_page1.json()["total"] == 2
    assert accounts_page1.json()["has_more"] is True
    accounts_page2 = client.get(
        "/accounts", params={"limit": 1, "offset": 1}, headers=reader
    ).json()
    assert [a["id"] for a in accounts_page2["accounts"]] == [revenue.id]
    assert accounts_page2["has_more"] is False

    entries_page1 = client.get(
        "/entries", params={"limit": 2, "offset": 0}, headers=reader
    )
    assert entries_page1.status_code == 200
    assert len(entries_page1.json()["entries"]) == 2
    assert entries_page1.json()["total"] == 3
    assert entries_page1.json()["has_more"] is True
    entries_page2 = client.get(
        "/entries", params={"limit": 2, "offset": 2}, headers=reader
    ).json()
    assert len(entries_page2["entries"]) == 1
    assert entries_page2["has_more"] is False


def test_api_list_pagination_empty_books_return_empty_page(client):
    headers = _sandbox_headers(client)
    assert client.get("/accounts", headers=headers).json() == {
        "accounts": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }
    assert client.get("/entries", headers=headers).json() == {
        "entries": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }
    # Explicit paging on empty books is the same clean empty page.
    paged = client.get(
        "/accounts", params={"limit": 10, "offset": 5}, headers=headers
    ).json()
    assert paged == {
        "accounts": [],
        "total": 0,
        "limit": 10,
        "offset": 5,
        "has_more": False,
    }


def test_trial_balance_totals_balance_per_currency(book):
    led, cash, revenue = book
    led.post_entry("Sale", [Line(cash.id, debit_minor=5000), Line(revenue.id, credit_minor=5000)], "key-tb-1")
    usd_cash = led.create_account("USD Cash", AccountType.ASSET, "USD")
    usd_rev = led.create_account("USD Sales", AccountType.REVENUE, "USD")
    led.post_entry("USD sale", [Line(usd_cash.id, debit_minor=700), Line(usd_rev.id, credit_minor=700)], "key-tb-2")
    totals = led.trial_balance_totals()
    assert [(t.currency, t.total_debit_minor, t.total_credit_minor, t.balanced) for t in totals] == [
        ("NGN", 5000, 5000, True),
        ("USD", 700, 700, True),
    ]


def test_trial_balance_abnormal_balance_flips_side(book):
    led, cash, _revenue = book
    # Spend from an empty cash account: cash goes abnormal (negative),
    # so it counts on the credit side of the trial balance.
    rent = led.create_account("Rent", AccountType.EXPENSE, "NGN")
    led.post_entry("Rent", [Line(rent.id, debit_minor=3000), Line(cash.id, credit_minor=3000)], "key-tb-3")
    assert led.balance_minor(cash.id) == -3000
    (totals,) = led.trial_balance_totals()
    assert totals.total_debit_minor == 3000
    assert totals.total_credit_minor == 3000
    assert totals.balanced is True


def test_trial_balance_totals_empty_and_zero_books():
    led = Ledger()
    assert led.trial_balance_totals() == []
    led.create_account("Cash", AccountType.ASSET, "NGN")
    (totals,) = led.trial_balance_totals()
    assert (totals.currency, totals.total_debit_minor, totals.total_credit_minor) == ("NGN", 0, 0)
    assert totals.balanced is True


def test_api_trial_balance_totals_and_isolation(client):
    alice = _sandbox_headers(client)
    bob = _sandbox_headers(client)
    cash = _make_account(client, alice, "Cash", "asset")
    revenue = _make_account(client, alice, "Sales", "revenue")
    client.post(
        "/entries",
        json={
            "description": "Sale",
            "idempotency_key": "tb-sale-0001",
            "lines": [
                {"account_id": cash["id"], "debit_minor": 2500},
                {"account_id": revenue["id"], "credit_minor": 2500},
            ],
        },
        headers=alice,
    )
    body = client.get("/trial-balance", headers=alice).json()
    assert len(body["accounts"]) == 2
    assert body["totals"] == [
        {
            "currency": "NGN",
            "total_debit_minor": 2500,
            "total_credit_minor": 2500,
            "balanced": True,
        }
    ]
    assert client.get("/trial-balance", headers=bob).json() == {
        "accounts": [],
        "totals": [],
    }


def _filter_book(client, headers):
    """A mixed book: two NGN assets, one USD asset, NGN and USD revenue."""
    return {
        "cash": _make_account(client, headers, "Cash", "asset", "NGN"),
        "bank": _make_account(client, headers, "Bank", "asset", "NGN"),
        "usd_cash": _make_account(client, headers, "USD Cash", "asset", "USD"),
        "sales": _make_account(client, headers, "Sales", "revenue", "NGN"),
        "usd_sales": _make_account(client, headers, "USD Sales", "revenue", "USD"),
    }


def test_api_accounts_filter_by_type(client):
    headers = _sandbox_headers(client)
    book = _filter_book(client, headers)

    body = client.get("/accounts", params={"type": "asset"}, headers=headers).json()
    assert [a["id"] for a in body["accounts"]] == [
        book["cash"]["id"],
        book["bank"]["id"],
        book["usd_cash"]["id"],
    ]
    assert all(a["type"] == "asset" for a in body["accounts"])
    assert body["total"] == 3
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert body["has_more"] is False

    revenue = client.get(
        "/accounts", params={"type": "revenue"}, headers=headers
    ).json()
    assert [a["id"] for a in revenue["accounts"]] == [
        book["sales"]["id"],
        book["usd_sales"]["id"],
    ]
    assert revenue["total"] == 2

    # No filter still returns everything, in the same shape as before.
    everything = client.get("/accounts", headers=headers).json()
    assert everything["total"] == 5
    assert set(everything) == {"accounts", "total", "limit", "offset", "has_more"}


def test_api_accounts_filter_by_currency(client):
    headers = _sandbox_headers(client)
    book = _filter_book(client, headers)

    body = client.get("/accounts", params={"currency": "USD"}, headers=headers).json()
    assert [a["id"] for a in body["accounts"]] == [
        book["usd_cash"]["id"],
        book["usd_sales"]["id"],
    ]
    assert all(a["currency"] == "USD" for a in body["accounts"])
    assert body["total"] == 2
    assert body["has_more"] is False

    # Currency codes are stored uppercase, so a lowercase filter matches
    # the same accounts instead of reading as no match.
    lower = client.get(
        "/accounts", params={"currency": "usd"}, headers=headers
    ).json()
    assert [a["id"] for a in lower["accounts"]] == [
        book["usd_cash"]["id"],
        book["usd_sales"]["id"],
    ]
    assert lower["total"] == 2


def test_api_accounts_filter_by_type_and_currency(client):
    headers = _sandbox_headers(client)
    book = _filter_book(client, headers)

    body = client.get(
        "/accounts",
        params={"type": "asset", "currency": "NGN"},
        headers=headers,
    ).json()
    assert [a["id"] for a in body["accounts"]] == [
        book["cash"]["id"],
        book["bank"]["id"],
    ]
    assert body["total"] == 2

    single = client.get(
        "/accounts",
        params={"type": "revenue", "currency": "USD"},
        headers=headers,
    ).json()
    assert [a["id"] for a in single["accounts"]] == [book["usd_sales"]["id"]]
    assert single["total"] == 1


def test_api_accounts_filter_with_no_match_returns_empty_page(client):
    headers = _sandbox_headers(client)
    _filter_book(client, headers)

    for params in (
        {"type": "liability"},
        {"currency": "EUR"},
        {"type": "asset", "currency": "EUR"},
        {"type": "equity", "currency": "NGN"},
    ):
        response = client.get("/accounts", params=params, headers=headers)
        assert response.status_code == 200, params
        assert response.json() == {
            "accounts": [],
            "total": 0,
            "limit": 50,
            "offset": 0,
            "has_more": False,
        }


def test_api_accounts_filter_applies_before_pagination(client):
    headers = _sandbox_headers(client)
    book = _filter_book(client, headers)
    # A fourth asset so the filtered set spans more than one page of 2.
    savings = _make_account(client, headers, "Savings", "asset", "USD")
    asset_ids = [
        book["cash"]["id"],
        book["bank"]["id"],
        book["usd_cash"]["id"],
        savings["id"],
    ]

    pages = [
        client.get(
            "/accounts",
            params={"type": "asset", "limit": 2, "offset": offset},
            headers=headers,
        ).json()
        for offset in (0, 2, 4)
    ]
    # Total and has_more describe the 4 filtered assets, not all 6
    # accounts, and the pages cover the filtered set with no gaps.
    assert [a["id"] for page in pages for a in page["accounts"]] == asset_ids
    assert [len(page["accounts"]) for page in pages] == [2, 2, 0]
    assert [page["total"] for page in pages] == [4, 4, 4]
    assert [page["has_more"] for page in pages] == [True, False, False]

    # Same for a currency filter: 3 USD accounts over pages of 2.
    usd_page1 = client.get(
        "/accounts",
        params={"currency": "USD", "limit": 2, "offset": 0},
        headers=headers,
    ).json()
    usd_page2 = client.get(
        "/accounts",
        params={"currency": "USD", "limit": 2, "offset": 2},
        headers=headers,
    ).json()
    assert usd_page1["total"] == 3
    assert usd_page1["has_more"] is True
    assert [a["id"] for a in usd_page2["accounts"]] == [savings["id"]]
    assert usd_page2["total"] == 3
    assert usd_page2["has_more"] is False


def test_api_accounts_filter_keeps_isolation_and_read_scope(client):
    alice = _sandbox_headers(client)
    bob = _sandbox_headers(client)
    _filter_book(client, alice)

    # Bob filtering his own empty books sees nothing, and the filtered
    # total does not leak how many matching accounts Alice has.
    for params in ({"type": "asset"}, {"currency": "NGN"}, {"type": "asset", "currency": "USD"}):
        body = client.get("/accounts", params=params, headers=bob).json()
        assert body == {
            "accounts": [],
            "total": 0,
            "limit": 50,
            "offset": 0,
            "has_more": False,
        }, params

    # A read only key can filter its own books, like any other read.
    issued = client.post("/sandbox/api-keys", json={"scopes": ["read"]})
    assert issued.status_code == 201
    reader = {"X-API-Key": issued.json()["api_key"]}
    owner = main.ledger.authenticate(issued.json()["api_key"]).id
    seeded_cash = main.ledger.create_account(
        "Cash", AccountType.ASSET, "NGN", owner_key_id=owner
    )
    main.ledger.create_account(
        "Sales", AccountType.REVENUE, "NGN", owner_key_id=owner
    )
    body = client.get(
        "/accounts", params={"type": "asset"}, headers=reader
    )
    assert body.status_code == 200
    assert [a["id"] for a in body.json()["accounts"]] == [seeded_cash.id]
    assert body.json()["total"] == 1
    # Filtering does not widen what the read only key can see.
    assert client.get(
        "/accounts", params={"currency": "USD"}, headers=reader
    ).json()["total"] == 0

    # No key is still 401, filtered or not.
    assert client.get("/accounts", params={"type": "asset"}).status_code == 401


def test_api_accounts_filter_rejects_invalid_values(client):
    headers = _sandbox_headers(client)
    _filter_book(client, headers)

    for params in (
        {"type": "bogus"},
        {"type": "ASSET"},
        {"type": ""},
        {"currency": "NG"},
        {"currency": "NGNX"},
        {"currency": "N1N"},
        {"currency": "123"},
        {"currency": ""},
        {"type": "asset", "currency": "NG"},
        {"type": "bogus", "currency": "NGN"},
    ):
        response = client.get("/accounts", params=params, headers=headers)
        assert response.status_code == 422, params

    # Every real type and a well formed currency are accepted.
    for type_ in ("asset", "liability", "equity", "revenue", "expense"):
        response = client.get(
            "/accounts", params={"type": type_}, headers=headers
        )
        assert response.status_code == 200, type_
    assert (
        client.get(
            "/accounts", params={"currency": "NGN"}, headers=headers
        ).status_code
        == 200
    )

    # The core rejects a malformed currency the same way.
    led = Ledger()
    with pytest.raises(LedgerError, match="3 letter"):
        led.list_accounts_page(currency="NG")
    with pytest.raises(LedgerError, match="3 letter"):
        led.list_accounts(currency="N1N")


def _entry_filter_book(client, headers):
    """NGN and USD entries across three asset accounts, oldest first."""
    book = _filter_book(client, headers)
    posted = []
    for cash, revenue, amount, key in (
        (book["cash"], book["sales"], 1000, "entry-filter-1"),
        (book["bank"], book["sales"], 2000, "entry-filter-2"),
        (book["usd_cash"], book["usd_sales"], 3000, "entry-filter-3"),
        (book["cash"], book["sales"], 4000, "entry-filter-4"),
        (book["usd_cash"], book["usd_sales"], 5000, "entry-filter-5"),
    ):
        response = _post_entry_api(client, headers, cash, revenue, amount, key)
        assert response.status_code == 201
        posted.append(response.json()["id"])
    return book, posted


def test_api_entries_filter_by_account(client):
    headers = _sandbox_headers(client)
    book, posted = _entry_filter_book(client, headers)

    body = client.get(
        "/entries", params={"account_id": book["cash"]["id"]}, headers=headers
    ).json()
    # Only entries with a line on Cash, oldest first.
    assert [e["id"] for e in body["entries"]] == [posted[0], posted[3]]
    assert body["total"] == 2
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert body["has_more"] is False

    # The revenue side matches too, not just the debit line.
    sales = client.get(
        "/entries", params={"account_id": book["sales"]["id"]}, headers=headers
    ).json()
    assert [e["id"] for e in sales["entries"]] == [posted[0], posted[1], posted[3]]
    assert sales["total"] == 3

    # No filter still returns everything, in the same shape as before.
    everything = client.get("/entries", headers=headers).json()
    assert [e["id"] for e in everything["entries"]] == posted
    assert everything["total"] == 5
    assert set(everything) == {"entries", "total", "limit", "offset", "has_more"}


def test_api_entries_filter_by_currency(client):
    headers = _sandbox_headers(client)
    _book, posted = _entry_filter_book(client, headers)

    body = client.get(
        "/entries", params={"currency": "USD"}, headers=headers
    ).json()
    assert [e["id"] for e in body["entries"]] == [posted[2], posted[4]]
    assert body["total"] == 2
    assert body["has_more"] is False

    ngn = client.get(
        "/entries", params={"currency": "NGN"}, headers=headers
    ).json()
    assert [e["id"] for e in ngn["entries"]] == [posted[0], posted[1], posted[3]]
    assert ngn["total"] == 3

    # Currency codes are stored uppercase, so a lowercase filter matches
    # the same entries instead of reading as no match.
    lower = client.get(
        "/entries", params={"currency": "usd"}, headers=headers
    ).json()
    assert [e["id"] for e in lower["entries"]] == [posted[2], posted[4]]
    assert lower["total"] == 2

    # A well formed currency with no entries is an empty page, not 422.
    empty = client.get(
        "/entries", params={"currency": "EUR"}, headers=headers
    )
    assert empty.status_code == 200
    assert empty.json() == {
        "entries": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }


def test_api_entries_filter_by_account_and_currency(client):
    headers = _sandbox_headers(client)
    book, posted = _entry_filter_book(client, headers)

    body = client.get(
        "/entries",
        params={"account_id": book["cash"]["id"], "currency": "NGN"},
        headers=headers,
    ).json()
    assert [e["id"] for e in body["entries"]] == [posted[0], posted[3]]
    assert body["total"] == 2

    single = client.get(
        "/entries",
        params={"account_id": book["usd_cash"]["id"], "currency": "usd"},
        headers=headers,
    ).json()
    assert [e["id"] for e in single["entries"]] == [posted[2], posted[4]]
    assert single["total"] == 2

    # The filters intersect: Cash has entries and USD has entries, but
    # no entry is both, so the page is empty rather than either set.
    crossed = client.get(
        "/entries",
        params={"account_id": book["cash"]["id"], "currency": "USD"},
        headers=headers,
    )
    assert crossed.status_code == 200
    assert crossed.json() == {
        "entries": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }


def test_api_entries_filter_applies_before_pagination(client):
    headers = _sandbox_headers(client)
    book, posted = _entry_filter_book(client, headers)

    # 3 NGN entries over pages of 2: total and has_more describe the
    # filtered set, not all 5 entries, with no overlap or gaps.
    pages = [
        client.get(
            "/entries",
            params={"currency": "NGN", "limit": 2, "offset": offset},
            headers=headers,
        ).json()
        for offset in (0, 2, 4)
    ]
    assert [e["id"] for page in pages for e in page["entries"]] == [
        posted[0],
        posted[1],
        posted[3],
    ]
    assert [len(page["entries"]) for page in pages] == [2, 1, 0]
    assert [page["total"] for page in pages] == [3, 3, 3]
    assert [page["has_more"] for page in pages] == [True, False, False]

    # Same under an account filter: 3 Sales entries, one per page.
    first = client.get(
        "/entries",
        params={"account_id": book["sales"]["id"], "limit": 1, "offset": 0},
        headers=headers,
    ).json()
    last = client.get(
        "/entries",
        params={"account_id": book["sales"]["id"], "limit": 1, "offset": 2},
        headers=headers,
    ).json()
    assert [e["id"] for e in first["entries"]] == [posted[0]]
    assert first["total"] == 3
    assert first["has_more"] is True
    assert [e["id"] for e in last["entries"]] == [posted[3]]
    assert last["total"] == 3
    assert last["has_more"] is False


def test_api_entries_filter_by_other_owners_account_is_empty(client):
    alice = _sandbox_headers(client)
    bob = _sandbox_headers(client)
    book, _posted = _entry_filter_book(client, alice)

    # Bob filtering by Alice's account gets the same empty page as an
    # unknown id, so the filter never leaks that her account exists.
    for account_id in (book["cash"]["id"], "no-such-account"):
        response = client.get(
            "/entries", params={"account_id": account_id}, headers=bob
        )
        assert response.status_code == 200, account_id
        assert response.json() == {
            "entries": [],
            "total": 0,
            "limit": 50,
            "offset": 0,
            "has_more": False,
        }

    # Alice filtering by an unknown id reads the same way.
    unknown = client.get(
        "/entries", params={"account_id": "no-such-account"}, headers=alice
    ).json()
    assert unknown["entries"] == []
    assert unknown["total"] == 0

    # Bob's currency filter counts only his own empty books too.
    assert client.get(
        "/entries", params={"currency": "NGN"}, headers=bob
    ).json()["total"] == 0

    # No key is still 401, filtered or not.
    assert client.get(
        "/entries", params={"account_id": book["cash"]["id"]}
    ).status_code == 401
    assert client.get(
        "/entries", params={"currency": "NGN"}
    ).status_code == 401


def test_api_entries_filter_rejects_invalid_currency(client):
    headers = _sandbox_headers(client)
    book, _posted = _entry_filter_book(client, headers)

    for params in (
        {"currency": "NG"},
        {"currency": "NGNX"},
        {"currency": "N1N"},
        {"currency": "123"},
        {"currency": ""},
        {"account_id": book["cash"]["id"], "currency": "NG"},
        {"account_id": ""},
    ):
        response = client.get("/entries", params=params, headers=headers)
        assert response.status_code == 422, params

    # A well formed currency is accepted in either case.
    for currency in ("NGN", "ngn", "USD", "usd"):
        response = client.get(
            "/entries", params={"currency": currency}, headers=headers
        )
        assert response.status_code == 200, currency

    # The core rejects a malformed currency the same way.
    led = Ledger()
    with pytest.raises(LedgerError, match="3 letter"):
        led.list_entries_page(currency="NG")
    with pytest.raises(LedgerError, match="3 letter"):
        led.list_entries(currency="N1N")


def _pin_entry_times(posted):
    """Pin the five filter book entries to known UTC hours, oldest first."""
    for entry_id, hour in zip(posted, (9, 10, 11, 12, 13), strict=True):
        main.ledger.entries[entry_id].created_at = datetime(
            2026, 12, 20, hour, tzinfo=UTC
        )


def test_api_entries_filter_by_created_range_boundaries(client):
    headers = _sandbox_headers(client)
    _book, posted = _entry_filter_book(client, headers)
    _pin_entry_times(posted)

    # created_after is inclusive: the 10:00 entry itself matches.
    after = client.get(
        "/entries",
        params={"created_after": "2026-12-20T10:00:00Z"},
        headers=headers,
    ).json()
    assert [e["id"] for e in after["entries"]] == posted[1:]
    assert after["total"] == 4
    assert after["has_more"] is False
    assert set(after) == {"entries", "total", "limit", "offset", "has_more"}

    # created_before is exclusive: the 12:00 entry itself does not.
    before = client.get(
        "/entries",
        params={"created_before": "2026-12-20T12:00:00+00:00"},
        headers=headers,
    ).json()
    assert [e["id"] for e in before["entries"]] == posted[:3]
    assert before["total"] == 3

    # Both bounds together keep the half open window [10:00, 12:00).
    window = client.get(
        "/entries",
        params={
            "created_after": "2026-12-20T10:00:00Z",
            "created_before": "2026-12-20T12:00:00Z",
        },
        headers=headers,
    ).json()
    assert [e["id"] for e in window["entries"]] == [posted[1], posted[2]]
    assert window["total"] == 2

    # A bound with no offset is read as UTC, the clock created_at
    # is reported in, so it matches the Z form exactly.
    naive = client.get(
        "/entries",
        params={"created_after": "2026-12-20T10:00:00"},
        headers=headers,
    ).json()
    assert [e["id"] for e in naive["entries"]] == posted[1:]

    # An offset bound is converted: 11:00 at +01:00 is 10:00 UTC.
    offset = client.get(
        "/entries",
        params={"created_after": "2026-12-20T11:00:00+01:00"},
        headers=headers,
    ).json()
    assert [e["id"] for e in offset["entries"]] == posted[1:]

    # Fractions finer than a microsecond round up, so a bound just
    # past 10:00 still excludes the 10:00 entry itself.
    fine = client.get(
        "/entries",
        params={"created_after": "2026-12-20T10:00:00.0000001Z"},
        headers=headers,
    ).json()
    assert [e["id"] for e in fine["entries"]] == posted[2:]

    # A valid range with nothing in it is an empty page, not 422.
    empty = client.get(
        "/entries",
        params={
            "created_after": "2026-12-21T00:00:00Z",
            "created_before": "2026-12-22T00:00:00Z",
        },
        headers=headers,
    )
    assert empty.status_code == 200
    assert empty.json() == {
        "entries": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }


def test_api_entries_created_range_intersects_other_filters(client):
    headers = _sandbox_headers(client)
    book, posted = _entry_filter_book(client, headers)
    _pin_entry_times(posted)
    window = {
        "created_after": "2026-12-20T10:00:00Z",
        "created_before": "2026-12-20T13:00:00Z",
    }
    # Window alone: 10:00, 11:00 and 12:00 entries.
    # With currency NGN only the 10:00 and 12:00 entries stay.
    ngn = client.get(
        "/entries", params={**window, "currency": "NGN"}, headers=headers
    ).json()
    assert [e["id"] for e in ngn["entries"]] == [posted[1], posted[3]]
    assert ngn["total"] == 2

    # With the Cash account only the 12:00 entry stays, since the
    # other Cash entry is at 09:00, before the window.
    cash = client.get(
        "/entries",
        params={**window, "account_id": book["cash"]["id"]},
        headers=headers,
    ).json()
    assert [e["id"] for e in cash["entries"]] == [posted[3]]
    assert cash["total"] == 1

    # All three filters together still intersect.
    both = client.get(
        "/entries",
        params={
            **window,
            "account_id": book["usd_cash"]["id"],
            "currency": "USD",
        },
        headers=headers,
    ).json()
    assert [e["id"] for e in both["entries"]] == [posted[2]]
    assert both["total"] == 1

    # Intersecting down to nothing is an empty page, not an error.
    crossed = client.get(
        "/entries",
        params={**window, "account_id": book["cash"]["id"], "currency": "USD"},
        headers=headers,
    )
    assert crossed.status_code == 200
    assert crossed.json()["entries"] == []
    assert crossed.json()["total"] == 0


def test_api_entries_created_range_applies_before_pagination(client):
    headers = _sandbox_headers(client)
    _book, posted = _entry_filter_book(client, headers)
    _pin_entry_times(posted)

    # 4 entries at or after 10:00 over pages of 3: total and
    # has_more describe the filtered set, not all 5 entries.
    pages = [
        client.get(
            "/entries",
            params={
                "created_after": "2026-12-20T10:00:00Z",
                "limit": 3,
                "offset": offset,
            },
            headers=headers,
        ).json()
        for offset in (0, 3, 6)
    ]
    assert [e["id"] for page in pages for e in page["entries"]] == posted[1:]
    assert [len(page["entries"]) for page in pages] == [3, 1, 0]
    assert [page["total"] for page in pages] == [4, 4, 4]
    assert [page["has_more"] for page in pages] == [True, False, False]


def test_api_entries_created_range_rejects_invalid_and_reversed(client):
    headers = _sandbox_headers(client)
    _book, posted = _entry_filter_book(client, headers)
    _pin_entry_times(posted)

    for params in (
        {"created_after": "not-a-datetime"},
        {"created_before": "2026-13-20T10:00:00Z"},
        {"created_after": "2026-12-20"},
        {"created_after": "1700000000"},
        {"created_after": ""},
        {"created_before": "  "},
        # Equal bounds are an empty range, since after is inclusive
        # and before is exclusive.
        {
            "created_after": "2026-12-20T10:00:00Z",
            "created_before": "2026-12-20T10:00:00Z",
        },
        # Reversed, including when offsets hide it: 11:00+01:00 is
        # 10:00 UTC, so this range runs backwards.
        {
            "created_after": "2026-12-20T12:00:00Z",
            "created_before": "2026-12-20T10:00:00Z",
        },
        {
            "created_after": "2026-12-20T10:30:00Z",
            "created_before": "2026-12-20T11:00:00+01:00",
        },
    ):
        response = client.get("/entries", params=params, headers=headers)
        assert response.status_code == 422, params

    # The core rejects the same way, with datetime bounds too.
    led = Ledger()
    with pytest.raises(LedgerError, match="ISO 8601"):
        led.list_entries_page(created_after="2026-12-20")
    with pytest.raises(LedgerError, match="must be before"):
        led.list_entries(
            created_after=datetime(2026, 12, 20, 10, tzinfo=UTC),
            created_before=datetime(2026, 12, 20, 10, tzinfo=UTC),
        )


def test_api_entries_created_range_keeps_isolation_and_read_scope(client):
    alice = _sandbox_headers(client)
    bob = _sandbox_headers(client)
    _book, posted = _entry_filter_book(client, alice)
    _pin_entry_times(posted)
    window = {
        "created_after": "2026-12-20T00:00:00Z",
        "created_before": "2026-12-21T00:00:00Z",
    }

    # The window covers all of Alice's entries, and none of Bob's
    # empty books leak into it.
    assert client.get(
        "/entries", params=window, headers=alice
    ).json()["total"] == 5
    bob_page = client.get("/entries", params=window, headers=bob)
    assert bob_page.status_code == 200
    assert bob_page.json() == {
        "entries": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }

    # No key is still 401, filtered or not.
    assert client.get("/entries", params=window).status_code == 401

    # A read only key can use the range on its own books.
    issued = client.post("/sandbox/api-keys", json={"scopes": ["read"]})
    reader = {"X-API-Key": issued.json()["api_key"]}
    owner = main.ledger.authenticate(issued.json()["api_key"]).id
    cash = main.ledger.create_account(
        "Cash", AccountType.ASSET, "NGN", owner_key_id=owner
    )
    revenue = main.ledger.create_account(
        "Sales", AccountType.REVENUE, "NGN", owner_key_id=owner
    )
    entry = main.ledger.post_entry(
        "Sale",
        [Line(cash.id, debit_minor=100), Line(revenue.id, credit_minor=100)],
        "reader-range-1",
        owner_key_id=owner,
    )
    entry.created_at = datetime(2026, 12, 20, 10, tzinfo=UTC)
    read_page = client.get("/entries", params=window, headers=reader)
    assert read_page.status_code == 200
    assert [e["id"] for e in read_page.json()["entries"]] == [entry.id]
    assert read_page.json()["total"] == 1
