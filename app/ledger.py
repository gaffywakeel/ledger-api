"""Double entry ledger core.

Money is stored as integer minor units (kobo, cents). Entries are append
only: a mistake is fixed with a reversing entry, never by editing history.
Every journal entry must balance, total debits equal total credits.

State can be persisted to SQLite by passing ``db_path``. Without it the
ledger is in memory only, which is what the unit tests use. Accounts and
entries created through the API are scoped to the API key that created
them, so one sandbox visitor cannot see or touch another visitor's books.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path


class AccountType(str, Enum):
    ASSET = "asset"
    LIABILITY = "liability"
    EQUITY = "equity"
    REVENUE = "revenue"
    EXPENSE = "expense"


# Accounts that grow with a debit. The rest grow with a credit.
DEBIT_NORMAL = {AccountType.ASSET, AccountType.EXPENSE}

# API key scopes. "read" covers the GET routes, "write" covers creating
# accounts, posting entries, and reversing them. Write implies read, so a
# key granted only "write" is stored with both scopes.
READ_SCOPE = "read"
WRITE_SCOPE = "write"
ALL_SCOPES = (READ_SCOPE, WRITE_SCOPE)
FULL_ACCESS_SCOPES = ALL_SCOPES


def normalize_scopes(scopes) -> tuple[str, ...]:
    """Validate requested scopes and return them in canonical order.

    None means full access, which is the default for new sandbox keys and
    for keys created before scopes existed. An empty list is rejected so a
    key is never issued with no access by accident.
    """
    if scopes is None:
        return FULL_ACCESS_SCOPES
    requested = list(scopes)
    if not requested:
        raise LedgerError("scopes must not be empty")
    unknown = [s for s in requested if s not in ALL_SCOPES]
    if unknown:
        raise LedgerError(f"unknown scope: {unknown[0]}")
    granted = set(requested)
    if WRITE_SCOPE in granted:
        granted.add(READ_SCOPE)
    return tuple(s for s in ALL_SCOPES if s in granted)


def _parse_stored_scopes(value: str | None) -> tuple[str, ...]:
    # Rows written before scopes existed have NULL here and keep the full
    # access they were issued with, so no existing key breaks.
    if value is None or not value.strip():
        return FULL_ACCESS_SCOPES
    stored = set(value.split())
    return tuple(s for s in ALL_SCOPES if s in stored)


class LedgerError(ValueError):
    pass


class NotFoundError(LedgerError):
    pass


class ConflictError(LedgerError):
    pass


@dataclass
class Account:
    id: str
    name: str
    type: AccountType
    currency: str
    created_at: datetime
    owner_key_id: str | None = None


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
    owner_key_id: str | None = None


@dataclass
class StatementLine:
    entry_id: str
    description: str
    debit_minor: int
    credit_minor: int
    running_balance_minor: int
    created_at: datetime
    reverses_entry_id: str | None = None
    reversed_by_entry_id: str | None = None


@dataclass
class Statement:
    account: Account
    lines: list[StatementLine]
    total: int
    limit: int
    offset: int
    opening_balance_minor: int
    closing_balance_minor: int

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.lines) < self.total


@dataclass
class Page:
    """One page of a list, with the total across all pages."""

    items: list
    total: int
    limit: int
    offset: int

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.items) < self.total


@dataclass
class TrialBalanceTotals:
    """Debit and credit balance totals for one currency."""

    currency: str
    total_debit_minor: int
    total_credit_minor: int

    @property
    def balanced(self) -> bool:
        return self.total_debit_minor == self.total_credit_minor


@dataclass
class ApiKey:
    id: str
    name: str
    key_hash: str
    created_at: datetime
    revoked: bool = False
    scopes: tuple[str, ...] = FULL_ACCESS_SCOPES

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


def hash_api_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def normalize_currency(currency: str) -> str:
    """Return the stored form of a currency code, or raise.

    The one rule for currency codes everywhere: three letters, stored
    uppercase. Account creation and list filtering share it, so a code
    that cannot be created cannot be filtered by either.
    """
    normalized = currency.strip().upper()
    if len(normalized) != 3 or not normalized.isalpha():
        raise LedgerError("currency must be a 3 letter code")
    return normalized


def _as_utc(value: datetime) -> datetime:
    # Entry timestamps are stored timezone aware in UTC. A bound with
    # no offset is read as UTC, the same clock created_at is reported
    # in, and an aware bound is converted so offsets compare correctly.
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def normalize_created_bound(
    value: datetime | str | None, name: str
) -> datetime | None:
    """Return a created_at filter bound in UTC, or raise.

    Bounds are ISO 8601 datetimes, so a time part is required and a
    bare date or epoch number is rejected. A bound with no offset is
    treated as UTC. Fractions finer than a microsecond are rounded
    up, which keeps comparisons exact against entry timestamps,
    themselves microsecond precision.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str):
        raise LedgerError(f"{name} must be an ISO 8601 datetime")
    text = value.strip()
    if not any(sep in text for sep in ("T", "t", " ")):
        raise LedgerError(f"{name} must be an ISO 8601 datetime")
    if text.endswith("z"):
        text = text[:-1] + "Z"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise LedgerError(f"{name} must be an ISO 8601 datetime") from None
    fraction = re.search(r"\.(\d+)", text)
    if fraction and len(fraction.group(1)) > 6 and any(
        digit != "0" for digit in fraction.group(1)[6:]
    ):
        parsed += timedelta(microseconds=1)
    return _as_utc(parsed)


def _validate_created_range(
    created_after: datetime | str | None,
    created_before: datetime | str | None,
) -> tuple[datetime | None, datetime | None]:
    after = normalize_created_bound(created_after, "created_after")
    before = normalize_created_bound(created_before, "created_before")
    # created_after is inclusive and created_before is exclusive, so
    # equal bounds describe an empty range, not a single instant.
    if after is not None and before is not None and after >= before:
        raise LedgerError("created_after must be before created_before")
    return after, before


_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    scopes TEXT
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    owner_key_id TEXT,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    currency TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY,
    owner_key_id TEXT,
    description TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    reverses_entry_id TEXT,
    reversed_by_entry_id TEXT,
    UNIQUE (owner_key_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS entry_lines (
    entry_id TEXT NOT NULL REFERENCES entries (id),
    position INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    debit_minor INTEGER NOT NULL,
    credit_minor INTEGER NOT NULL,
    PRIMARY KEY (entry_id, position)
);
CREATE INDEX IF NOT EXISTS idx_accounts_owner ON accounts (owner_key_id);
CREATE INDEX IF NOT EXISTS idx_entries_owner ON entries (owner_key_id);
"""


class Ledger:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.accounts: dict[str, Account] = {}
        self.entries: dict[str, JournalEntry] = {}
        self._by_idempotency: dict[tuple[str | None, str], str] = {}
        self.api_keys: dict[str, ApiKey] = {}
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        if db_path is not None:
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 5000")
            if str(db_path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()
            self._load()

    def _migrate(self) -> None:
        assert self._conn is not None
        columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(api_keys)")
        }
        if "scopes" not in columns:
            # Databases created before scopes: add the column and leave
            # existing rows NULL, which reads back as full access.
            self._conn.execute("ALTER TABLE api_keys ADD COLUMN scopes TEXT")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # Persistence ---------------------------------------------------------
    def _load(self) -> None:
        assert self._conn is not None
        for row in self._conn.execute("SELECT * FROM api_keys ORDER BY rowid"):
            key = ApiKey(
                id=row["id"],
                name=row["name"],
                key_hash=row["key_hash"],
                created_at=datetime.fromisoformat(row["created_at"]),
                revoked=bool(row["revoked"]),
                scopes=_parse_stored_scopes(row["scopes"]),
            )
            self.api_keys[key.key_hash] = key
        for row in self._conn.execute("SELECT * FROM accounts ORDER BY rowid"):
            account = Account(
                id=row["id"],
                name=row["name"],
                type=AccountType(row["type"]),
                currency=row["currency"],
                created_at=datetime.fromisoformat(row["created_at"]),
                owner_key_id=row["owner_key_id"],
            )
            self.accounts[account.id] = account
        lines: dict[str, list[Line]] = {}
        for row in self._conn.execute(
            "SELECT * FROM entry_lines ORDER BY entry_id, position"
        ):
            lines.setdefault(row["entry_id"], []).append(
                Line(row["account_id"], row["debit_minor"], row["credit_minor"])
            )
        for row in self._conn.execute("SELECT * FROM entries ORDER BY rowid"):
            entry = JournalEntry(
                id=row["id"],
                description=row["description"],
                lines=lines.get(row["id"], []),
                idempotency_key=row["idempotency_key"],
                created_at=datetime.fromisoformat(row["created_at"]),
                reverses_entry_id=row["reverses_entry_id"],
                reversed_by_entry_id=row["reversed_by_entry_id"],
                owner_key_id=row["owner_key_id"],
            )
            self.entries[entry.id] = entry
            self._by_idempotency[(entry.owner_key_id, entry.idempotency_key)] = entry.id

    def _persist_api_key(self, key: ApiKey) -> None:
        if self._conn is None:
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO api_keys"
                " (id, name, key_hash, created_at, revoked, scopes)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    key.id,
                    key.name,
                    key.key_hash,
                    key.created_at.isoformat(),
                    int(key.revoked),
                    " ".join(key.scopes),
                ),
            )

    def _persist_account(self, account: Account) -> None:
        if self._conn is None:
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO accounts (id, owner_key_id, name, type, currency, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    account.id,
                    account.owner_key_id,
                    account.name,
                    account.type.value,
                    account.currency,
                    account.created_at.isoformat(),
                ),
            )

    def _persist_entry(self, entry: JournalEntry) -> None:
        if self._conn is None:
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO entries (id, owner_key_id, description, idempotency_key,"
                " created_at, reverses_entry_id, reversed_by_entry_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.id,
                    entry.owner_key_id,
                    entry.description,
                    entry.idempotency_key,
                    entry.created_at.isoformat(),
                    entry.reverses_entry_id,
                    entry.reversed_by_entry_id,
                ),
            )
            self._conn.executemany(
                "INSERT INTO entry_lines"
                " (entry_id, position, account_id, debit_minor, credit_minor)"
                " VALUES (?, ?, ?, ?, ?)",
                [
                    (entry.id, i, line.account_id, line.debit_minor, line.credit_minor)
                    for i, line in enumerate(entry.lines)
                ],
            )
            if entry.reverses_entry_id:
                # Mark the original reversed in the same transaction, so a
                # crash cannot leave a reversal that looks unapplied.
                self._conn.execute(
                    "UPDATE entries SET reversed_by_entry_id = ? WHERE id = ?",
                    (entry.id, entry.reverses_entry_id),
                )

    # API keys -----------------------------------------------------------
    def create_api_key(self, name: str, scopes=None) -> tuple[ApiKey, str]:
        granted = normalize_scopes(scopes)
        with self._lock:
            raw = "lk_" + secrets.token_urlsafe(32)
            key = ApiKey(
                id=str(uuid.uuid4()),
                name=name,
                key_hash=hash_api_key(raw),
                created_at=_now(),
                scopes=granted,
            )
            self._persist_api_key(key)
            self.api_keys[key.key_hash] = key
            return key, raw

    def authenticate(self, raw: str) -> ApiKey | None:
        key = self.api_keys.get(hash_api_key(raw))
        if key is None or key.revoked:
            return None
        return key

    def verify_api_key(self, raw: str) -> bool:
        return self.authenticate(raw) is not None

    # Accounts -----------------------------------------------------------
    def create_account(
        self,
        name: str,
        type: AccountType,
        currency: str,
        owner_key_id: str | None = None,
    ) -> Account:
        with self._lock:
            if not name.strip():
                raise LedgerError("account name must not be empty")
            currency = normalize_currency(currency)
            account = Account(
                id=str(uuid.uuid4()),
                name=name.strip(),
                type=type,
                currency=currency,
                created_at=_now(),
                owner_key_id=owner_key_id,
            )
            self._persist_account(account)
            self.accounts[account.id] = account
            return account

    def get_account(
        self, account_id: str, owner_key_id: str | None = None
    ) -> Account:
        account = self.accounts.get(account_id)
        # Another owner's account reads as not found, so ids do not leak.
        if account is None or (
            owner_key_id is not None and account.owner_key_id != owner_key_id
        ):
            raise NotFoundError("account not found")
        return account

    def list_accounts(
        self,
        owner_key_id: str | None = None,
        account_type: AccountType | None = None,
        currency: str | None = None,
    ) -> list[Account]:
        # Insertion order is creation order (loaded by rowid after a
        # restart), so list ordering is stable oldest first even when
        # created_at timestamps tie. Filters are exact matches and run
        # before pagination, so a page total counts the filtered set.
        wanted_currency = (
            normalize_currency(currency) if currency is not None else None
        )
        return [
            a
            for a in self.accounts.values()
            if (owner_key_id is None or a.owner_key_id == owner_key_id)
            and (account_type is None or a.type == account_type)
            and (wanted_currency is None or a.currency == wanted_currency)
        ]

    @staticmethod
    def _page(items: list, limit: int, offset: int) -> Page:
        if limit < 1:
            raise LedgerError("limit must be at least 1")
        if offset < 0:
            raise LedgerError("offset must not be negative")
        return Page(
            items=items[offset : offset + limit],
            total=len(items),
            limit=limit,
            offset=offset,
        )

    def list_accounts_page(
        self,
        owner_key_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        account_type: AccountType | None = None,
        currency: str | None = None,
    ) -> Page:
        """One page of accounts, oldest first, scoped to the owner.

        Optional exact type and currency filters narrow the set before
        paging, so total and has_more describe the filtered accounts.
        """
        accounts = self.list_accounts(
            owner_key_id, account_type=account_type, currency=currency
        )
        return self._page(accounts, limit, offset)

    # Entries ------------------------------------------------------------
    def post_entry(
        self,
        description: str,
        lines: list[Line],
        idempotency_key: str,
        reverses_entry_id: str | None = None,
        owner_key_id: str | None = None,
    ) -> JournalEntry:
        with self._lock:
            if not idempotency_key.strip():
                raise LedgerError("idempotency key is required")
            if not description.strip():
                raise LedgerError("description must not be empty")
            existing_id = self._by_idempotency.get((owner_key_id, idempotency_key))
            if existing_id:
                existing = self.entries[existing_id]
                same_lines = sorted(
                    (l.account_id, l.debit_minor, l.credit_minor) for l in lines
                ) == sorted(
                    (l.account_id, l.debit_minor, l.credit_minor)
                    for l in existing.lines
                )
                if (
                    existing.description != description.strip()
                    or not same_lines
                    or existing.reverses_entry_id != reverses_entry_id
                ):
                    raise ConflictError(
                        "idempotency key already used with a different entry"
                    )
                return existing
            if len(lines) < 2:
                raise LedgerError("an entry needs at least two lines")
            currencies = set()
            total_debit = 0
            total_credit = 0
            for line in lines:
                account = self.get_account(line.account_id, owner_key_id)
                currencies.add(account.currency)
                if type(line.debit_minor) is not int or type(line.credit_minor) is not int:
                    raise LedgerError("amounts must be integer minor units")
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
                lines=list(lines),
                idempotency_key=idempotency_key,
                created_at=_now(),
                reverses_entry_id=reverses_entry_id,
                owner_key_id=owner_key_id,
            )
            self._persist_entry(entry)
            self.entries[entry.id] = entry
            self._by_idempotency[(owner_key_id, idempotency_key)] = entry.id
            if reverses_entry_id and reverses_entry_id in self.entries:
                self.entries[reverses_entry_id].reversed_by_entry_id = entry.id
            return entry

    def get_entry(
        self, entry_id: str, owner_key_id: str | None = None
    ) -> JournalEntry:
        entry = self.entries.get(entry_id)
        if entry is None or (
            owner_key_id is not None and entry.owner_key_id != owner_key_id
        ):
            raise NotFoundError("entry not found")
        return entry

    def list_entries(
        self,
        owner_key_id: str | None = None,
        account_id: str | None = None,
        currency: str | None = None,
        created_after: datetime | str | None = None,
        created_before: datetime | str | None = None,
    ) -> list[JournalEntry]:
        # Insertion order is posting order, like accounts above. Filters
        # intersect and run before pagination, so a page total counts
        # the filtered set. created_after is inclusive and
        # created_before is exclusive, on the entry created_at.
        wanted_currency = (
            normalize_currency(currency) if currency is not None else None
        )
        after, before = _validate_created_range(created_after, created_before)
        if account_id is not None and owner_key_id is not None:
            account = self.accounts.get(account_id)
            # Another owner's account, or an unknown one, matches
            # nothing, so the filter never leaks that the id exists.
            if account is None or account.owner_key_id != owner_key_id:
                return []
        entries = []
        for entry in self.entries.values():
            if owner_key_id is not None and entry.owner_key_id != owner_key_id:
                continue
            if account_id is not None and not any(
                line.account_id == account_id for line in entry.lines
            ):
                continue
            if wanted_currency is not None and not (
                entry.lines
                and all(
                    (account := self.accounts.get(line.account_id)) is not None
                    and account.currency == wanted_currency
                    for line in entry.lines
                )
            ):
                # All lines share one currency, checked at posting, so
                # the entry is in that currency or it is not.
                continue
            if after is not None or before is not None:
                created_at = _as_utc(entry.created_at)
                if after is not None and created_at < after:
                    continue
                if before is not None and created_at >= before:
                    continue
            entries.append(entry)
        return entries

    def list_entries_page(
        self,
        owner_key_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        account_id: str | None = None,
        currency: str | None = None,
        created_after: datetime | str | None = None,
        created_before: datetime | str | None = None,
    ) -> Page:
        """One page of entries, oldest first, scoped to the owner.

        Optional account, currency, and created_at range filters
        narrow the set before paging, so total and has_more describe
        the filtered entries. created_after is inclusive and
        created_before is exclusive.
        """
        entries = self.list_entries(
            owner_key_id,
            account_id=account_id,
            currency=currency,
            created_after=created_after,
            created_before=created_before,
        )
        return self._page(entries, limit, offset)

    def reverse_entry(
        self,
        entry_id: str,
        idempotency_key: str,
        owner_key_id: str | None = None,
    ) -> JournalEntry:
        with self._lock:
            original = self.get_entry(entry_id, owner_key_id)
            # A retry of the same reversal returns the reversal, so a
            # network failure after posting is safe to retry.
            existing_id = self._by_idempotency.get((owner_key_id, idempotency_key))
            if existing_id:
                existing = self.entries[existing_id]
                if existing.reverses_entry_id == original.id:
                    return existing
                raise ConflictError(
                    "idempotency key already used with a different entry"
                )
            if original.reverses_entry_id:
                raise ConflictError(
                    "a reversal entry cannot be reversed, post a new entry instead"
                )
            if original.reversed_by_entry_id:
                raise ConflictError("entry has already been reversed")
            flipped = [
                Line(
                    account_id=line.account_id,
                    debit_minor=line.credit_minor,
                    credit_minor=line.debit_minor,
                )
                for line in original.lines
            ]
            return self.post_entry(
                description=f"Reversal of: {original.description}",
                lines=flipped,
                idempotency_key=idempotency_key,
                reverses_entry_id=original.id,
                owner_key_id=owner_key_id,
            )

    # Balances -----------------------------------------------------------
    @staticmethod
    def _signed_minor(account: Account, line: Line) -> int:
        # Signed the way the account grows: debit normal accounts grow
        # with debits, the rest grow with credits.
        if account.type in DEBIT_NORMAL:
            return line.debit_minor - line.credit_minor
        return line.credit_minor - line.debit_minor

    def balance_minor(
        self, account_id: str, owner_key_id: str | None = None
    ) -> int:
        account = self.get_account(account_id, owner_key_id)
        total = 0
        for entry in self.entries.values():
            if owner_key_id is not None and entry.owner_key_id != owner_key_id:
                continue
            for line in entry.lines:
                if line.account_id != account_id:
                    continue
                total += self._signed_minor(account, line)
        return total

    def statement(
        self,
        account_id: str,
        owner_key_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Statement:
        """One page of an account statement, oldest line first.

        Running balances cover the whole history, not just the page, so
        page two opens where page one closed. ``opening_balance_minor``
        is the balance before the first line on the page and
        ``closing_balance_minor`` is the balance after the last one.
        Another owner's account reads as not found, like everywhere else.
        """
        if limit < 1:
            raise LedgerError("limit must be at least 1")
        if offset < 0:
            raise LedgerError("offset must not be negative")
        account = self.get_account(account_id, owner_key_id)
        lines: list[StatementLine] = []
        running = 0
        opening = 0
        seen = 0
        # Insertion order is posting order, so tied timestamps still
        # read in the order the entries actually landed.
        for entry in self.entries.values():
            if owner_key_id is not None and entry.owner_key_id != owner_key_id:
                continue
            for line in entry.lines:
                if line.account_id != account_id:
                    continue
                if seen == offset:
                    opening = running
                running += self._signed_minor(account, line)
                if offset <= seen < offset + limit:
                    lines.append(
                        StatementLine(
                            entry_id=entry.id,
                            description=entry.description,
                            debit_minor=line.debit_minor,
                            credit_minor=line.credit_minor,
                            running_balance_minor=running,
                            created_at=entry.created_at,
                            reverses_entry_id=entry.reverses_entry_id,
                            reversed_by_entry_id=entry.reversed_by_entry_id,
                        )
                    )
                seen += 1
        if offset >= seen:
            # A page past the end opens and closes at the full balance.
            opening = running
        closing = lines[-1].running_balance_minor if lines else opening
        return Statement(
            account=account,
            lines=lines,
            total=seen,
            limit=limit,
            offset=offset,
            opening_balance_minor=opening,
            closing_balance_minor=closing,
        )

    def trial_balance(
        self, owner_key_id: str | None = None
    ) -> dict[str, int]:
        return {
            a.id: self.balance_minor(a.id, owner_key_id)
            for a in self.list_accounts(owner_key_id)
        }

    def trial_balance_totals(
        self, owner_key_id: str | None = None
    ) -> list[TrialBalanceTotals]:
        """Per currency debit and credit totals, sorted by currency.

        A positive balance counts on the side the account type grows
        with. A negative, abnormal balance counts its absolute value
        on the opposite side, the way a trial balance is drawn up.
        Currencies are never mixed. A currency with accounts but no
        entries still appears, with zero totals.
        """
        totals: dict[str, list[int]] = {}
        for account in self.list_accounts(owner_key_id):
            sides = totals.setdefault(account.currency, [0, 0])
            balance = self.balance_minor(account.id, owner_key_id)
            debit_normal = account.type in DEBIT_NORMAL
            if balance >= 0:
                sides[0 if debit_normal else 1] += balance
            else:
                sides[1 if debit_normal else 0] += -balance
        return [
            TrialBalanceTotals(
                currency=currency,
                total_debit_minor=sides[0],
                total_credit_minor=sides[1],
            )
            for currency, sides in sorted(totals.items())
        ]
