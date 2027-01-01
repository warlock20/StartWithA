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

"""Buy intents, the buy side of trade intents: a plan to build a position in tranches.

A plan has a target (money, in the user's reporting currency) split into tranches, each with a
maximum in the intent's limit metric (price, market cap or EV; none = at market). BUY
transactions dated on or after the decision fill the tranches in order; each part of a purchase
is judged against its own tranche's limit (within plan or above plan). The plan is edited in
place, with a history (IntentTrancheChange), never replaced. Buy-zone episodes (buy_zones) record
what the user did when a limit was reached.

Money is quantity × price_per_share_base (fees left out), so it needs no split adjustment. Price
limits are stored in the decision day's terms and split-adjusted with split_factor_between.

Nothing here commits; the route or the Celery task does.
"""

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

from app import db
from app.models import (BuyIntent, BuyZoneEpisode, Company, IntentTranche, IntentTrancheChange, PortfolioPosition,
                        ResearchProject, Transaction, User)
from app.models.buy_intent import (IN_ZONE, LIMIT_METRICS, MAX_TRANCHES, REASON_KINDS, REASON_LABELS, REVIEW_DAYS,
                                   SKIPPED, T_FILLED, T_PARTIAL, WAITING)
from app.models.portfolio import ExchangeRate, shares_held_on
from app.models.trade_intent import (BUY, CANCELLED, FILLED, LIVE_STATUSES, OPEN, PARTIAL, SELL, SUPERSEDED, VOID,
                                     TradeIntent)
from app.services.config_service import get_config
from app.services.currency_service import CurrencyService
from app.services import watchlist_targets  # the module: watchlist_targets imports buy_zones
from app.services.intents import buy_zones
from app.services.intents.core import (MAX_LIMIT, REOPEN_DAYS, IntentError, IntentSide, ago, close, format_day, journal,
                                       live_any, money, parse_date, parse_decimal, parse_money, parse_text,
                                       pct_label, register, review_label, review_on_from, save,
                                       split_factor_between, transactions_for)
from app.utils.time_utils import date, datetime, naive_utc, timedelta

CENT = Decimal('0.01')
SMALL_SPILL = Decimal('0.05')  # a spill under 5% of the next tranche stays with the tranche it started in
OVERSHOOT = Decimal('0.05')  # bought beyond the target by more than this: ask to raise the target
TOLERANCE_CONFIG_KEY = 'buy_plan_tolerance_pct'
DEFAULT_TOLERANCE_PCT = Decimal('1')
RATE_DAYS = 7  # how far back a cached exchange rate may be used to judge a purchase in another currency

NOT_FOUND_MESSAGE = 'This buy plan is not live any more.'
SELL_PENDING_MESSAGE = 'A sell decision is pending. Cancel it first.'
ALREADY_LIVE_MESSAGE = 'A buy plan is already live for this company. Edit it instead.'


# Settings

def tolerance_pct(user_id: int) -> Decimal:
    value = get_config(TOLERANCE_CONFIG_KEY, user_id=user_id, default=None)
    try:
        return Decimal(str(value)) if value is not None else DEFAULT_TOLERANCE_PCT
    except Exception:
        return DEFAULT_TOLERANCE_PCT


# Queries

def live_for(user_id: int, company_ids=None) -> dict:
    """Live buy intents (open, partial) by company id."""
    query = BuyIntent.query.filter(BuyIntent.user_id == user_id, BuyIntent.status.in_(LIVE_STATUSES))
    if company_ids is not None:
        company_ids = list(company_ids)
        if not company_ids:
            return {}
        query = query.filter(BuyIntent.company_id.in_(company_ids))
    return {intent.company_id: intent for intent in query.all()}


def tranches_for(intent_ids) -> dict:
    """{intent_id: [tranches in seq order]}."""
    intent_ids = list(intent_ids or [])
    out = {i: [] for i in intent_ids}
    if not intent_ids:
        return out
    for row in IntentTranche.query.filter(IntentTranche.intent_id.in_(intent_ids)).order_by(IntentTranche.seq):
        out.setdefault(row.intent_id, []).append(row)
    return out


def _base_currency(user_id: int) -> str:
    user = db.session.get(User, user_id)
    return ((user.base_currency if user else None) or 'USD').upper()


def _per_share(position: PortfolioPosition) -> Optional[Decimal]:
    """A share's value in the reporting currency: today's price, else its cost while it has no price yet."""
    for value in (position.current_price_base, position.average_cost_basis_base, position.average_cost_basis):
        if value is not None:
            return Decimal(str(value))
    return None


def _position_value(position: PortfolioPosition, shares=None) -> Optional[Decimal]:
    """The shares' value from the share count, not current_value: recording a trade changes the count at
    once, the stored value only at the next price refresh. None when a held position has no price or cost."""
    shares = Decimal(str(position.total_shares if shares is None else shares or 0))
    if not shares:
        return Decimal(0)
    per = _per_share(position)
    if per is None:
        return None
    count = Decimal(str(position.total_shares or 0))
    stored = position.current_value_base if position.current_value_base is not None else position.current_value
    if position.current_price_base is None or stored is None or not count:
        return shares * per
    stored = Decimal(str(stored))

    def up_to_date(price: Decimal) -> bool:
        return abs(stored - count * price) <= count * CENT / 2 + CENT

    if not up_to_date(per) and position.last_price_update is not None:
        # A split recorded since the refresh changed the count, not yet the price
        splits = transactions_for(position.user_id, [position.company_id], ('SPLIT',)).get(position.company_id, [])
        per /= split_factor_between(splits, position.last_price_update.date())
    # The stored price is rounded to cents (a €0.004 share reads as 0), the stored value is not: use it while
    # it is for today's share count
    return shares * stored / count if up_to_date(per) else shares * per


def _cash(user_id: int) -> Decimal:
    user = db.session.get(User, user_id)
    return Decimal(str(user.cash_balance)) if user is not None and user.cash_balance is not None else Decimal(0)


def _available(user_id: int, company_id: int, on: date) -> Decimal:
    """The money a plan decided on `on` can use without a deposit: the cash, and what its purchases since
    then have already cost (they count for the plan, and the cash is down by them)."""
    spent = sum((buy_money(t) for t in _buys_since(
        transactions_for(user_id, [company_id], ('BUY',)).get(company_id, []), on)), Decimal(0))
    return max(_cash(user_id), Decimal(0)) + spent


def portfolio_value(user_id: int) -> Decimal:
    """The portfolio's value in the reporting currency: active positions plus cash."""
    total = Decimal(0)
    for position in PortfolioPosition.query.filter_by(user_id=user_id).all():
        if position.is_active:
            total += _position_value(position) or Decimal(0)
    return total + _cash(user_id)


def limit_currency(company: Company, position: Optional[PortfolioPosition]) -> str:
    """The currency of a plan's limits, the one the stock trades in: the position's, else the ticker's
    exchange's when the suffix is a known one.

    The reporting currency (of the financial statements) is the last resort: a company reporting in
    TWD can trade as a USD ADR, and the nightly check skips a plan whose currency is not the quote's.
    The sizing step sends the quote's own currency when it could fetch it (limit_currency).
    """
    if position is not None and position.currency:
        return position.currency.upper()
    known = CurrencyService.known_ticker_currency(company.ticker_symbol) if company.ticker_symbol else None
    return (known or company.reporting_currency or 'USD').upper()


# Input

def _tranches_input(raw) -> list:
    if isinstance(raw, str):
        if not raw.strip():
            return []
        try:
            raw = json.loads(raw)
        except ValueError:
            raise IntentError('The tranches could not be read.')
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(t, dict) for t in raw):
        raise IntentError('The tranches could not be read.')
    return raw


def held_value(user_id: int, company_id: int, on: date) -> Optional[Decimal]:
    """What the shares held before a decision on `on` are worth today, in the reporting currency.

    That day's purchases are left out: they count for the plan (_shares_before, counted_buys), so they
    are part of what it buys. None when shares are held but have neither a price nor a cost.
    """
    position = PortfolioPosition.query.filter_by(user_id=user_id, company_id=company_id).first()
    if position is None or not position.is_active:
        return Decimal(0)
    return _position_value(position, _shares_before(user_id, company_id, on))


def pct_target(pct: Decimal, total: Decimal, held: Decimal, cash: Decimal) -> Decimal:
    """What to buy for the position to weigh pct% of the portfolio after buying.

    Bought from cash, the total stays the same. Past the cash the app records a deposit for the
    shortfall (CashService.update_after_transaction), which grows the total by as much: then
    held + x = p * (total + x - cash), so x = (p * (total - cash) - held) / (1 - p).
    cash: _available(...), which includes what the plan's own purchases so far have cost.
    """
    p, cash = pct / 100, max(cash, Decimal(0))
    buy = p * total - held
    if buy > cash:
        if p >= 1:
            raise IntentError('At 100% every other holding would have to go. '
                              'Enter a lower percentage or the target as an amount.')
        buy = (p * (total - cash) - held) / (1 - p)
    return buy.quantize(CENT)


def pct_basis(data: dict, total: Decimal, held: Optional[Decimal], cash: Decimal) -> tuple:
    """(total, held, cash) for a percentage target: the ones the form showed when it sends all three,
    so a price refresh while the form was open does not change the target under its tranches."""
    sent = [parse_decimal(data.get(k), 'portfolio value') for k in ('portfolio_basis', 'held_basis', 'cash_basis')]
    if all(v is not None for v in sent) and all(v >= 0 for v in sent):
        return tuple(sent)
    return total, held, cash


def parse_plan(data: dict, currency: str, portfolio_total: Decimal, held: Optional[Decimal] = Decimal(0),
               cash: Decimal = Decimal(0)) -> tuple:
    """(target, [(amount, limit or None)]) from the sizing step. The tranches must add up to the target.

    A percentage is the position's weight after buying (pct_target): what is already held counts
    towards it. held: held_value(...), None when the holding has no value to count.
    """
    pct = parse_decimal(data.get('target_pct'), 'percentage of the portfolio')
    if pct is not None:
        if not (0 < pct <= 100):
            raise IntentError('The percentage of the portfolio must be above 0 and at most 100.')
        if portfolio_total <= 0:
            raise IntentError('Your portfolio has no value yet. Enter the target as an amount.')
        if held is None:
            raise IntentError('This holding has no price or cost yet. Enter the target as an amount.')
        target = pct_target(pct, portfolio_total, held, cash)
        if held > 0 and target <= 0:
            raise IntentError(f'You already hold {money(held, currency, 0)}, '
                              f'{held / portfolio_total * 100:.1f}% of the portfolio: at or above {pct.normalize():f}%.')
        if target <= 0:
            raise IntentError('That percentage is less than one cent.')
    else:
        target = parse_money(data.get('target'), 'target amount', places=2, required=True)
    raw = _tranches_input(data.get('tranches'))
    if not raw:
        return target, [(target, None)]
    if len(raw) > MAX_TRANCHES:
        raise IntentError(f'A plan has at most {MAX_TRANCHES} tranches.')
    tranches = []
    for seq, item in enumerate(raw, 1):
        amount = parse_money(item.get('amount'), f'amount of tranche {seq}', places=2, required=True)
        limit = parse_money(item.get('limit'), f'maximum of tranche {seq}', places=4, maximum=MAX_LIMIT)
        tranches.append((amount, limit))
    total = sum(a for a, _ in tranches)
    if pct is not None and abs(total - target) < Decimal('1'):
        target = total  # rounding of a percentage target: the tranches decide
    if abs(total - target) >= CENT:
        raise IntentError(f'The tranches add up to {money(total, currency)}, not the target {money(target, currency)}.')
    return target, tranches


# Filling

@dataclass
class Part:
    """A piece of one purchase poured into one tranche."""
    txn: Transaction
    amount: Decimal
    within: bool
    price: Optional[Decimal]  # in the limits' currency, None when it could not be converted


@dataclass
class Pour:
    filled: dict  # tranche id -> money
    within: dict  # tranche id -> money within plan
    parts: dict  # tranche id -> [Part]
    filled_on: dict  # tranche id -> date the tranche filled
    extra: Decimal  # bought beyond every tranche
    bought: Decimal
    last_buy: Optional[date]


def _cached_rate(from_currency: str, to_currency: str, on: date) -> Optional[Decimal]:
    """A cached rate from→to up to RATE_DAYS before `on` (either direction), never fetched."""
    if from_currency == to_currency:
        return Decimal(1)
    window = (ExchangeRate.date <= on, ExchangeRate.date >= on - timedelta(days=RATE_DAYS))
    row = (ExchangeRate.query.filter(ExchangeRate.from_currency == from_currency,
                                     ExchangeRate.to_currency == to_currency, *window)
           .order_by(ExchangeRate.date.desc()).first())
    if row is not None and row.rate:
        return Decimal(str(row.rate))
    row = (ExchangeRate.query.filter(ExchangeRate.from_currency == to_currency,
                                     ExchangeRate.to_currency == from_currency, *window)
           .order_by(ExchangeRate.date.desc()).first())
    if row is not None and row.rate:
        return 1 / Decimal(str(row.rate))
    return None


def price_in(txn: Transaction, currency: Optional[str], base: str) -> Optional[Decimal]:
    """A purchase's price per share in the limits' currency, converted at its trade date's rate."""
    currency = (currency or '').upper()
    if (txn.currency or '').upper() == currency and txn.price_per_share is not None:
        return Decimal(str(txn.price_per_share))
    if txn.price_per_share_base is None:
        return None
    price_base = Decimal(str(txn.price_per_share_base))
    if currency == base:
        return price_base
    rate = _cached_rate(currency, base, txn.date)  # limit currency -> base
    return price_base / rate if rate else None


def limit_changes_for(intent_ids) -> dict:
    """{tranche_id: [its 'limit' history rows, newest first]}, to judge a purchase by the limit of its day."""
    intent_ids = list(intent_ids or [])
    out = {}
    if not intent_ids:
        return out
    rows = (IntentTrancheChange.query
            .filter(IntentTrancheChange.intent_id.in_(intent_ids), IntentTrancheChange.field == 'limit')
            .order_by(IntentTrancheChange.changed_at.desc(), IntentTrancheChange.id.desc()))
    for row in rows:
        out.setdefault(row.tranche_id, []).append(row)
    return out


def limit_on(tranche: IntentTranche, changes: list, on: date) -> Optional[Decimal]:
    """The tranche's stored limit (decision-day terms, None at market) as it stood on `on`.

    A change applies from the day it was made: an edit after a purchase never re-judges it, and a
    limit raised today covers today's purchase. changes: the tranche's limit rows, newest first.
    """
    value = tranche.limit_value
    for change in changes or []:
        if change.changed_at.date() <= on:
            break
        value = change.old_value
    return Decimal(str(value)) if value is not None else None


def _in_episode(episodes: list, on: date) -> bool:
    return any(e.opened_at.date() <= on <= (e.closed_at.date() if e.closed_at else on) for e in episodes)


def _judge(intent: BuyIntent, tranche: IntentTranche, txn: Transaction, splits: list, episodes: list,
           base: str, tolerance: Decimal, changes: Optional[list] = None) -> tuple:
    """(within plan, price in the limits' currency) for the part of `txn` poured into `tranche`,
    against the limit in force on the trade date."""
    price = price_in(txn, intent.price_currency, base)
    stored = limit_on(tranche, changes, txn.date)
    if stored is None:
        return True, price
    if intent.limit_metric != 'price':
        return _in_episode(episodes, txn.date), price
    if price is None:
        return False, None
    limit = stored / split_factor_between(splits, intent.decided_on, txn.date)
    return price <= limit * (1 + tolerance / 100), price


def buy_money(txn: Transaction) -> Decimal:
    """What a purchase counts for in a plan: quantity × price_per_share_base, to the cent."""
    return (Decimal(txn.quantity) * Decimal(str(txn.price_per_share_base))).quantize(CENT)


def _buys_since(transactions: list, on: date) -> list:
    return [t for t in transactions if t.type == 'BUY' and t.date >= on
            and t.quantity and t.price_per_share_base is not None]


def counted_buys(intent: TradeIntent, transactions: list) -> list:
    """The BUYs that count for a plan: dated on or after the decision. Corporate-action legs never count."""
    return _buys_since(transactions, intent.decided_on)


def pour(intent: BuyIntent, tranches: list, transactions: list, episodes: dict, base: str,
         tolerance: Decimal, changes: Optional[dict] = None) -> Pour:
    """Pour the counted purchases into the tranches in seq order, judging each part.

    changes: limit_changes_for(...), so each part is judged by the limit of its trade date.
    """
    changes = changes or {}
    active = [t for t in tranches if t.status != SKIPPED]
    filled = {t.id: Decimal(0) for t in tranches}
    within = {t.id: Decimal(0) for t in tranches}
    parts = {t.id: [] for t in tranches}
    filled_on = {}
    splits = [t for t in transactions if t.type == 'SPLIT']
    extra = Decimal(0)
    bought = Decimal(0)
    last_buy = None
    i = 0
    for txn in counted_buys(intent, transactions):
        left = buy_money(txn)
        bought += left
        last_buy = txn.date
        while left > 0:
            while i < len(active) and filled[active[i].id] >= Decimal(str(active[i].amount_base)):
                i += 1
            if i >= len(active):
                extra += left
                break
            tranche = active[i]
            amount = Decimal(str(tranche.amount_base))
            take = min(left, amount - filled[tranche.id])
            spill = left - take
            if spill > 0 and i + 1 < len(active) and spill < SMALL_SPILL * Decimal(str(active[i + 1].amount_base)):
                take = left
            ok, price = _judge(intent, tranche, txn, splits, episodes.get(tranche.id, []), base, tolerance,
                               changes.get(tranche.id))
            filled[tranche.id] += take
            if ok:
                within[tranche.id] += take
            parts[tranche.id].append(Part(txn=txn, amount=take, within=ok, price=price))
            if filled[tranche.id] >= amount and tranche.id not in filled_on:
                filled_on[tranche.id] = txn.date
            left -= take
    return Pour(filled=filled, within=within, parts=parts, filled_on=filled_on, extra=extra, bought=bought,
                last_buy=last_buy)


def _refresh(intent: BuyIntent, tranches: list, transactions: list, episodes: dict, open_eps: dict, base: str,
             tolerance: Decimal, now: datetime, changes: Optional[dict] = None) -> Pour:
    """Recompute the tranches' fill and the intent's filled_pct and status. Returns the pour."""
    result = pour(intent, tranches, transactions, episodes, base, tolerance, changes)
    all_done = True
    for tranche in tranches:
        if tranche.status == SKIPPED:
            continue
        got = result.filled[tranche.id].quantize(CENT)
        if Decimal(str(tranche.filled_base)) != got:
            tranche.filled_base = got
        within = result.within[tranche.id].quantize(CENT)
        if Decimal(str(tranche.within_plan_base)) != within:
            tranche.within_plan_base = within
        if got >= Decimal(str(tranche.amount_base)):
            status = T_FILLED
            when = result.filled_on.get(tranche.id)
            filled_at = datetime(when.year, when.month, when.day) if when else tranche.filled_at
        else:
            all_done = False
            status = T_PARTIAL if got > 0 else (IN_ZONE if tranche.id in open_eps else WAITING)
            filled_at = None
        if tranche.status != status:
            tranche.status = status
        if tranche.filled_at != filled_at:
            tranche.filled_at = filled_at
    target = Decimal(str(intent.target_amount_base))
    pct = round(float(result.bought / target * 100), 2) if target > 0 else 0.0
    if abs((intent.filled_pct or 0) - pct) > 1e-9:
        intent.filled_pct = pct

    if intent.status == FILLED:
        if all_done or intent.closed_at is None:
            return result
        # A filling purchase was deleted or edited: re-open, unless another decision is live by now.
        others = live_any(intent.user_id, [intent.company_id])
        if others and others[intent.company_id].id != intent.id:
            return result
        intent.status = PARTIAL if result.bought > 0 else OPEN
        intent.closed_at = None
        intent.close_note = None
        return result
    if all_done:
        close(intent, FILLED, now)
        buy_zones.close_for_intent(intent.id, 'intent_closed', now)
        return result
    status = PARTIAL if result.bought > 0 else OPEN
    if intent.status != status:
        intent.status = status
    return result


@dataclass
class Context:
    """What pouring needs for a set of plans, loaded in one go."""
    tranches: dict  # intent id -> tranches
    transactions: dict  # company id -> BUY and SPLIT rows
    episodes: dict  # tranche id -> all episodes
    open_eps: dict  # tranche id -> open episode
    changes: dict  # tranche id -> limit history, newest first


def _context(user_id: int, intents: list) -> Context:
    ids = [i.id for i in intents]
    return Context(tranches_for(ids), transactions_for(user_id, {i.company_id for i in intents}, ('BUY', 'SPLIT')),
                   buy_zones.episodes_by_tranche(ids), buy_zones.open_episodes(ids), limit_changes_for(ids))


def refresh_one(intent: BuyIntent, now: datetime) -> None:
    ctx = _context(intent.user_id, [intent])
    _refresh(intent, ctx.tranches.get(intent.id, []), ctx.transactions.get(intent.company_id, []), ctx.episodes,
             ctx.open_eps, _base_currency(intent.user_id), tolerance_pct(intent.user_id), now, ctx.changes)
    db.session.flush()


def resolve(user_id: int, now: datetime) -> bool:
    """Live and recently filled plans up to date from the transactions, then the buy-zone episodes."""
    cutoff = naive_utc(now) - timedelta(days=REOPEN_DAYS)
    intents = (BuyIntent.query
               .filter(BuyIntent.user_id == user_id,
                       db.or_(BuyIntent.status.in_(LIVE_STATUSES),
                              db.and_(BuyIntent.status == FILLED, BuyIntent.closed_at >= cutoff)))
               .order_by(BuyIntent.id).all())
    changed = False
    bought_on = {}  # tranche id -> the dates of the purchases poured into it
    if intents:
        ctx = _context(user_id, intents)
        transactions = ctx.transactions
        base, tolerance = _base_currency(user_id), tolerance_pct(user_id)
        for intent in sorted(intents, key=lambda i: (i.status == FILLED, i.id)):
            rows = ctx.tranches.get(intent.id, [])
            before = (intent.status, intent.filled_pct, intent.closed_at,
                      [(t.status, t.filled_base, t.within_plan_base) for t in rows])
            result = _refresh(intent, rows, transactions.get(intent.company_id, []), ctx.episodes, ctx.open_eps,
                              base, tolerance, now, ctx.changes)
            for tranche_id, parts in result.parts.items():
                bought_on[tranche_id] = [part.txn.date for part in parts]
            db.session.flush()
            after = (intent.status, intent.filled_pct, intent.closed_at,
                     [(t.status, Decimal(str(t.filled_base)), Decimal(str(t.within_plan_base))) for t in rows])
            before = (before[0], before[1], before[2],
                      [(s, Decimal(str(f)), Decimal(str(w))) for s, f, w in before[3]])
            changed = changed or before != after
    return buy_zones.resolve(user_id, now, bought_on) or changed


# Actions

def _company(user_id: int, company_id) -> Company:
    company = db.session.get(Company, company_id) if company_id else None
    if company is None or company.user_id != user_id:
        raise LookupError('company')
    return company


def _live(user_id: int, intent_id) -> BuyIntent:
    intent = db.session.get(BuyIntent, intent_id) if intent_id else None
    if intent is None or intent.user_id != user_id:
        raise LookupError('buy intent')
    if intent.status not in LIVE_STATUSES:
        raise IntentError(NOT_FOUND_MESSAGE)
    return intent


def _shares_before(user_id: int, company_id: int, on: date) -> int:
    """Shares held at the start of the decision day: that day's purchases count for the plan."""
    bought_that_day = sum(t.quantity or 0 for t in Transaction.query.filter(
        Transaction.user_id == user_id, Transaction.company_id == company_id,
        Transaction.type == 'BUY', Transaction.date == on))
    return max(0, shares_held_on(company_id, user_id, on) - bought_that_day)


def _close_replaced(old: TradeIntent, now: datetime, note: str) -> None:
    close(old, SUPERSEDED, now, note)
    buy_zones.close_for_intent(old.id, 'intent_closed', now)
    db.session.flush()


def create(user_id: int, company_id: int, data: dict, now: datetime, project=None,
           replace: bool = False) -> BuyIntent:
    """Record a plan to build a position. Raises LookupError for a company that is not the user's.

    project: the research project whose invest or watchlist decision creates it (reason
    research_invest). replace: a live buy plan is superseded instead of refused.
    """
    if not isinstance(data, dict):
        raise IntentError('Invalid request.')
    today = naive_utc(now).date()
    company = _company(user_id, company_id)
    live = live_any(user_id, [company.id]).get(company.id)
    if live is not None and live.side == SELL:
        raise IntentError(SELL_PENDING_MESSAGE)
    if live is not None and not replace:
        raise IntentError(ALREADY_LIVE_MESSAGE)
    position = PortfolioPosition.query.filter_by(user_id=user_id, company_id=company.id).first()
    base = _base_currency(user_id)

    if project is not None:
        reason_kind = 'research_invest'
        reason_note = parse_text(data.get('reason_note'))
    else:
        reason_kind = data.get('reason_kind')
        if reason_kind not in REASON_KINDS or reason_kind == 'research_invest':
            raise IntentError('Choose why you are adding.')
        reason_note = parse_text(data.get('reason_note'))
        if reason_kind == 'other' and not reason_note:
            raise IntentError('Say why you are adding.')
    metric = data.get('limit_metric') or 'price'
    if metric not in LIMIT_METRICS:
        raise IntentError('Unknown limit.')
    decided_on = parse_date(data.get('decided_on'), 'decision date') or today
    if decided_on > today:
        raise IntentError('The decision date cannot be in the future.')
    target, tranches = parse_plan(data, base, *pct_basis(
        data, portfolio_value(user_id), held_value(user_id, company.id, decided_on),
        _available(user_id, company.id, decided_on)))
    currency = (parse_text(data.get('limit_currency')) or limit_currency(company, position)).upper()
    if len(currency) != 3 or not currency.isalpha():
        raise IntentError('Unknown currency.')
    decided_price = parse_money(data.get('decided_price'), 'price when decided')
    if decided_price is None and position is not None and position.current_price is not None \
            and (position.currency or '').upper() == currency:
        decided_price = Decimal(str(position.current_price))

    intent = BuyIntent(
        user_id=user_id, company_id=company.id, decided_on=decided_on,
        shares_at_decision=_shares_before(user_id, company.id, decided_on),
        reason_kind=reason_kind, reason_note=reason_note, decided_price=decided_price, price_currency=currency,
        review_on=review_on_from(data, today, REVIEW_DAYS), status=OPEN, filled_pct=0.0,
        target_amount_base=target, amount_currency=base, limit_metric=metric,
        research_project_id=project.id if project is not None else None,
    )
    if live is not None:
        intent.supersedes_id = live.id
        _close_replaced(live, now, 'Replaced by a new plan')
    save(intent, ALREADY_LIVE_MESSAGE)
    for seq, (amount, limit) in enumerate(tranches, 1):
        db.session.add(IntentTranche(intent_id=intent.id, seq=seq, amount_base=amount, limit_value=limit,
                                     filled_base=0, within_plan_base=0, status=WAITING))
    db.session.flush()
    refresh_one(intent, now)
    return intent


def _tranche_of(intent: BuyIntent, tranche_id) -> IntentTranche:
    tranche = db.session.get(IntentTranche, tranche_id) if tranche_id else None
    if tranche is None or tranche.intent_id != intent.id:
        raise IntentError('That tranche is not part of this plan.')
    return tranche


def _log(intent: BuyIntent, tranche: IntentTranche, what: str, old, new, note: Optional[str], now: datetime) -> None:
    db.session.add(IntentTrancheChange(intent_id=intent.id, tranche_id=tranche.id, changed_at=naive_utc(now),
                                       field=what, old_value=old, new_value=new, note=note))


def edit_plan(user_id: int, intent_id: int, data: dict, now: datetime) -> BuyIntent:
    """Edit tranches that are not filled, in place, with a history row per change.

    data: {'tranches': [{'id', 'amount', 'limit', 'skip'}], 'add': [{'amount', 'limit'}], 'note'}. A
    limit is typed in today's terms and stored in the decision day's (split-adjusted back).
    The target becomes the sum of the tranches that are not skipped.
    """
    intent = _live(user_id, intent_id)
    data = data if isinstance(data, dict) else {}
    note = parse_text(data.get('note'))
    refresh_one(intent, now)
    splits = transactions_for(user_id, [intent.company_id], ('SPLIT',)).get(intent.company_id, [])
    factor = split_factor_between(splits, intent.decided_on) if intent.limit_metric == 'price' else Decimal(1)
    base = intent.amount_currency
    rows = tranches_for([intent.id])[intent.id]
    by_id = {t.id: t for t in rows}
    for item in _tranches_input(data.get('tranches')):
        tranche = by_id.get(item.get('id')) or _tranche_of(intent, item.get('id'))
        label = f'tranche {tranche.seq}'
        filled = Decimal(str(tranche.filled_base))
        if tranche.status in (T_FILLED, SKIPPED):
            continue
        if bool(item.get('skip')):
            if filled > 0:
                raise IntentError(f'Part of {label} is bought already. Lower its amount instead, or use Stop here.')
            _log(intent, tranche, 'skipped', tranche.amount_base, None, note, now)
            tranche.status = SKIPPED
            buy_zones.close_for_tranche(tranche.id, 'tranche_changed', now)
            continue
        if 'amount' in item:
            amount = parse_money(item.get('amount'), f'amount of {label}', places=2, required=True)
            if amount < filled:
                raise IntentError(f'{money(filled, base)} of {label} is bought already; its amount cannot be lower.')
            if amount != Decimal(str(tranche.amount_base)):
                _log(intent, tranche, 'amount', tranche.amount_base, amount, note, now)
                tranche.amount_base = amount
        if 'limit' in item:
            typed = parse_money(item.get('limit'), f'maximum of {label}', places=4, maximum=MAX_LIMIT)
            # The form shows today's limit at 4 decimals: typed back unchanged, it is not a change
            # (a limit split-adjusted to 33.3333... must not be re-stored as 99.9999)
            shown = limit_input(buy_zones.limit_today(intent, tranche, splits), intent.limit_metric)
            if (typed is None and not shown) or (typed is not None and shown and typed == Decimal(shown)):
                continue
            stored = (typed * factor).quantize(Decimal('0.0001')) if typed is not None else None
            old = Decimal(str(tranche.limit_value)) if tranche.limit_value is not None else None
            if stored != old:
                _log(intent, tranche, 'limit', old, stored, note, now)
                tranche.limit_value = stored
                buy_zones.close_for_tranche(tranche.id, 'tranche_changed', now)
    added = _tranches_input(data.get('add'))
    next_seq = max((t.seq for t in rows), default=0) + 1
    for offset, item in enumerate(added):
        amount = parse_money(item.get('amount'), 'amount of the new tranche', places=2, required=True)
        typed = parse_money(item.get('limit'), 'maximum of the new tranche', places=4, maximum=MAX_LIMIT)
        tranche = IntentTranche(intent_id=intent.id, seq=next_seq + offset, amount_base=amount,
                                limit_value=(typed * factor).quantize(Decimal('0.0001')) if typed is not None else None,
                                filled_base=0, within_plan_base=0, status=WAITING)
        db.session.add(tranche)
        db.session.flush()
        _log(intent, tranche, 'added', None, amount, note, now)
    db.session.flush()
    rows = tranches_for([intent.id])[intent.id]
    active = [t for t in rows if t.status != SKIPPED]
    if not active:
        raise IntentError('A plan needs at least one tranche. Use Stop here or Cancel plan instead.')
    if len(active) > MAX_TRANCHES:
        raise IntentError(f'A plan has at most {MAX_TRANCHES} tranches.')
    intent.target_amount_base = sum(Decimal(str(t.amount_base)) for t in active)
    db.session.flush()
    refresh_one(intent, now)
    return intent


def stop(user_id: int, intent_id: int, reason, now: datetime) -> BuyIntent:
    """Stop here: skip what is left; the plan counts as filled at the smaller size. With nothing bought, a cancel."""
    intent = _live(user_id, intent_id)
    reason = parse_text(reason)
    if not reason:
        raise IntentError('Say why you are stopping here.')
    refresh_one(intent, now)
    if intent.status not in LIVE_STATUSES:
        raise IntentError(NOT_FOUND_MESSAGE)
    rows = tranches_for([intent.id])[intent.id]
    if sum(Decimal(str(t.filled_base)) for t in rows) <= 0:
        return cancel(user_id, intent_id, reason, now)
    company = db.session.get(Company, intent.company_id)
    for tranche in rows:
        filled = Decimal(str(tranche.filled_base))
        if tranche.status in (T_FILLED, SKIPPED):
            continue
        if filled > 0:
            _log(intent, tranche, 'amount', tranche.amount_base, filled, reason, now)
            tranche.amount_base = filled
            tranche.status = T_FILLED
        else:
            _log(intent, tranche, 'skipped', tranche.amount_base, None, reason, now)
            tranche.status = SKIPPED
    intent.target_amount_base = sum(Decimal(str(t.amount_base)) for t in rows if t.status != SKIPPED)
    entry = journal(user_id, intent.company_id, f'Stopped building {company.ticker_symbol}', reason, 'buy_intent')
    intent.close_entry_id = entry.id
    db.session.flush()
    refresh_one(intent, now)
    if intent.status in LIVE_STATUSES:
        close(intent, FILLED, now)
    intent.close_note = reason
    buy_zones.close_for_intent(intent.id, 'intent_closed', now)
    return intent


def cancel(user_id: int, intent_id: int, reason, now: datetime) -> BuyIntent:
    """No longer building. The reason is required and saved as a journal entry."""
    intent = _live(user_id, intent_id)
    reason = parse_text(reason)
    if not reason:
        raise IntentError('Say why you are no longer buying.')
    company = db.session.get(Company, intent.company_id)
    entry = journal(user_id, intent.company_id, f'Cancelled buy plan for {company.ticker_symbol}', reason,
                    'buy_intent')
    intent.close_entry_id = entry.id
    close(intent, CANCELLED, now, reason)
    buy_zones.close_for_intent(intent.id, 'intent_closed', now)
    return intent


def close_for_research(intent: BuyIntent, status: str, note: str, now: datetime) -> None:
    """Closed by a research event (pass, too hard, reopened, removed from the watchlist)."""
    close(intent, status, now, note)
    buy_zones.close_for_intent(intent.id, 'intent_closed', now)


def still_building(user_id: int, intent_id: int, data: dict, now: datetime) -> BuyIntent:
    """The answer to a review: the next review date (default REVIEW_DAYS from today)."""
    intent = _live(user_id, intent_id)
    data = data if isinstance(data, dict) else {}
    intent.review_on = review_on_from(data, naive_utc(now).date(), REVIEW_DAYS)
    intent.last_reviewed_at = naive_utc(now)
    return intent


def answer_zone(user_id: int, intent_id: int, now: datetime) -> BuyIntent:
    """Yes to "Was that your answer?": a purchase for the plan went to another tranche (tranches
    fill in order) and answered its buy-zone alert. Every alerting episode of the plan with such a
    purchase is answered; they stay open, and are asked about again REASK_PCT lower."""
    intent = _live(user_id, intent_id)
    episodes = [e for e in buy_zones.alerting(user_id) if e.intent_id == intent.id]
    if not episodes:
        raise IntentError(buy_zones.NOT_FOUND_MESSAGE)
    ctx = _context(user_id, [intent])
    base, tolerance = _base_currency(user_id), tolerance_pct(user_id)
    answered = [e for e in episodes if _bought_since(intent, ctx, base, tolerance, e)[0] > 0]
    if not answered:
        raise IntentError('Nothing was bought for this plan since the price reached the limit.')
    for episode in answered:
        buy_zones.answer(episode, now)
    db.session.flush()
    return intent


def answer_overshoot(user_id: int, intent_id: int, raise_target: bool, now: datetime) -> BuyIntent:
    """Bought beyond the target: Raise adds the extra as a filled tranche at market; Keep leaves it unplanned."""
    intent = db.session.get(BuyIntent, intent_id) if intent_id else None
    if intent is None or intent.user_id != user_id:
        raise LookupError('buy intent')
    if intent.status not in LIVE_STATUSES + (FILLED,):
        raise IntentError(NOT_FOUND_MESSAGE)
    refresh_one(intent, now)
    info = overshoot(intent)
    if info is None:
        raise IntentError('Nothing was bought beyond the plan.')
    extra, _ = info
    rows = tranches_for([intent.id])[intent.id]
    last = rows[-1]
    if raise_target:
        tranche = IntentTranche(intent_id=intent.id, seq=max(t.seq for t in rows) + 1, amount_base=extra,
                                limit_value=None, filled_base=0, within_plan_base=0, status=WAITING)
        db.session.add(tranche)
        db.session.flush()
        _log(intent, tranche, 'added', None, extra, 'Raised the target after buying more', now)
        intent.target_amount_base = Decimal(str(intent.target_amount_base)) + extra
    else:
        _log(intent, last, 'kept', intent.target_amount_base, intent.target_amount_base, None, now)
    db.session.flush()
    refresh_one(intent, now)
    return intent


def overshoot(intent: BuyIntent, transactions: Optional[list] = None) -> Optional[tuple]:
    """(extra, bought) when bought beyond the target by more than OVERSHOOT and not yet answered.

    bought is summed from the purchases, to the cent, as pour() sums it: filled_pct is rounded, and
    Raise adds exactly `extra` as a tranche, which must fill. transactions: the company's BUY rows
    (loaded when not given).
    """
    target = Decimal(str(intent.target_amount_base or 0))
    if target <= 0 or float(intent.filled_pct or 0) <= float(100 * (1 + OVERSHOOT)) - 0.01:
        return None  # clearly within OVERSHOOT: no need to load the purchases
    if transactions is None:
        transactions = transactions_for(intent.user_id, [intent.company_id], ('BUY',)).get(intent.company_id, [])
    buys = counted_buys(intent, transactions)
    bought = sum((buy_money(t) for t in buys), Decimal(0))
    extra = bought - target
    if extra <= target * OVERSHOOT:
        return None
    last_buy = buys[-1].date if buys else None
    kept = (IntentTrancheChange.query.filter_by(intent_id=intent.id, field='kept')
            .order_by(IntentTrancheChange.changed_at.desc()).first())
    if kept is not None and last_buy is not None and kept.changed_at.date() >= last_buy:
        return None
    return extra, bought


# Views

METRIC_COLUMN = {'price': 'Max price', 'market_cap': 'Max market cap', 'enterprise_value': 'Max EV'}


@dataclass
class TrancheRow:
    id: int
    seq: int
    amount_label: str
    limit_label: str  # "€8.50" or "at market"
    limit_today: Optional[Decimal]
    status: str
    pill: str
    pill_kind: str  # filled, above, partial, waiting, zone, near, skipped
    detail: str
    room: Decimal  # still to buy in this tranche


@dataclass
class Marker:
    label: str
    value: Decimal
    kind: str  # now, limit, bought


@dataclass
class BuildingUp:
    """What the Checkpoints card (and the company page) shows for a live buy plan."""
    intent_id: int
    company_id: int
    status: str
    headline: str  # "€20,000 in 3 tranches"
    decided_label: str  # "decided 3 Dec 2026 · 14 days ago"
    review_label: str
    review_due: bool
    bought: Decimal
    target: Decimal
    pct: float
    bought_label: str
    target_label: str
    to_invest_label: str
    metric: str
    metric_column: str
    currency: str  # the limits' currency
    now_value: Optional[Decimal]
    now_label: Optional[str]
    why: str
    tranches: list = field(default_factory=list)
    markers: list = field(default_factory=list)
    near: bool = False
    in_zone: bool = False
    overshoot_label: Optional[str] = None
    research_project_id: Optional[int] = None

    @property
    def markers_label(self) -> str:
        return '; '.join(m.label for m in self.markers)


def _now_value(intent: BuyIntent, position: Optional[PortfolioPosition]) -> Optional[Decimal]:
    """Today's value of the limit metric: the nightly check's, else the position's price for price limits."""
    if intent.last_value is not None:
        return Decimal(str(intent.last_value))
    if intent.limit_metric == 'price' and position is not None and position.current_price is not None \
            and (position.currency or '').upper() == (intent.price_currency or '').upper():
        return Decimal(str(position.current_price))
    return None


def _day(value: date) -> str:
    return f'{value.day} {value.strftime("%b")}'


def _why(intent: BuyIntent, project) -> str:
    if intent.reason_kind == 'research_invest' and project is not None:
        decided = project.decision_date.date() if project.decision_date else intent.decided_on
        what = 'watchlist' if project.decision == 'watchlist' else 'invest'
        text = f'Research decided {what}, {format_day(decided)}'
        if project.decision_confidence:
            text += f' (confidence {project.decision_confidence}/10)'
        return text + '.'
    label = REASON_LABELS.get(intent.reason_kind, intent.reason_kind)
    return f'{label}: {intent.reason_note}' if intent.reason_note else f'{label}.'


def _tranche_row(intent: BuyIntent, tranche: IntentTranche, parts: list, limit_now: Optional[Decimal],
                 now_value: Optional[Decimal], near: Decimal, episode: Optional[BuyZoneEpisode]) -> TrancheRow:
    base, cur, metric = intent.amount_currency, intent.price_currency, intent.limit_metric
    amount = Decimal(str(tranche.amount_base))
    filled = Decimal(str(tranche.filled_base))
    within = Decimal(str(tranche.within_plan_base))
    room = max(Decimal(0), amount - filled)
    limit_label = watchlist_targets.format_watch_value(metric, limit_now, cur) if limit_now is not None else 'at market'
    status = tranche.status
    if status == SKIPPED:
        return TrancheRow(tranche.id, tranche.seq, money(amount, base, 0), limit_label, limit_now, status,
                          'Skipped', 'skipped', '', Decimal(0))
    detail = ''
    if parts and metric == 'price':
        last = parts[-1]
        if last.price is not None:
            detail = f'{_day(last.txn.date)} at {money(last.price, cur)}'
    elif parts:
        detail = f'last bought {_day(parts[-1].txn.date)}'
    if status == T_FILLED:
        if within >= filled:
            pill, kind = 'Filled · within plan', 'filled'
        elif within > 0:
            pill, kind = 'Filled · partly above plan', 'above'
        else:
            pill, kind = 'Filled · above plan', 'above'
    elif status == T_PARTIAL:
        pill, kind = 'Partly bought', 'partial'
        detail = f'{money(filled, base, 0)} of {money(amount, base, 0)} bought' + (f' · {detail}' if detail else '')
    elif episode is not None:
        pill, kind = 'In buy zone', 'zone'
        detail = f'since {_day(episode.opened_at.date())}'
    else:
        pill, kind = 'Waiting', 'waiting'
        if limit_now is None:
            detail = 'bought with your next purchase'
        elif now_value is not None and limit_now > 0:
            above = (now_value / limit_now - 1) * 100
            if above > 0:
                detail = f'now {above:.1f}% above'
                if near > 0 and above <= near:
                    pill, kind = 'Near', 'near'
            else:
                detail = 'at or below the limit'
    return TrancheRow(tranche.id, tranche.seq, money(amount, base, 0), limit_label, limit_now, status, pill, kind,
                      detail, room)


def build_view(intent: BuyIntent, tranches: list, transactions: list, episodes: dict, open_eps: dict,
               position: Optional[PortfolioPosition], project, today: date, near: Decimal,
               tolerance: Decimal, changes: Optional[dict] = None) -> BuildingUp:
    base, cur, metric = intent.amount_currency, intent.price_currency, intent.limit_metric
    result = pour(intent, tranches, transactions, episodes, base, tolerance, changes)
    splits = [t for t in transactions if t.type == 'SPLIT']
    now_value = _now_value(intent, position)
    target = Decimal(str(intent.target_amount_base))
    bought = result.bought
    active = [t for t in tranches if t.status != SKIPPED]
    rows = []
    markers = []
    for tranche in tranches:
        limit_now = buy_zones.limit_today(intent, tranche, splits)
        row = _tranche_row(intent, tranche, result.parts.get(tranche.id, []), limit_now, now_value, near,
                           open_eps.get(tranche.id))
        rows.append(row)
        if limit_now is not None and tranche.status not in (T_FILLED, SKIPPED):
            markers.append(Marker(f'T{tranche.seq} {watchlist_targets.format_watch_value(metric, limit_now, cur)}', limit_now, 'limit'))
    if metric == 'price':
        for tranche in tranches:
            for part in result.parts.get(tranche.id, []):
                if part.price is not None:
                    markers.append(Marker(f'bought {money(part.price, cur)}', part.price, 'bought'))
    if now_value is not None:
        markers.insert(0, Marker(f'now {watchlist_targets.format_watch_value(metric, now_value, cur)}', now_value, 'now'))
    days = (today - intent.decided_on).days
    extra = overshoot(intent, transactions)
    count = len(active)
    return BuildingUp(
        intent_id=intent.id, company_id=intent.company_id, status=intent.status,
        headline=f'{money(target, base, 0)} in {count} {"tranche" if count == 1 else "tranches"}',
        decided_label=f'decided {format_day(intent.decided_on)} · {ago(days)}',
        review_label=review_label(intent.review_on, today), review_due=intent.review_on <= today,
        bought=bought, target=target, pct=min(100.0, float(intent.filled_pct or 0)),
        bought_label=money(bought, base, 0), target_label=money(target, base, 0),
        to_invest_label=money(max(Decimal(0), target - bought), base, 0),
        metric=metric, metric_column=METRIC_COLUMN.get(metric, 'Max'), currency=cur,
        now_value=now_value, now_label=watchlist_targets.format_watch_value(metric, now_value, cur) if now_value is not None else None,
        why=_why(intent, project), tranches=rows, markers=markers,
        near=any(r.pill_kind == 'near' for r in rows), in_zone=any(r.pill_kind == 'zone' for r in rows),
        overshoot_label=(f'{money(extra[1], base, 0)} bought against a plan of {money(target, base, 0)}'
                         if extra else None),
        research_project_id=intent.research_project_id,
    )


def views_for(user_id: int, company_ids, today: date) -> dict:
    """{company_id: BuildingUp} for the live buy plans of these companies (all with None)."""
    intents = live_for(user_id, company_ids)
    if not intents:
        return {}
    rows = list(intents.values())
    ctx = _context(user_id, rows)
    positions = {p.company_id: p for p in PortfolioPosition.query.filter(
        PortfolioPosition.user_id == user_id, PortfolioPosition.company_id.in_(list(intents)))}
    project_ids = [i.research_project_id for i in rows if i.research_project_id]
    projects = {p.id: p for p in ResearchProject.query.filter(ResearchProject.id.in_(project_ids))} \
        if project_ids else {}
    near, tolerance = Decimal(str(watchlist_targets.near_target_pct(user_id))), tolerance_pct(user_id)
    return {
        company_id: build_view(intent, ctx.tranches.get(intent.id, []), ctx.transactions.get(company_id, []),
                               ctx.episodes, ctx.open_eps, positions.get(company_id),
                               projects.get(intent.research_project_id), today, near, tolerance, ctx.changes)
        for company_id, intent in intents.items()
    }


def company_summary(user_id: int, company_id: int) -> Optional[str]:
    """'€20,000 in 3 tranches decided 3 Dec 2026 · €5,000 bought (25%)' for the company page."""
    intent = live_for(user_id, [company_id]).get(company_id)
    if intent is None:
        return None
    count = sum(1 for t in tranches_for([intent.id])[intent.id] if t.status != SKIPPED)
    target = Decimal(str(intent.target_amount_base))
    bought = (target * Decimal(str(intent.filled_pct or 0)) / 100).quantize(CENT)
    text = (f'{money(target, intent.amount_currency, 0)} in {count} {"tranche" if count == 1 else "tranches"} '
            f'decided {format_day(intent.decided_on)} · {money(bought, intent.amount_currency, 0)} bought')
    return text + (f' ({pct_label(intent.filled_pct)})' if bought > 0 else '')


def sell_warning(intent: BuyIntent, ticker: str) -> str:
    target = Decimal(str(intent.target_amount_base))
    bought = (target * Decimal(str(intent.filled_pct or 0)) / 100).quantize(CENT)
    return (f'You are building {ticker} ({money(bought, intent.amount_currency, 0)} of '
            f'{money(target, intent.amount_currency, 0)}). Stop building first, or sell anyway.')


def _latest_rates(currencies: set, to_currency: str, on: date) -> dict:
    """{currency: units of to_currency per unit}, from cached rates only."""
    out = {}
    for currency in currencies:
        rate = _cached_rate(currency, to_currency, on)
        if rate:
            out[currency] = float(rate)
    return out


def transaction_notes(user_id: int, today: date) -> dict:
    """{company_id: {'plan': {...}, 'sell': warning}} for the add-transaction form, one per live plan.

    'plan' carries what the form needs to say, as the user types, which tranche a purchase fills and
    whether it is within plan: tranche rooms in the reporting currency, limits in today's terms and
    the limits' currency, and cached rates into that currency. The server judges again on save.
    """
    intents = live_for(user_id)
    if not intents:
        return {}
    rows = list(intents.values())
    ctx = _context(user_id, rows)
    tranches, transactions, episodes, open_eps = ctx.tranches, ctx.transactions, ctx.episodes, ctx.open_eps
    companies = {c.id: c for c in Company.query.filter(Company.id.in_(list(intents)))}
    base, tolerance = _base_currency(user_id), tolerance_pct(user_id)
    notes = {}
    for company_id, intent in intents.items():
        company = companies.get(company_id)
        ticker = company.ticker_symbol if company else ''
        txns = transactions.get(company_id, [])
        splits = [t for t in txns if t.type == 'SPLIT']
        result = pour(intent, tranches.get(intent.id, []), txns, episodes, base, tolerance, ctx.changes)
        plan_rows = []
        for tranche in tranches.get(intent.id, []):
            if tranche.status == SKIPPED:
                continue
            limit_now = buy_zones.limit_today(intent, tranche, splits)
            episode = open_eps.get(tranche.id)
            plan_rows.append({
                'seq': tranche.seq,
                'amount': float(tranche.amount_base),
                'room': float(max(Decimal(0), Decimal(str(tranche.amount_base)) - result.filled[tranche.id])),
                'limit': float(limit_now) if limit_now is not None else None,
                'limit_label': watchlist_targets.format_watch_value(intent.limit_metric, limit_now, intent.price_currency)
                if limit_now is not None else 'at market',
                'zone_since': format_day(episode.opened_at.date()) if episode is not None else None,
            })
        target = Decimal(str(intent.target_amount_base))
        currencies = {base, (company.reporting_currency or '').upper() if company else '', 'EUR', 'USD'} - {''}
        notes[company_id] = {
            'plan': {
                'ticker': ticker, 'metric': intent.limit_metric, 'currency': intent.price_currency,
                'base': base, 'tolerance_pct': float(tolerance), 'small_spill': float(SMALL_SPILL),
                'bought': float(result.bought), 'target': float(target),
                'bought_label': money(result.bought, base, 0), 'target_label': money(target, base, 0),
                'tranches': plan_rows,
                'rates': _latest_rates(currencies, intent.price_currency, today),
            },
            'sell': sell_warning(intent, ticker),
        }
    return notes


# Needs action

OLD_RESEARCH_DAYS = 365  # a buy zone on research older than this asks whether the thesis still holds


@dataclass
class ZoneAlert:
    """One "In your buy zone" item: a plan's tranches whose limits were reached and want an answer."""
    intent: BuyIntent
    company: Company
    episodes: list
    title: str
    detail: str
    need: Decimal  # still to buy in these tranches, reporting currency
    cash_short: Optional[str]  # "Cash €2,000; these tranches need €15,000." or None
    research_note: Optional[str]  # "Research from 3 Dec 2025." when old, else None
    elsewhere: Optional[str] = None  # "You bought €4,200 on 18 Dec …: was that your answer?" or None


def _bought_since(intent: BuyIntent, ctx: Context, base: str, tolerance: Decimal, episode: BuyZoneEpisode) -> tuple:
    """(money, last day, tranche seqs) of the plan's purchases that could have answered `episode`:
    dated on or after the day it opened and after the day it was last answered. Its own tranche's
    purchases close it, so these went to other tranches."""
    rows = ctx.tranches.get(intent.id, [])
    result = pour(intent, rows, ctx.transactions.get(intent.company_id, []), ctx.episodes, base, tolerance,
                  ctx.changes)
    since = episode.opened_at.date()
    answered = episode.answered_at.date() if episode.answered_at else None
    seqs = {t.id: t.seq for t in rows}
    total, last, into = Decimal(0), None, set()
    for tranche_id, parts in result.parts.items():
        for part in parts:
            day = part.txn.date
            if day >= since and (answered is None or day > answered):
                total += part.amount
                last = day if last is None else max(last, day)
                into.add(seqs[tranche_id])
    return total, last, sorted(into)


def zone_alerts(user_id: int, today: date) -> list:
    """The buy-zone items for Needs action, one per plan, oldest zone first."""
    episodes = buy_zones.alerting(user_id)
    if not episodes:
        return []
    by_intent = {}
    for episode in episodes:
        by_intent.setdefault(episode.intent_id, []).append(episode)
    intents = {i.id: i for i in BuyIntent.query.filter(BuyIntent.id.in_(list(by_intent)))}
    tranches = tranches_for(list(by_intent))
    companies = {c.id: c for c in Company.query.filter(Company.id.in_({i.company_id for i in intents.values()}))}
    project_ids = [i.research_project_id for i in intents.values() if i.research_project_id]
    projects = {p.id: p for p in ResearchProject.query.filter(ResearchProject.id.in_(project_ids))} \
        if project_ids else {}
    user = db.session.get(User, user_id)
    cash = Decimal(str(user.cash_balance)) if user is not None and user.cash_balance is not None else None
    live = [i for i in intents.values() if i.status in LIVE_STATUSES]
    ctx = _context(user_id, live) if live else None
    base_currency, tolerance = _base_currency(user_id), tolerance_pct(user_id)
    out = []
    for intent_id, group in by_intent.items():
        intent = intents.get(intent_id)
        company = companies.get(intent.company_id) if intent else None
        if intent is None or company is None or intent.status not in LIVE_STATUSES:
            continue
        rows = {t.id: t for t in tranches.get(intent_id, [])}
        group = sorted((e for e in group if e.tranche_id in rows), key=lambda e: rows[e.tranche_id].seq)
        if not group:
            continue
        base, cur, metric = intent.amount_currency, intent.price_currency, intent.limit_metric
        fmt = watchlist_targets.format_watch_value
        need = sum(max(Decimal(0), Decimal(str(rows[e.tranche_id].amount_base))
                       - Decimal(str(rows[e.tranche_id].filled_base))) for e in group)
        value = group[0].last_value if group[0].last_value is not None else group[0].value_at_open
        seqs = [rows[e.tranche_id].seq for e in group]
        if len(group) == 1:
            title = (f'Closed at {fmt(metric, value, cur)}, inside your {fmt(metric, group[0].limit_value, cur)} '
                     f'limit for tranche {seqs[0]} ({money(need, base, 0)})')
        else:
            names = ', '.join(str(n) for n in seqs[:-1]) + f' and {seqs[-1]}'
            title = f'Closed at {fmt(metric, value, cur)}: {money(need, base, 0)} across tranches {names}'
        lowest = min(Decimal(str(e.best_value)) for e in group)
        opened = min(e.opened_at for e in group).date()
        parts = [f'In the zone since {format_day(opened)}', f'lowest close {fmt(metric, lowest, cur)}']
        cash_short = None
        if cash is not None:
            if cash >= need:
                parts.append(f'cash {money(cash, base, 0)}')
            else:
                cash_short = (f'Cash {money(cash, base, 0)}; '
                              f'{"this tranche needs" if len(group) == 1 else "these tranches need"} '
                              f'{money(need, base, 0)}.')
        if any(e.response == 'ignored' for e in group):
            parts.append('no answer for two weeks')
        project = projects.get(intent.research_project_id)
        research_note = None
        if project is not None and project.decision_date is not None:
            seen = max(project.decision_date, intent.last_reviewed_at or project.decision_date)
            if (today - seen.date()).days > OLD_RESEARCH_DAYS:
                research_note = f'Research from {format_day(project.decision_date.date())}.'
        elsewhere = None
        earliest = min(group, key=lambda e: (e.opened_at, e.id))
        bought, last, into = _bought_since(intent, ctx, base_currency, tolerance, earliest)
        if bought > 0:
            where = (f'tranche {into[0]}' if len(into) == 1
                     else 'tranches ' + ', '.join(str(n) for n in into[:-1]) + f' and {into[-1]}')
            elsewhere = (f'Since the price got here you bought {money(bought, base, 0)} for this plan, last on '
                         f'{format_day(last)}. Tranches fill in order, so it went to {where}, not '
                         f'{"this one" if len(group) == 1 else "these"}. Was that your answer to this buy zone?')
        out.append(ZoneAlert(intent, company, group, title, ' · '.join(parts), need, cash_short, research_note,
                             elsewhere))
    out.sort(key=lambda a: min(e.opened_at for e in a.episodes))
    return out


def review_due(user_id: int, today: date) -> list:
    """Live plans whose review date has come, oldest decision first."""
    return (BuyIntent.query.filter(BuyIntent.user_id == user_id, BuyIntent.status.in_(LIVE_STATUSES),
                                   BuyIntent.review_on <= today)
            .order_by(BuyIntent.decided_on, BuyIntent.id).all())


def overshoots(user_id: int, now: datetime) -> list:
    """(intent, extra, bought) for plans bought beyond their target and not answered yet."""
    cutoff = naive_utc(now) - timedelta(days=REOPEN_DAYS)
    rows = (BuyIntent.query.filter(BuyIntent.user_id == user_id,
                                   db.or_(BuyIntent.status.in_(LIVE_STATUSES),
                                          db.and_(BuyIntent.status == FILLED, BuyIntent.closed_at >= cutoff,
                                                  BuyIntent.close_entry_id.is_(None))))
            .order_by(BuyIntent.id).all())
    out = []
    for intent in rows:
        info = overshoot(intent)
        if info is not None:
            out.append((intent, info[0], info[1]))
    return out


def next_limit_text(view: BuildingUp) -> str:
    """'next limit €22.50, now 4.0% above' for the review item, or '' with no limit waiting."""
    for row in view.tranches:
        if row.limit_today is not None and row.status not in (T_FILLED, SKIPPED):
            text = f'next limit {row.limit_label}'
            return f'{text}, {row.detail}' if row.detail.startswith('now ') else text
    return ''


def watchlist_cells(user_id: int, company_ids, today: date) -> dict:
    """{company_id: {'buy_plan_state', 'buy_plan_text', 'buy_plan_amount'}} for the watchlist's Buy plan column."""
    views = views_for(user_id, company_ids, today)
    out = {}
    for company_id, view in views.items():
        zone = next((t for t in view.tranches if t.pill_kind == 'zone'), None)
        waiting = next((t for t in view.tranches if t.limit_today is not None
                        and t.status not in (T_FILLED, SKIPPED)), None)
        if zone is not None:
            state, text = 'zone', f'{zone.amount_label} at up to {zone.limit_label}'
        elif waiting is not None:
            above = f' · {waiting.detail.replace("now ", "")}' if waiting.detail.startswith('now ') else ''
            label = waiting.limit_label if view.metric == 'price' else f'cap {waiting.limit_label}' \
                if view.metric == 'market_cap' else f'EV {waiting.limit_label}'
            state, text = 'waiting', f'Waiting for {label}{above} · {waiting.amount_label}'
        else:
            state, text = 'market', f'{view.to_invest_label} to invest at market'
        amount = next((t for t in view.tranches if t.status not in (T_FILLED, SKIPPED)), None)
        out[company_id] = {'buy_plan_state': state, 'buy_plan_text': text,
                           'buy_plan_amount': float(view.target - view.bought) if amount else None,
                           'buy_plan_project_id': view.research_project_id}
    return out


# Forms

def sizing_context(user_id: int, company_id: int, today: date, dom_id: str, price_url: Optional[str] = None,
                   preset: Optional[list] = None) -> dict:
    """What the sizing step needs: currencies, today's price, the portfolio's value and starting rows."""
    company = _company(user_id, company_id)
    position = PortfolioPosition.query.filter_by(user_id=user_id, company_id=company.id).first()
    currency = limit_currency(company, position)
    base = _base_currency(user_id)
    price = None
    if position is not None and position.current_price is not None and (position.currency or '').upper() == currency:
        price = float(position.current_price)
    total = portfolio_value(user_id)
    held = held_value(user_id, company.id, today)
    return {
        'dom_id': dom_id, 'company_id': company.id, 'ticker': company.ticker_symbol or company.name,
        'base': base, 'base_symbol': CurrencyService.get_currency_symbol(base),
        'currency': currency, 'currency_symbol': CurrencyService.get_currency_symbol(currency),
        'price': price, 'price_url': price_url, 'portfolio_value': float(total),
        'portfolio_label': money(total, base, 0), 'held': None if held is None else float(held),
        'cash': float(max(_cash(user_id), Decimal(0))), 'available': float(_available(user_id, company.id, today)),
        'today': today.isoformat(),
        'review_on': (today + timedelta(days=REVIEW_DAYS)).isoformat(), 'review_days': REVIEW_DAYS,
        'rows': preset or [{'amount': '', 'limit': ''}], 'max_tranches': MAX_TRANCHES,
        'reasons': [(k, REASON_LABELS[k]) for k in REASON_KINDS if k != 'research_invest'],
    }


def limit_input(value: Optional[Decimal], metric: str) -> str:
    """A limit as the Edit plan form shows it: 4 decimals at most, trailing zeros dropped, at least 2 for prices."""
    if value is None:
        return ''
    text = f'{Decimal(str(value)).quantize(Decimal("0.0001")):f}'.rstrip('0').rstrip('.')
    if metric == 'price':
        whole, _, decimals = text.partition('.')
        text = f'{whole}.{decimals.ljust(2, "0")}'
    return text


def edit_context(user_id: int, intent: BuyIntent, today: date) -> dict:
    """The Edit plan form: every tranche, filled ones read-only, limits in today's terms."""
    splits = transactions_for(user_id, [intent.company_id], ('SPLIT',)).get(intent.company_id, [])
    rows = []
    for tranche in tranches_for([intent.id])[intent.id]:
        limit_now = buy_zones.limit_today(intent, tranche, splits)
        filled = Decimal(str(tranche.filled_base))
        rows.append({
            'id': tranche.id, 'seq': tranche.seq, 'amount': f'{Decimal(str(tranche.amount_base)):.2f}',
            'limit': limit_input(limit_now, intent.limit_metric),
            'filled': float(filled), 'filled_label': money(filled, intent.amount_currency, 0),
            'locked': tranche.status in (T_FILLED, SKIPPED), 'skipped': tranche.status == SKIPPED,
            'min_amount': float(filled),
        })
    return {
        'intent_id': intent.id, 'metric': intent.limit_metric, 'metric_column': METRIC_COLUMN.get(intent.limit_metric),
        'base_symbol': CurrencyService.get_currency_symbol(intent.amount_currency),
        'currency_symbol': CurrencyService.get_currency_symbol(intent.price_currency),
        'rows': rows, 'max_tranches': MAX_TRANCHES,
    }


# Research

def _has_plan(data: dict) -> bool:
    return bool(parse_text(data.get('target')) or parse_text(data.get('target_pct')))


def on_research_decision(project, previous_decision: Optional[str], data: dict, now: datetime,
                         can_create: bool = True) -> Optional[BuyIntent]:
    """Keep the company's buy plan in step with a research decision.

    invest with a sizing step: a plan (replacing a waiting plan from this project). watchlist with a
    target and an amount: one tranche of that amount at the target.
    - pass closes any live buy plan for the company, Decide to add plans included: research results
      come first. The user can decide to add again later;
    - watchlist with the amount field left empty, or moved to the watchlist from another decision
      by a form without an amount field (the summary page), closes the plan this project made while
      nothing is bought. Once part bought it stays live with its own limits: Stop here or Cancel
      plan ends it;
    - re-saving watchlist without an amount field leaves it as it is, following the target.
    Apart from a pass, a plan from elsewhere (Decide to add, another project) is never replaced or
    closed by research: Edit plan changes it. can_create: False for users without buy plans
    (portfolio_intelligence); only closing happens.
    """
    if not project.company_id:
        return None
    data = data if isinstance(data, dict) else {}
    if not can_create:
        data = {}
    live = live_any(project.user_id, [project.company_id]).get(project.company_id)
    live_buy = live if live is not None and live.side == BUY else None
    from_here = live_buy is not None and live_buy.research_project_id == project.id
    decision = project.decision

    def close_if_waiting(note: str) -> None:
        if from_here and not live_buy.filled_pct:
            close_for_research(live_buy, CANCELLED, note, now)

    if decision == 'pass':
        if live_buy is not None:
            close_for_research(live_buy, CANCELLED, project.decision_notes or 'Research decided pass', now)
        return None
    if decision == 'invest':
        if not _has_plan(data):
            return None
        if live is not None and live.side == SELL:
            raise IntentError(SELL_PENDING_MESSAGE)
        if live_buy is not None and not from_here:
            raise IntentError(ALREADY_LIVE_MESSAGE)
        if from_here and live_buy.filled_pct:
            raise IntentError('This plan is part bought already. Change it with Edit plan.')
        return create(project.user_id, project.company_id, dict(data, reason_note=data.get('reason_note')),
                      now, project=project, replace=from_here)
    if decision == 'watchlist':
        if 'watch_amount' not in data:
            # No amount field in this form: the plan stays, following the target if it moved
            if previous_decision == 'watchlist':
                on_watch_target_changed(project, now)
            else:
                close_if_waiting('Research moved to the watchlist without a buy amount')
            return live_buy if from_here and live_buy.status in LIVE_STATUSES else None
        amount = parse_money(data.get('watch_amount'), 'amount to buy', places=2)
        if amount is None or project.watch_target_value is None or not project.watch_target_metric:
            close_if_waiting('Research moved to the watchlist without a buy amount')
            return None  # no plan saved by this form (the route says 'Buy plan saved' otherwise)
        if live is not None and live.side == SELL:
            raise IntentError(SELL_PENDING_MESSAGE)
        if live_buy is not None and not from_here:
            raise IntentError(ALREADY_LIVE_MESSAGE)
        if from_here and live_buy.filled_pct:
            on_watch_target_changed(project, now)  # part bought: only a waiting one-tranche plan follows
            return live_buy
        plan = {
            'target': str(amount), 'limit_metric': project.watch_target_metric,
            'limit_currency': project.watch_target_currency,
            'tranches': [{'amount': str(amount), 'limit': str(project.watch_target_value)}],
            'review_on': data.get('review_on'),
        }
        if from_here:
            rows = [t for t in tranches_for([live_buy.id])[live_buy.id] if t.status != SKIPPED]
            if (len(rows) == 1 and Decimal(str(rows[0].amount_base)) == amount
                    and rows[0].limit_value is not None
                    and Decimal(str(rows[0].limit_value)) == Decimal(str(project.watch_target_value))
                    and live_buy.limit_metric == project.watch_target_metric):
                return live_buy  # re-saved unchanged
        return create(project.user_id, project.company_id, plan, now, project=project, replace=from_here)
    return None


def last_for_project(user_id: int, project_id: int) -> Optional[BuyIntent]:
    """The newest buy plan a research project made, any status."""
    return (BuyIntent.query.filter_by(user_id=user_id, research_project_id=project_id)
            .order_by(BuyIntent.id.desc()).first())


def closed_note(intent: BuyIntent) -> str:
    """The summary page's line above the sizing step when this research's plan has ended.

    The sizing step is offered again: Decide to add exists only for held companies, so for one not
    held this is the only way to a new plan. It stays optional, so saving the decision again with
    the target left empty starts nothing.
    """
    how = {FILLED: 'was bought in full', CANCELLED: 'was cancelled', SUPERSEDED: 'was replaced',
           VOID: 'was voided'}.get(intent.status, 'has ended')
    day = format_day(intent.closed_at.date()) if intent.closed_at else format_day(intent.decided_on)
    return (f'The buy plan from this research {how} on {day}. Enter a target below to start a new one; '
            'leave it empty and saving the decision starts nothing.')


def on_research_closed(project, note: str, now: datetime) -> None:
    """The project was marked too hard, removed from the watchlist or reopened: its plan closes."""
    if not project.company_id:
        return
    live = live_for(project.user_id, [project.company_id]).get(project.company_id)
    if live is not None and live.research_project_id == project.id:
        close_for_research(live, CANCELLED, note, now)


def on_watch_target_changed(project, now: datetime) -> None:
    """The watchlist target moved: a waiting one-tranche plan made from it follows; removed, it closes."""
    if not project.company_id:
        return
    live = live_for(project.user_id, [project.company_id]).get(project.company_id)
    if live is None or live.research_project_id != project.id:
        return
    if project.watch_target_value is None or project.watch_target_metric != live.limit_metric:
        close_for_research(live, CANCELLED, 'The watchlist target it waited for was removed or changed', now)
        return
    rows = [t for t in tranches_for([live.id])[live.id] if t.status != SKIPPED]
    if len(rows) != 1 or Decimal(str(rows[0].filled_base)) > 0 or rows[0].limit_value is None:
        return
    tranche = rows[0]
    new = Decimal(str(project.watch_target_value))
    if live.limit_metric == 'price':
        splits = transactions_for(live.user_id, [live.company_id], ('SPLIT',)).get(live.company_id, [])
        new = (new * split_factor_between(splits, live.decided_on)).quantize(Decimal('0.0001'))
    old = Decimal(str(tranche.limit_value))
    if new != old:
        _log(live, tranche, 'limit', old, new, 'Watchlist target changed', now)
        tranche.limit_value = new
        buy_zones.close_for_tranche(tranche.id, 'tranche_changed', now)
        db.session.flush()


class BuySide(IntentSide):
    side = 'buy'
    review_days = REVIEW_DAYS

    def resolve(self, user_id: int, now: datetime) -> bool:
        return resolve(user_id, now)

    def company_summary(self, user_id: int, company_id: int) -> Optional[str]:
        return company_summary(user_id, company_id)

    def replaced(self, intent: TradeIntent, now: datetime, note: str) -> None:
        _close_replaced(intent, now, note)


SIDE = register(BuySide())
