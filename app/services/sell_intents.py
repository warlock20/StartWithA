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

"""Sell intents: the user decided to sell a position but has not sold it yet.

The decision is recorded first (Decide to sell); the sale is recorded later as an ordinary SELL
transaction, in one go or in several. Progress comes from the SELL transactions dated on or after the decision, so
imports, edits and deletes of sales are picked up by the next resolve() with no extra code.

Nothing here commits; the route commits. exit_watch.episodes imports this module, never the
reverse. Datetimes are stored naive UTC.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy.exc import IntegrityError

from app import db
from app.models import (Company, CorporateAction, DestinationCheckpoint, ExitRuleTrigger, JournalEntry,
                        PortfolioPosition, SellIntent, Transaction, User)
from app.models.portfolio import fifo_state_before, shares_held_on
from app.models.sell_intent import (BLOCKER_LABELS, CANCELLED, FILLED, LIVE_STATUSES, OPEN, PARTIAL, REASON_KINDS,
                                    REASON_LABELS, REVIEW_DAYS, SUPERSEDED, VOID)
from app.services.currency_service import CurrencyService
from app.services.findings import MUST_EXIT, project_id_for
from app.utils.financial_utils import get_historical_price
from app.utils.time_utils import add_days, date, datetime, naive_utc, parse_date_to_date_object, timedelta

# A filled intent can re-open (its filling SELL was deleted) or ask about an over-target trim
# for this many days after it closed.
REOPEN_DAYS = 30
MAX_PRICE = Decimal('10000000000')  # fits Numeric(14, 4)

ALREADY_PENDING_MESSAGE = 'A sell decision is already pending. Change it instead.'
NOT_FOUND_MESSAGE = 'This sell decision is not pending any more.'
NO_SHARES_MESSAGE = 'You held no shares on that date.'
TAKEN_OVER_NOTE = 'Taken over for cash'


class SellIntentError(ValueError):
    """A sell-intent action that cannot be done; the message is shown to the user."""


@dataclass
class SellPending:
    """What the Checkpoints page shows for a sell decision (built by pending_view)."""
    intent_id: int
    status: str
    full_exit: bool
    target_pct: Optional[float]
    target_label: str  # "Full exit" or "Trim 30%"
    since_label: str  # "decided 3 Dec 2026 · 14 days ago"
    decided_on: date
    sold_pct: float
    sold_label: str  # "40% sold"
    pending_value: Optional[str]  # "€17,280.00", reporting currency
    pending_value_base: Optional[Decimal]
    base_currency: str
    decided_price: Optional[str]  # split-adjusted, trading currency
    split_note: Optional[str]  # "€12.40 before the split on 10 Dec"
    current_price: Optional[str]
    current_price_label: str  # "Now" or "Last traded price"
    change_pct: Optional[float]
    limit_price: Optional[str]
    currency: str
    reason_kind: str
    reason_label: str
    reason_note: Optional[str]
    blocker_label: Optional[str]  # only on decisions made when the form asked what stopped the sale
    blocker_note: Optional[str]
    review_on: date
    review_label: str  # "Review due today", "Review overdue since 1 Dec 2026", "Review 17 Dec 2026"
    review_due: bool
    over_target: bool
    # Raw values for the Change form
    limit_price_raw: Optional[str]
    rule_id: Optional[int]
    checkpoint_id: Optional[int]


# Formatting

def format_day(value: date) -> str:
    return f'{value.day} {value.strftime("%b %Y")}'


def money(amount, currency: Optional[str]) -> Optional[str]:
    """€42,240.00: the symbol before the amount, as on the rest of the Checkpoints page."""
    if amount is None:
        return None
    currency = (currency or '').upper()
    symbol = CurrencyService.get_currency_symbol(currency) if currency else ''
    sign = '-' if Decimal(str(amount)) < 0 else ''
    return f'{sign}{symbol}{abs(float(amount)):,.2f}'


def _pct_label(value) -> str:
    number = float(value)
    return f'{number:.0f}%' if abs(number - round(number)) < 0.05 else f'{number:.1f}%'


def target_label(intent: SellIntent) -> str:
    return 'Full exit' if intent.full_exit else f'Trim {_pct_label(intent.target_pct)}'


def _ago(days: int) -> str:
    if days <= 0:
        return 'today'
    return '1 day ago' if days == 1 else f'{days} days ago'


# Queries

def live_for(user_id: int, company_ids=None) -> dict:
    """Live intents (open, partial) by company id, in one query."""
    query = SellIntent.query.filter(SellIntent.user_id == user_id, SellIntent.status.in_(LIVE_STATUSES))
    if company_ids is not None:
        company_ids = list(company_ids)
        if not company_ids:
            return {}
        query = query.filter(SellIntent.company_id.in_(company_ids))
    return {intent.company_id: intent for intent in query.all()}


def over_target_for(user_id: int, company_ids, today: date) -> dict:
    """Trims filled beyond their target, still to be answered ("Make it a full exit?"), by company id.

    Only recent ones (closed under REOPEN_DAYS ago), on a held position with no live intent. "Keep it
    a trim" answers by setting last_reviewed_at after closed_at.
    """
    company_ids = list(company_ids or [])
    if not company_ids:
        return {}
    cutoff = datetime(today.year, today.month, today.day) - timedelta(days=REOPEN_DAYS)
    rows = (SellIntent.query
            .filter(SellIntent.user_id == user_id, SellIntent.company_id.in_(company_ids),
                    SellIntent.status == FILLED, SellIntent.full_exit.is_(False),
                    SellIntent.closed_at >= cutoff)
            .order_by(SellIntent.closed_at.desc(), SellIntent.id.desc()).all())
    live = live_for(user_id, company_ids)
    out = {}
    for intent in rows:
        if intent.company_id in out or intent.company_id in live:
            continue
        if intent.last_reviewed_at is not None and intent.last_reviewed_at >= intent.closed_at:
            continue
        if is_over_target(intent):
            out[intent.company_id] = intent
    return out


def is_over_target(intent: SellIntent) -> bool:
    return (not intent.full_exit and intent.target_pct is not None
            and round(intent.sold_pct or 0, 2) > float(intent.target_pct))


def _transactions_for(user_id: int, company_ids, types=('SELL', 'SPLIT')) -> dict:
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


# Progress

def fraction_sold(sells: list) -> float:
    """Share of the holding before the first sale that the sales sold, 0 to 1, correct across splits.

    Each sale is taken as a fraction of what was held just before it (fifo_state_before), so a
    split between two sales cancels out: r = Π(1 − qᵢ / hᵢ), sold = 1 − r.
    """
    remaining = 1.0
    for sale in sells:
        before = fifo_state_before(sale).total_shares
        if before <= 0:
            continue
        remaining *= max(0.0, 1.0 - min(1.0, (sale.quantity or 0) / before))
    return 1.0 - remaining


def counted_sells(intent: SellIntent, sells: list, until: Optional[date] = None) -> list:
    """The SELLs that count for an intent: dated on or after decided_on (and before `until` if given)."""
    return [s for s in sells if s.type == 'SELL' and s.date >= intent.decided_on
            and (until is None or s.date < until)]


def _split_ratio(txn: Transaction) -> Decimal:
    """A SPLIT's ratio, read as _walk_fifo reads it."""
    action = txn.corporate_action if txn.corporate_action_id else None
    if action is not None and action.ratio is not None:
        return Decimal(str(action.ratio))
    return Decimal(str(txn.price_per_share or 1))


def split_factor_since(user_id: int, company_id: int, since: date, transactions: Optional[list] = None) -> Decimal:
    """Product of the split ratios of SPLITs dated after `since` (1 when none)."""
    if transactions is None:
        transactions = _transactions_for(user_id, [company_id], ('SPLIT',)).get(company_id, [])
    factor = Decimal(1)
    for txn in transactions:
        if txn.type == 'SPLIT' and txn.date > since:
            ratio = _split_ratio(txn)
            if ratio > 0:
                factor *= ratio
    return factor


def _last_split_after(transactions: list, since: date) -> Optional[date]:
    days = [t.date for t in transactions if t.type == 'SPLIT' and t.date > since]
    return days[-1] if days else None


def pending_value_base(intent: SellIntent, position: Optional[PortfolioPosition]) -> Optional[Decimal]:
    """Reporting-currency value still to sell: current_value_base × (r − t) / r.

    r is the share of the decision-day holding still held, t what the decision keeps
    (1 − target_pct / 100 for a trim, 0 for a full exit).
    """
    if position is None or not position.is_active:
        return Decimal('0.00')
    value = position.current_value_base if position.current_value_base is not None else position.current_value
    if value is None:
        return None
    if intent.full_exit:
        return Decimal(str(value)).quantize(Decimal('0.01'))
    remaining = 1 - (intent.sold_pct or 0) / 100
    keep = 1 - float(intent.target_pct) / 100
    if remaining <= 0 or remaining <= keep:
        return Decimal('0.00')
    share = Decimal(str((remaining - keep) / remaining))
    return (Decimal(str(value)) * share).quantize(Decimal('0.01'))


# Input

def _decimal(value, label: str, required: bool = False) -> Optional[Decimal]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise SellIntentError(f'Enter the {label}.')
        return None
    if isinstance(value, bool):
        raise SellIntentError(f'The {label} must be a number.')
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise SellIntentError(f'The {label} must be a number.')
    if not number.is_finite():
        raise SellIntentError(f'The {label} must be a number.')
    return number


def _money(value, label: str) -> Optional[Decimal]:
    number = _decimal(value, label)
    if number is None:
        return None
    if number <= 0 or number >= MAX_PRICE:
        raise SellIntentError(f'The {label} must be above 0.')
    if number.as_tuple().exponent < -4:
        raise SellIntentError(f'The {label} can have at most 4 decimal places.')
    return number


def _date(value, label: str) -> Optional[date]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise SellIntentError(f'The {label} must be a date (YYYY-MM-DD).')
    parsed = parse_date_to_date_object(value.strip())
    if parsed is None:
        raise SellIntentError(f'The {label} must be a date (YYYY-MM-DD).')
    return parsed


def _int(value, label: str) -> Optional[int]:
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise SellIntentError(f'Invalid {label}.')
    try:
        return int(value)
    except (TypeError, ValueError):
        raise SellIntentError(f'Invalid {label}.')


def _text(value) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SellIntentError('Notes must be text.')
    return value.strip() or None


def _bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ('true', 'false', '1', '0', 'yes', 'no'):
        return value.lower() in ('true', '1', 'yes')
    raise SellIntentError('Choose full exit or trim.')


def default_review_on(today: date) -> date:
    return add_days(today, REVIEW_DAYS)


def _review_on(data: dict, today: date) -> date:
    review_on = _date(data.get('review_on'), 'review date') or default_review_on(today)
    if review_on < today:
        raise SellIntentError('The review date cannot be in the past.')
    return review_on


def _fill(intent: SellIntent, user_id: int, company: Company, position: PortfolioPosition,
          data: dict, today: date, earliest: Optional[date] = None) -> SellIntent:
    """Validate the form fields and set them on a new intent."""
    if not isinstance(data, dict):
        raise SellIntentError('Invalid request.')
    full_exit = _bool(data.get('full_exit'), True)
    target_pct = None
    if not full_exit:
        target_pct = _decimal(data.get('target_pct'), 'percentage to sell', required=True)
        if not (0 < target_pct < 100):
            raise SellIntentError('A trim sells more than 0% and less than 100%. For 100%, choose full exit.')
        target_pct = target_pct.quantize(Decimal('0.01'))

    decided_on = _date(data.get('decided_on'), 'decision date') or today
    if decided_on > today:
        raise SellIntentError('The decision date cannot be in the future.')
    if earliest is not None and decided_on < earliest:
        raise SellIntentError(f'The new decision cannot be dated before the one it replaces ({format_day(earliest)}).')
    if position.first_purchase_date is not None and decided_on < position.first_purchase_date:
        raise SellIntentError(NO_SHARES_MESSAGE)
    shares = _shares_at_decision(user_id, company.id, decided_on)
    if shares <= 0:
        raise SellIntentError(NO_SHARES_MESSAGE)

    reason_kind = data.get('reason_kind')
    if reason_kind not in REASON_KINDS:
        raise SellIntentError('Choose why you are selling.')
    reason_note = _text(data.get('reason_note'))
    if reason_kind == 'other' and not reason_note:
        raise SellIntentError('Say why you are selling.')
    trigger_id = checkpoint_id = None
    if reason_kind == 'exit_rule':
        trigger_id = _exit_rule_trigger_id(user_id, company.id, _int(data.get('rule_id'), 'exit rule'))
    elif reason_kind == 'checkpoint':
        checkpoint_id = _checkpoint_id(user_id, company.id, _int(data.get('checkpoint_id'), 'checkpoint'))

    review_on = _review_on(data, today)

    decided_price = _money(data.get('decided_price'), 'price when decided')
    if decided_price is None:
        decided_price = _price_on(company, position, decided_on, today)
    limit_price = _money(data.get('limit_price'), 'limit price')

    intent.user_id = user_id
    intent.company_id = company.id
    intent.decided_on = decided_on
    intent.shares_at_decision = shares
    intent.full_exit = full_exit
    intent.target_pct = target_pct
    intent.reason_kind = reason_kind
    intent.exit_rule_trigger_id = trigger_id
    intent.checkpoint_id = checkpoint_id
    intent.reason_note = reason_note
    intent.decided_price = decided_price
    intent.price_currency = position.currency
    intent.limit_price = limit_price
    intent.review_on = review_on
    intent.status = OPEN
    intent.sold_pct = 0.0
    return intent


def _shares_at_decision(user_id: int, company_id: int, on: date) -> int:
    """Shares held on the decision day before that day's sales, which count for the decision."""
    sold_that_day = sum(t.quantity or 0 for t in Transaction.query.filter(
        Transaction.user_id == user_id, Transaction.company_id == company_id,
        Transaction.type == 'SELL', Transaction.date == on))
    return shares_held_on(company_id, user_id, on) + sold_that_day


def _exit_rule_trigger_id(user_id: int, company_id: int, rule_id: Optional[int]) -> Optional[int]:
    """The episode of the named must-exit rule (the open one, else the latest), or None."""
    if rule_id is None:
        return None
    rule = db.session.get(JournalEntry, rule_id)
    if rule is None or rule.user_id != user_id or rule.company_id != company_id or rule.entry_type != MUST_EXIT:
        raise SellIntentError('That exit rule is not one of yours for this company.')
    episode = (ExitRuleTrigger.query
               .filter(ExitRuleTrigger.rule_id == rule_id, ExitRuleTrigger.user_id == user_id)
               .order_by(ExitRuleTrigger.closed_at.isnot(None), ExitRuleTrigger.id.desc()).first())
    return episode.id if episode else None


def _checkpoint_id(user_id: int, company_id: int, checkpoint_id: Optional[int]) -> Optional[int]:
    if checkpoint_id is None:
        return None
    checkpoint = db.session.get(DestinationCheckpoint, checkpoint_id)
    if checkpoint is None or checkpoint.user_id != user_id or checkpoint.company_id != company_id:
        raise SellIntentError('That checkpoint is not one of yours for this company.')
    return checkpoint.id


def _price_on(company: Company, position: PortfolioPosition, on: date, today: date) -> Optional[Decimal]:
    """The decision price when the user gave none: today's price, else the close on that day."""
    if on >= today:
        return Decimal(str(position.current_price)) if position.current_price is not None else None
    try:
        price = get_historical_price(company.ticker_symbol, on)
    except Exception:
        price = None
    if price is None or price <= 0:
        return None
    return Decimal(str(price)).quantize(Decimal('0.0001'))


def _held(user_id: int, company_id: int) -> tuple:
    company = db.session.get(Company, company_id) if company_id else None
    position = PortfolioPosition.query.filter_by(user_id=user_id, company_id=company_id).first() \
        if company is not None else None
    if company is None or company.user_id != user_id or position is None:
        raise LookupError('company')
    if not position.is_active or (position.total_shares or 0) <= 0:
        raise SellIntentError('You no longer hold this position.')
    return company, position


def _live(user_id: int, intent_id: int) -> SellIntent:
    intent = db.session.get(SellIntent, intent_id) if intent_id else None
    if intent is None or intent.user_id != user_id:
        raise LookupError('sell intent')
    if intent.status not in LIVE_STATUSES:
        raise SellIntentError(NOT_FOUND_MESSAGE)
    return intent


def _save(intent: SellIntent) -> SellIntent:
    """Add and flush; the partial unique index refuses a second live intent (race, double submit)."""
    try:
        with db.session.begin_nested():
            db.session.add(intent)
            db.session.flush()
    except IntegrityError:
        raise SellIntentError(ALREADY_PENDING_MESSAGE)
    return intent


def _journal(user_id: int, company_id: int, title: str, reason: str) -> JournalEntry:
    entry = JournalEntry(
        user_id=user_id, company_id=company_id, project_id=project_id_for(user_id, company_id),
        entry_type='observation', title=title[:200], content=reason, source='sell_intent',
    )
    db.session.add(entry)
    db.session.flush()
    return entry


def _close(intent: SellIntent, status: str, now: datetime, note: Optional[str] = None) -> None:
    intent.status = status
    intent.closed_at = naive_utc(now)
    if note is not None:
        intent.close_note = note


# Actions

def create(user_id: int, company_id: int, data: dict, now: datetime) -> SellIntent:
    """Record a decision to sell. Raises LookupError for a company that is not the user's."""
    today = naive_utc(now).date()
    company, position = _held(user_id, company_id)
    if company.id in live_for(user_id, [company.id]):
        raise SellIntentError(ALREADY_PENDING_MESSAGE)
    intent = _fill(SellIntent(), user_id, company, position, data, today)
    _save(intent)
    _refresh(intent, position, _transactions_for(user_id, [company.id]).get(company.id, []), now)
    return intent


def _smaller(old: SellIntent, new: SellIntent) -> bool:
    if new.full_exit:
        return False
    return old.full_exit or Decimal(str(new.target_pct)) < Decimal(str(old.target_pct))


def supersede(user_id: int, intent_id: int, data: dict, now: datetime) -> SellIntent:
    """Change a decision: the old intent closes as superseded and keeps the sales before the new one.

    Also answers "Make it a full exit?" on a trim filled beyond its target: that trim stays filled.
    A smaller target (full exit to trim, or a lower trim) needs a reason, saved as a journal entry.
    """
    today = naive_utc(now).date()
    old = db.session.get(SellIntent, intent_id) if intent_id else None
    if old is None or old.user_id != user_id:
        raise LookupError('sell intent')
    over_target = old.status == FILLED and old.company_id in over_target_for(user_id, [old.company_id], today)
    if old.status not in LIVE_STATUSES and not over_target:
        raise SellIntentError(NOT_FOUND_MESSAGE)
    company, position = _held(user_id, old.company_id)
    data = data if isinstance(data, dict) else {}
    new = _fill(SellIntent(), user_id, company, position, data, today,
                earliest=old.decided_on if old.status in LIVE_STATUSES else None)
    new.supersedes_id = old.id
    if old.status in LIVE_STATUSES:
        reason = _text(data.get('change_reason'))
        if _smaller(old, new):
            if not reason:
                raise SellIntentError('Say why you are selling less than you decided.')
            entry = _journal(user_id, company.id, f'Reduced sell decision: {target_label(old)} to {target_label(new)}',
                             reason)
            old.close_entry_id = entry.id
        sells = _transactions_for(user_id, [company.id]).get(company.id, [])
        # The old intent keeps the sales dated before the new decision; a sale that day is the new one's.
        old.sold_pct = round(fraction_sold(counted_sells(old, sells, until=new.decided_on)) * 100, 2)
        _close(old, SUPERSEDED, now, reason)
        db.session.flush()
    _save(new)
    _refresh(new, position, _transactions_for(user_id, [company.id]).get(company.id, []), now)
    return new


def cancel(user_id: int, intent_id: int, reason, now: datetime) -> SellIntent:
    """No longer selling. The reason is required and saved as a journal entry."""
    intent = _live(user_id, intent_id)
    reason = _text(reason)
    if not reason:
        raise SellIntentError('Say why you are no longer selling.')
    position = PortfolioPosition.query.filter_by(user_id=user_id, company_id=intent.company_id).first()
    _refresh(intent, position, _transactions_for(user_id, [intent.company_id]).get(intent.company_id, []), now)
    if intent.status not in LIVE_STATUSES:
        raise SellIntentError(NOT_FOUND_MESSAGE)
    entry = _journal(user_id, intent.company_id, 'Cancelled sell decision', reason)
    intent.close_entry_id = entry.id
    _close(intent, CANCELLED, now, reason)
    return intent


def still_selling(user_id: int, intent_id: int, data: dict, now: datetime) -> SellIntent:
    """The answer to a review: a new review date (default REVIEW_DAYS from today)."""
    intent = _live(user_id, intent_id)
    today = naive_utc(now).date()
    data = data if isinstance(data, dict) else {}
    intent.review_on = _review_on(data, today)
    intent.last_reviewed_at = naive_utc(now)
    return intent


def keep_trim(user_id: int, intent_id: int, now: datetime) -> SellIntent:
    """Answer "Make it a full exit?" with no: the trim stays filled and the question goes away."""
    intent = db.session.get(SellIntent, intent_id) if intent_id else None
    if intent is None or intent.user_id != user_id:
        raise LookupError('sell intent')
    if intent.status != FILLED or intent.full_exit:
        raise SellIntentError(NOT_FOUND_MESSAGE)
    intent.last_reviewed_at = naive_utc(now)
    return intent


# Resolve

def _closing_leg(user_id: int, company_id: int) -> Optional[Transaction]:
    """The last SELL or MERGER_OUT of the company: what took the position to 0."""
    return (Transaction.query
            .filter(Transaction.user_id == user_id, Transaction.company_id == company_id,
                    Transaction.type.in_(('SELL', 'MERGER_OUT')))
            .order_by(Transaction.date.desc(), Transaction.id.desc()).first())


def _close_for_position(intent: SellIntent, now: datetime) -> None:
    """A live intent whose position closed: filled by sales or a cash takeover, void after a share merger."""
    leg = _closing_leg(intent.user_id, intent.company_id)
    if leg is not None and leg.type == 'MERGER_OUT' and leg.date >= intent.decided_on:
        action = db.session.get(CorporateAction, leg.corporate_action_id) if leg.corporate_action_id else None
        target = db.session.get(Company, action.target_company_id) if action and action.target_company_id else None
        if target is not None:
            _close(intent, VOID, now,
                   f'Merged into {target.ticker_symbol}. Decide again on the new holding.')
        else:
            _close(intent, FILLED, now, TAKEN_OVER_NOTE)
        return
    if intent.sold_pct and intent.sold_pct > 0:
        _close(intent, FILLED, now)
    else:
        _close(intent, VOID, now, 'The position was closed without a sale.')


def _refresh(intent: SellIntent, position: Optional[PortfolioPosition], transactions: list, now: datetime) -> None:
    """Recompute sold_pct and the status of a live (or recently filled) intent."""
    sold_pct = round(fraction_sold(counted_sells(intent, transactions)) * 100, 2)
    if intent.sold_pct is None or abs((intent.sold_pct or 0) - sold_pct) > 1e-9:
        intent.sold_pct = sold_pct
    active = position is not None and position.is_active and (position.total_shares or 0) > 0

    if intent.status == FILLED:
        if not active or intent.close_note == TAKEN_OVER_NOTE:
            return
        if not intent.full_exit and sold_pct >= float(intent.target_pct):
            return
        # The filling sale was deleted or edited: re-open, unless another decision is live by now.
        others = live_for(intent.user_id, [intent.company_id])
        if others and others[intent.company_id].id != intent.id:
            return
        intent.status = PARTIAL if sold_pct > 0 else OPEN
        intent.closed_at = None
        intent.close_note = None
        return

    if not active:
        _close_for_position(intent, now)
        return
    if not intent.full_exit and sold_pct >= float(intent.target_pct):
        _close(intent, FILLED, now)
        return
    status = PARTIAL if sold_pct > 0 else OPEN
    if intent.status != status:
        intent.status = status


def resolve(user_id: int, now: datetime) -> bool:
    """Bring live and recently filled intents up to date from the transactions. Does not commit.

    Returns True when any intent changed, so a GET view commits only then.
    """
    cutoff = naive_utc(now) - timedelta(days=REOPEN_DAYS)
    intents = (SellIntent.query
               .filter(SellIntent.user_id == user_id,
                       db.or_(SellIntent.status.in_(LIVE_STATUSES),
                              db.and_(SellIntent.status == FILLED, SellIntent.closed_at >= cutoff)))
               .order_by(SellIntent.id).all())
    if not intents:
        return False
    company_ids = {i.company_id for i in intents}
    positions = {p.company_id: p for p in PortfolioPosition.query.filter(
        PortfolioPosition.user_id == user_id, PortfolioPosition.company_id.in_(company_ids)).all()}
    transactions = _transactions_for(user_id, company_ids)
    changed = False
    # Live ones first, so a filled one never re-opens over a live one.
    for intent in sorted(intents, key=lambda i: (i.status == FILLED, i.id)):
        before = (intent.status, intent.sold_pct, intent.closed_at, intent.close_note)
        _refresh(intent, positions.get(intent.company_id), transactions.get(intent.company_id, []), now)
        db.session.flush()
        changed = changed or before != (intent.status, intent.sold_pct, intent.closed_at, intent.close_note)
    return changed


# View

def _review_label(review_on: date, today: date) -> str:
    if review_on == today:
        return 'Review due today'
    if review_on < today:
        return f'Review overdue since {format_day(review_on)}'
    return f'Review {format_day(review_on)}'


def pending_view(intent: SellIntent, position: Optional[PortfolioPosition], transactions: list,
                 base_currency: str, today: date) -> SellPending:
    """The Sell pending block of a position card. transactions: the company's SELL and SPLIT rows."""
    currency = intent.price_currency or (position.currency if position else '') or ''
    factor = split_factor_since(intent.user_id, intent.company_id, intent.decided_on, transactions)
    decided = Decimal(str(intent.decided_price)) / factor if intent.decided_price is not None else None
    limit = Decimal(str(intent.limit_price)) / factor if intent.limit_price is not None else None
    split_note = None
    split_day = _last_split_after(transactions, intent.decided_on)
    if decided is not None and factor != 1 and split_day is not None:
        split_note = f'{money(intent.decided_price, currency)} before the split on {split_day.day} {split_day.strftime("%b")}'
    current = Decimal(str(position.current_price)) if position and position.current_price is not None else None
    change = None
    if decided is not None and current is not None and decided > 0:
        change = round(float((current - decided) / decided * 100), 1)
    value = pending_value_base(intent, position)
    days = (today - intent.decided_on).days
    rule_id = None
    if intent.exit_rule_trigger_id:
        episode = db.session.get(ExitRuleTrigger, intent.exit_rule_trigger_id)
        rule_id = episode.rule_id if episode else None
    sold = intent.sold_pct or 0.0
    return SellPending(
        intent_id=intent.id, status=intent.status, full_exit=intent.full_exit,
        target_pct=float(intent.target_pct) if intent.target_pct is not None else None,
        target_label=target_label(intent),
        since_label=f'decided {format_day(intent.decided_on)} · {_ago(days)}',
        decided_on=intent.decided_on,
        sold_pct=sold, sold_label=f'{_pct_label(sold)} sold',
        pending_value=money(value, base_currency) if value is not None else None,
        pending_value_base=value, base_currency=base_currency,
        decided_price=money(decided, currency), split_note=split_note,
        current_price=money(current, currency),
        current_price_label='Last traded price' if intent.blocker in ('halted', 'delisted') else 'Now',
        change_pct=change, limit_price=money(limit, currency), currency=currency,
        reason_kind=intent.reason_kind, reason_label=REASON_LABELS.get(intent.reason_kind, intent.reason_kind),
        reason_note=intent.reason_note,
        blocker_label=BLOCKER_LABELS.get(intent.blocker, intent.blocker) if intent.blocker else None,
        blocker_note=intent.blocker_note,
        review_on=intent.review_on, review_label=_review_label(intent.review_on, today),
        review_due=intent.status in LIVE_STATUSES and intent.review_on <= today,
        over_target=is_over_target(intent),
        limit_price_raw=f'{limit.normalize():f}' if limit is not None else None,
        rule_id=rule_id, checkpoint_id=intent.checkpoint_id,
    )


def views_for(user_id: int, positions: dict, today: date) -> dict:
    """SellPending views by company id: live intents and unanswered over-target trims."""
    company_ids = list(positions)
    intents = dict(over_target_for(user_id, company_ids, today))
    intents.update(live_for(user_id, company_ids))
    if not intents:
        return {}
    user = db.session.get(User, user_id)
    base = (user.base_currency if user else None) or 'USD'
    transactions = _transactions_for(user_id, intents)
    return {cid: pending_view(intent, positions.get(cid), transactions.get(cid, []), base, today)
            for cid, intent in intents.items()}


# Add-transaction form

def buy_warning(intent: SellIntent, ticker: str) -> str:
    return (f'You have a pending decision to sell {ticker} (since {format_day(intent.decided_on)}). '
            'Cancel it on the Checkpoints page if you have changed your mind.')


def _sold_now(user_id: int, intents: dict) -> dict:
    """{company_id: % sold}, computed fresh from the SELL transactions (nothing is saved)."""
    transactions = _transactions_for(user_id, intents, ('SELL',))
    return {company_id: round(fraction_sold(counted_sells(intent, transactions.get(company_id, []))) * 100, 2)
            for company_id, intent in intents.items()}


def company_summary(user_id: int, company_id: int) -> Optional[str]:
    """'Full exit decided 18 Dec 2026 · 40% sold' for the company page, or None with no live decision."""
    intent = live_for(user_id, [company_id]).get(company_id)
    if intent is None:
        return None
    sold = _sold_now(user_id, {company_id: intent})[company_id]
    return f'{target_label(intent)} decided {format_day(intent.decided_on)} · {_pct_label(sold)} sold'


def transaction_notes(user_id: int) -> dict:
    """{company_id: {'sell': note, 'buy': warning}} for the add-transaction form, one per live intent.

    Progress is computed fresh from the transactions (nothing is saved): the form may open before
    the Checkpoints page has resolved the latest sale.
    """
    intents = live_for(user_id)
    if not intents:
        return {}
    companies = {c.id: c for c in Company.query.filter(Company.id.in_(list(intents)))}
    positions = {p.company_id: p for p in PortfolioPosition.query.filter(
        PortfolioPosition.user_id == user_id, PortfolioPosition.company_id.in_(list(intents)))}
    sold_by_company = _sold_now(user_id, intents)
    notes = {}
    for company_id, intent in intents.items():
        company, position = companies.get(company_id), positions.get(company_id)
        sold = sold_by_company[company_id]
        shares = int(position.total_shares or 0) if position else 0
        target = 'full exit' if intent.full_exit else f'trim {_pct_label(intent.target_pct)}'
        notes[company_id] = {
            'sell': (f'Part of your sell decision from {format_day(intent.decided_on)}: {target}, '
                     f'{_pct_label(sold)} sold so far, {shares:,} {"share" if shares == 1 else "shares"} left.'),
            'buy': buy_warning(intent, company.ticker_symbol if company else ''),
        }
    return notes
