# StartWithA
# Copyright (C) 2024-2026 Kiran Mathews
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""What the buy and sell sides of trade intents share.

A trade intent is a decision to trade a company that is not carried out yet, or not in full: a
decision to sell (sell.py) or a plan to build a position in tranches (buy.py). Each side is an
IntentSide registered here, so resolve() brings both up to date in one call. Progress always
comes from the transactions dated on or after the decision.

Nothing here commits; the route or the Celery task does. exit_watch imports intents, never the
reverse. Datetimes are stored naive UTC.
"""

from abc import ABC, abstractmethod
from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy.exc import IntegrityError

from app import db
from app.models import JournalEntry, TradeIntent, Transaction
from app.models.trade_intent import LIVE_STATUSES, SUPERSEDED
from app.services.currency_service import CurrencyService
from app.services.findings import project_id_for
from app.utils.time_utils import add_days, date, datetime, naive_utc, parse_date_to_date_object

# A filled intent can re-open (its filling trade was deleted) for this many days after it closed.
REOPEN_DAYS = 30
MAX_PRICE = Decimal('10000000000')  # fits Numeric(14, 4)
# Buy plan limits are stored in full units (a market cap of 50 billion is 50000000000) in Numeric(24, 4);
# this leaves room for the split factor a price limit is stored with.
MAX_LIMIT = Decimal('1000000000000000000')

ALREADY_PENDING_MESSAGE = 'A sell decision is already pending. Change it instead.'


class IntentError(ValueError):
    """An intent action that cannot be done; the message is shown to the user."""


class IntentSide(ABC):
    """One side of trade intents. The core calls these; each side keeps its own rules."""
    side: str
    review_days: int

    @abstractmethod
    def resolve(self, user_id: int, now: datetime) -> bool:
        """Bring the side's intents up to date from the transactions; True when any changed."""

    @abstractmethod
    def company_summary(self, user_id: int, company_id: int) -> Optional[str]:
        """One line for the company page, or None with no live intent of this side."""

    def replaced(self, intent: TradeIntent, now: datetime, note: str) -> None:
        """A decision on the other side replaces this live intent."""
        close(intent, SUPERSEDED, now, note)


_SIDES: dict = {}


def register(side: IntentSide) -> IntentSide:
    _SIDES[side.side] = side
    return side


def side_for(name: str) -> IntentSide:
    return _SIDES[name]


def resolve(user_id: int, now: datetime) -> bool:
    """Both sides, sell first (a sell decision can close a buy plan). Does not commit."""
    changed = False
    for name in ('sell', 'buy'):
        if name in _SIDES:
            changed = _SIDES[name].resolve(user_id, now) or changed
    return changed


def live_any(user_id: int, company_ids=None) -> dict:
    """Live intents of either side by company id (at most one per company)."""
    query = TradeIntent.query.filter(TradeIntent.user_id == user_id, TradeIntent.status.in_(LIVE_STATUSES))
    if company_ids is not None:
        company_ids = list(company_ids)
        if not company_ids:
            return {}
        query = query.filter(TradeIntent.company_id.in_(company_ids))
    return {intent.company_id: intent for intent in query.all()}


# Formatting

def format_day(value: date) -> str:
    return f'{value.day} {value.strftime("%b %Y")}'


def money(amount, currency: Optional[str], places: int = 2) -> Optional[str]:
    """€42,240.00: the symbol before the amount, as on the rest of the Checkpoints page."""
    if amount is None:
        return None
    currency = (currency or '').upper()
    symbol = CurrencyService.get_currency_symbol(currency) if currency else ''
    sign = '-' if Decimal(str(amount)) < 0 else ''
    return f'{sign}{symbol}{abs(float(amount)):,.{places}f}'


def pct_label(value) -> str:
    number = float(value)
    return f'{number:.0f}%' if abs(number - round(number)) < 0.05 else f'{number:.1f}%'


def ago(days: int) -> str:
    if days <= 0:
        return 'today'
    return '1 day ago' if days == 1 else f'{days} days ago'


def review_label(review_on: date, today: date) -> str:
    if review_on == today:
        return 'Review due today'
    if review_on < today:
        return f'Review overdue since {format_day(review_on)}'
    return f'Review {format_day(review_on)}'


# Transactions and splits

def transactions_for(user_id: int, company_ids, types=('SELL', 'SPLIT')) -> dict:
    """The given transaction types of the given companies, {company_id: [oldest first]}."""
    out = {}
    company_ids = list(company_ids or [])
    if not company_ids:
        return out
    rows = (Transaction.query
            .filter(Transaction.user_id == user_id, Transaction.company_id.in_(company_ids),
                    Transaction.type.in_(types))
            .order_by(Transaction.date, Transaction.id).all())
    for row in rows:
        out.setdefault(row.company_id, []).append(row)
    return out


def _split_ratio(txn: Transaction) -> Decimal:
    """A SPLIT's ratio, read as _walk_fifo reads it."""
    action = txn.corporate_action if txn.corporate_action_id else None
    if action is not None and action.ratio is not None:
        return Decimal(str(action.ratio))
    return Decimal(str(txn.price_per_share or 1))


def split_factor_between(transactions: list, after: date, until: Optional[date] = None) -> Decimal:
    """Product of the ratios of the SPLITs dated after `after` and on or before `until` (1 when none)."""
    factor = Decimal(1)
    for txn in transactions:
        if txn.type == 'SPLIT' and txn.date > after and (until is None or txn.date <= until):
            ratio = _split_ratio(txn)
            if ratio > 0:
                factor *= ratio
    return factor


def split_factor_since(user_id: int, company_id: int, since: date, transactions: Optional[list] = None) -> Decimal:
    """Product of the split ratios of SPLITs dated after `since` (1 when none)."""
    if transactions is None:
        transactions = transactions_for(user_id, [company_id], ('SPLIT',)).get(company_id, [])
    return split_factor_between(transactions, since)


def last_split_after(transactions: list, since: date) -> Optional[date]:
    days = [t.date for t in transactions if t.type == 'SPLIT' and t.date > since]
    return days[-1] if days else None


# Input

def parse_decimal(value, label: str, required: bool = False) -> Optional[Decimal]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise IntentError(f'Enter the {label}.')
        return None
    if isinstance(value, bool):
        raise IntentError(f'The {label} must be a number.')
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise IntentError(f'The {label} must be a number.')
    if not number.is_finite():
        raise IntentError(f'The {label} must be a number.')
    return number


def parse_money(value, label: str, places: int = 4, required: bool = False,
                maximum: Decimal = MAX_PRICE) -> Optional[Decimal]:
    number = parse_decimal(value, label, required=required)
    if number is None:
        return None
    if number <= 0:
        raise IntentError(f'The {label} must be above 0.')
    if number >= maximum:
        raise IntentError(f'The {label} is too large.')
    if number.as_tuple().exponent < -places:
        raise IntentError(f'The {label} can have at most {places} decimal places.')
    return number


def parse_date(value, label: str) -> Optional[date]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise IntentError(f'The {label} must be a date (YYYY-MM-DD).')
    parsed = parse_date_to_date_object(value.strip())
    if parsed is None:
        raise IntentError(f'The {label} must be a date (YYYY-MM-DD).')
    return parsed


def parse_int(value, label: str) -> Optional[int]:
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise IntentError(f'Invalid {label}.')
    try:
        return int(value)
    except (TypeError, ValueError):
        raise IntentError(f'Invalid {label}.')


def parse_text(value) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise IntentError('Notes must be text.')
    return value.strip() or None


def review_on_from(data: dict, today: date, days: int) -> date:
    """The review date the user gave, else `days` from today; never in the past."""
    review_on = parse_date(data.get('review_on'), 'review date') or add_days(today, days)
    if review_on < today:
        raise IntentError('The review date cannot be in the past.')
    return review_on


# Saving

def save(intent: TradeIntent, message: str = ALREADY_PENDING_MESSAGE) -> TradeIntent:
    """Add and flush; the partial unique index refuses a second live intent (race, double submit)."""
    try:
        with db.session.begin_nested():
            db.session.add(intent)
            db.session.flush()
    except IntegrityError:
        raise IntentError(message)
    return intent


def journal(user_id: int, company_id: int, title: str, reason: str, source: str) -> JournalEntry:
    entry = JournalEntry(
        user_id=user_id, company_id=company_id, project_id=project_id_for(user_id, company_id),
        entry_type='observation', title=title[:200], content=reason, source=source,
    )
    db.session.add(entry)
    db.session.flush()
    return entry


def close(intent: TradeIntent, status: str, now: datetime, note: Optional[str] = None) -> None:
    intent.status = status
    intent.closed_at = naive_utc(now)
    if note is not None:
        intent.close_note = note
