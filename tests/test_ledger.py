import pytest
from fastapi.testclient import TestClient

from app.ledger import AccountType, Ledger, LedgerError, Line
from app.main import app, ledger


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
