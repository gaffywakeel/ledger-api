import pytest
from fastapi.testclient import TestClient

from app import main
from app.ledger import AccountType, ConflictError, Ledger, LedgerError, Line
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
