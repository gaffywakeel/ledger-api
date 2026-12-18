"""Double entry ledger core.

Money is stored as integer minor units (kobo, cents). Entries are append
only: a mistake is fixed with a reversing entry, never by editing history.
Every journal entry must balance, total debits equal total credits.
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


class AccountType(str, Enum):
    ASSET = "asset"
    LIABILITY = "liability"
    EQUITY = "equity"
    REVENUE = "revenue"
    EXPENSE = "expense"


# Accounts that grow with a debit. The rest grow with a credit.
DEBIT_NORMAL = {AccountType.ASSET, AccountType.EXPENSE}


class LedgerError(ValueError):
    pass


@dataclass
class Account:
    id: str
    name: str
    type: AccountType
    currency: str
    created_at: datetime


@dataclass
class Line:
    account_id: str
    debit_minor: int = 0
    credit_minor: int = 0


@dataclass
class JournalEntry:
    id: str
    description: str
    lines: list[Line]
    idempotency_key: str
    created_at: datetime
    reverses_entry_id: str | None = None
    reversed_by_entry_id: str | None = None


@dataclass
class ApiKey:
    id: str
    name: str
    key_hash: str
    created_at: datetime
    revoked: bool = False


def hash_api_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class Ledger:
    def __init__(self) -> None:
        self.accounts: dict[str, Account] = {}
        self.entries: dict[str, JournalEntry] = {}
        self._by_idempotency: dict[str, str] = {}
        self.api_keys: dict[str, ApiKey] = {}

    # API keys -----------------------------------------------------------
    def create_api_key(self, name: str) -> tuple[ApiKey, str]:
        raw = "lk_" + secrets.token_urlsafe(32)
        key = ApiKey(
            id=str(uuid.uuid4()),
            name=name,
            key_hash=hash_api_key(raw),
            created_at=datetime.now(timezone.utc),
        )
        self.api_keys[key.key_hash] = key
        return key, raw

    def verify_api_key(self, raw: str) -> bool:
        key = self.api_keys.get(hash_api_key(raw))
        return bool(key and not key.revoked)

    # Accounts -----------------------------------------------------------
    def create_account(self, name: str, type: AccountType, currency: str) -> Account:
        if not name.strip():
            raise LedgerError("account name must not be empty")
        if len(currency) != 3 or not currency.isalpha():
            raise LedgerError("currency must be a 3 letter code")
        account = Account(
            id=str(uuid.uuid4()),
            name=name.strip(),
            type=type,
            currency=currency.upper(),
            created_at=datetime.now(timezone.utc),
        )
        self.accounts[account.id] = account
        return account

    def get_account(self, account_id: str) -> Account:
        account = self.accounts.get(account_id)
        if account is None:
            raise LedgerError("account not found")
        return account

    # Entries ------------------------------------------------------------
    def post_entry(
        self,
        description: str,
        lines: list[Line],
        idempotency_key: str,
        reverses_entry_id: str | None = None,
    ) -> JournalEntry:
        if not idempotency_key.strip():
            raise LedgerError("idempotency key is required")
        existing_id = self._by_idempotency.get(idempotency_key)
        if existing_id:
            return self.entries[existing_id]
        if len(lines) < 2:
            raise LedgerError("an entry needs at least two lines")
        currencies = set()
        total_debit = 0
        total_credit = 0
        for line in lines:
            account = self.get_account(line.account_id)
            currencies.add(account.currency)
            if line.debit_minor < 0 or line.credit_minor < 0:
                raise LedgerError("amounts must not be negative")
            if (line.debit_minor > 0) == (line.credit_minor > 0):
                raise LedgerError("each line is either a debit or a credit")
            total_debit += line.debit_minor
            total_credit += line.credit_minor
        if len(currencies) != 1:
            raise LedgerError("all lines must share one currency")
        if total_debit != total_credit:
            raise LedgerError("entry does not balance")
        if total_debit == 0:
            raise LedgerError("entry amount must be greater than zero")
        entry = JournalEntry(
            id=str(uuid.uuid4()),
            description=description.strip(),
            lines=lines,
            idempotency_key=idempotency_key,
            created_at=datetime.now(timezone.utc),
            reverses_entry_id=reverses_entry_id,
        )
        self.entries[entry.id] = entry
        self._by_idempotency[idempotency_key] = entry.id
        return entry

    def reverse_entry(self, entry_id: str, idempotency_key: str) -> JournalEntry:
        original = self.entries.get(entry_id)
        if original is None:
            raise LedgerError("entry not found")
        if original.reversed_by_entry_id:
            raise LedgerError("entry has already been reversed")
        flipped = [
            Line(
                account_id=line.account_id,
                debit_minor=line.credit_minor,
                credit_minor=line.debit_minor,
            )
            for line in original.lines
        ]
        reversal = self.post_entry(
            description=f"Reversal of: {original.description}",
            lines=flipped,
            idempotency_key=idempotency_key,
            reverses_entry_id=original.id,
        )
        original.reversed_by_entry_id = reversal.id
        return reversal

    # Balances -----------------------------------------------------------
    def balance_minor(self, account_id: str) -> int:
        account = self.get_account(account_id)
        total = 0
        for entry in self.entries.values():
            for line in entry.lines:
                if line.account_id != account_id:
                    continue
                if account.type in DEBIT_NORMAL:
                    total += line.debit_minor - line.credit_minor
                else:
                    total += line.credit_minor - line.debit_minor
        return total

    def trial_balance(self) -> dict[str, int]:
        return {aid: self.balance_minor(aid) for aid in self.accounts}
