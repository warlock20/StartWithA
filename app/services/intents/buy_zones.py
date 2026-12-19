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

"""Buy-zone episodes: what the user did when the price reached a tranche's limit.

The nightly watchlist check (watchlist_targets.check_all_targets) fetches each ticker once and
hands the fetch to apply_fetch for every live buy intent of that ticker. A close at or below a
tranche's limit opens an episode; resolve() records a purchase (bought) and the grace period
(ignored); not_now() records the user's no. An episode closes when the close rises clear of the
limit (ran_away while still pending), on a purchase into its own tranche, or when the plan
changes. A purchase for the plan that lands in another tranche does not answer it by itself:
tranches fill in order, so the alert asks whether that purchase was the answer, and answer()
records the yes (bought, still open, asked again REASK_PCT lower).

Uses the models and intents.core only, so intents.buy can import it. Nothing here commits.
"""

from decimal import Decimal
from typing import Optional

from app import db
from app.models import BuyIntent, BuyZoneEpisode, Company, IntentTranche, Transaction
from app.models.buy_intent import (BOUGHT, IGNORED, IN_ZONE, NOT_NOW, PENDING, RAN_AWAY, SKIPPED, T_FILLED,
                                   T_PARTIAL, WAITING)
from app.models.trade_intent import LIVE_STATUSES
from app.services.intents.core import (IntentError, format_day, journal, money, parse_text, split_factor_between,
                                       transactions_for)
from app.utils.time_utils import datetime, naive_utc, timedelta

GRACE_DAYS = 14  # pending this long: ignored, as in exit watch
RAN_AWAY_PCT = Decimal('2')  # a close this far above the limit while pending: the price ran away
REASK_PCT = Decimal('5')  # after Not now, ask again when the close falls this far below the close said no at
ZONE_TRANCHE_STATUSES = (WAITING, IN_ZONE, T_PARTIAL)
ALERTING = (PENDING, IGNORED)

NOT_FOUND_MESSAGE = 'This buy-zone alert is not open any more.'


def limit_today(intent: BuyIntent, tranche: IntentTranche, splits: list) -> Optional[Decimal]:
    """A tranche's limit in today's terms: split-adjusted for price limits; None at market."""
    if tranche.limit_value is None:
        return None
    limit = Decimal(str(tranche.limit_value))
    if intent.limit_metric == 'price':
        limit = limit / split_factor_between(splits, intent.decided_on)
    return limit


def open_episodes(intent_ids) -> dict:
    """Open episodes by tranche id."""
    intent_ids = list(intent_ids or [])
    if not intent_ids:
        return {}
    rows = BuyZoneEpisode.query.filter(BuyZoneEpisode.intent_id.in_(intent_ids),
                                       BuyZoneEpisode.closed_at.is_(None)).all()
    return {row.tranche_id: row for row in rows}


def episodes_by_tranche(intent_ids) -> dict:
    """All episodes by tranche id, oldest first (within plan for market cap and EV limits)."""
    intent_ids = list(intent_ids or [])
    out = {}
    if not intent_ids:
        return out
    for row in (BuyZoneEpisode.query.filter(BuyZoneEpisode.intent_id.in_(intent_ids))
                .order_by(BuyZoneEpisode.opened_at, BuyZoneEpisode.id)):
        out.setdefault(row.tranche_id, []).append(row)
    return out


def _close(episode: BuyZoneEpisode, reason: str, now: datetime) -> None:
    episode.closed_at = naive_utc(now)
    episode.close_reason = reason


def close_for_tranche(tranche_id: int, reason: str, now: datetime) -> None:
    for episode in BuyZoneEpisode.query.filter_by(tranche_id=tranche_id, closed_at=None):
        _close(episode, reason, now)


def close_for_intent(intent_id: int, reason: str, now: datetime) -> None:
    for episode in BuyZoneEpisode.query.filter_by(intent_id=intent_id, closed_at=None):
        _close(episode, reason, now)


# Nightly check

def live_by_ticker() -> dict:
    """{ticker: [live buy intents with at least one tranche limit]}, for the nightly check."""
    rows = (BuyIntent.query.join(Company, BuyIntent.company_id == Company.id)
            .filter(BuyIntent.status.in_(LIVE_STATUSES), Company.ticker_symbol.isnot(None),
                    Company.ticker_symbol != '')
            .all())
    with_limits = {t.intent_id for t in IntentTranche.query.filter(
        IntentTranche.intent_id.in_([r.id for r in rows] or [0]), IntentTranche.limit_value.isnot(None))}
    out = {}
    for intent in rows:
        if intent.id in with_limits:
            ticker = db.session.get(Company, intent.company_id).ticker_symbol
            out.setdefault(ticker, []).append(intent)
    return out


def apply_fetch(intent: BuyIntent, metrics: Optional[dict], now: datetime) -> str:
    """Apply one ticker's fetch to one live intent. Returns 'opened', 'checked' or 'skipped'."""
    db.session.refresh(intent)
    if intent.status not in LIVE_STATUSES:
        return 'skipped'
    raw = metrics.get(intent.limit_metric) if metrics else None
    if raw is None or (metrics.get('currency') or '').upper() != (intent.price_currency or '').upper():
        return 'skipped'
    value = Decimal(str(raw))
    when = naive_utc(now)
    intent.last_value = value
    intent.last_checked_at = when
    splits = transactions_for(intent.user_id, [intent.company_id], ('SPLIT',)).get(intent.company_id, [])
    episodes = open_episodes([intent.id])
    opened = False
    for tranche in IntentTranche.query.filter_by(intent_id=intent.id).order_by(IntentTranche.seq):
        limit = limit_today(intent, tranche, splits)
        if limit is None or tranche.status not in ZONE_TRANCHE_STATUSES:
            continue
        episode = episodes.get(tranche.id)
        if value <= limit:
            if episode is None:
                new = BuyZoneEpisode(
                    user_id=intent.user_id, company_id=intent.company_id, intent_id=intent.id,
                    tranche_id=tranche.id, opened_at=when, limit_value=limit, value_at_open=value,
                    best_value=value, last_value=value, response=PENDING)
                _carry_not_now(new, tranche.id, value, when)
                db.session.add(new)
                if tranche.status == WAITING:
                    tranche.status = IN_ZONE
                opened = True
                continue
            episode.last_value = value
            episode.best_value = min(Decimal(str(episode.best_value)), value)
            if (episode.response == NOT_NOW and episode.not_now_value is not None
                    and value < Decimal(str(episode.not_now_value)) * (1 - REASK_PCT / 100)):
                # Asked again: the old no no longer stands (its journal entry keeps it), so an answer
                # given now, a purchase included, is never overruled by it in a later episode
                episode.response = PENDING
                episode.responded_at = None
                episode.not_now_value = None
            elif (episode.response == BOUGHT and episode.answered_value is not None
                    and value < Decimal(str(episode.answered_value)) * (1 - REASK_PCT / 100)):
                # A purchase elsewhere was the answer at a higher close; the tranche is still to buy
                episode.response = PENDING
                episode.responded_at = None
        elif episode is not None:
            episode.last_value = value
            if value > limit * (1 + RAN_AWAY_PCT / 100):
                if episode.response in ALERTING:
                    episode.response = RAN_AWAY
                    episode.responded_at = when
                _close(episode, 'left_zone', now)
                if tranche.status == IN_ZONE:
                    tranche.status = WAITING
    db.session.flush()
    return 'opened' if opened else 'checked'


def _carry_not_now(new: BuyZoneEpisode, tranche_id: int, value: Decimal, when: datetime) -> None:
    """A Not now still holds in a new episode after a part purchase closed the last one: asked again
    only REASK_PCT below the close it was said at, as within one episode."""
    last = (BuyZoneEpisode.query.filter(BuyZoneEpisode.tranche_id == tranche_id,
                                        BuyZoneEpisode.closed_at.isnot(None))
            .order_by(BuyZoneEpisode.closed_at.desc(), BuyZoneEpisode.id.desc()).first())
    if (last is None or last.close_reason != 'bought' or last.not_now_value is None
            or value < Decimal(str(last.not_now_value)) * (1 - REASK_PCT / 100)):
        return
    new.response = NOT_NOW
    new.responded_at = when
    new.not_now_value = last.not_now_value
    new.not_now_entry_id = last.not_now_entry_id


# Resolve

def resolve(user_id: int, now: datetime, bought_on: dict) -> bool:
    """Bought and ignored, from the purchases and the clock; closes episodes of closed plans.

    bought_on: {tranche id: dates of the purchases poured into that tranche} (from
    intents.buy.resolve). A purchase into the episode's own tranche on or after the day it opened
    answers and closes it, whatever the response. The next close in the zone opens a new episode
    for what is left of the tranche (a Not now carries over, see _carry_not_now).

    A purchase into another tranche answers nothing here: the user says whether it was the answer
    (intents.buy.zone_alerts asks, answer() records it), and after Not now it keeps the user's no.
    """
    episodes = BuyZoneEpisode.query.filter(BuyZoneEpisode.user_id == user_id,
                                           BuyZoneEpisode.closed_at.is_(None)).all()
    if not episodes:
        return False
    intents = {i.id: i for i in BuyIntent.query.filter(BuyIntent.id.in_({e.intent_id for e in episodes}))}
    tranches = {t.id: t for t in IntentTranche.query.filter(IntentTranche.id.in_({e.tranche_id for e in episodes}))}
    when = naive_utc(now)
    changed = False
    for episode in episodes:
        intent = intents.get(episode.intent_id)
        tranche = tranches.get(episode.tranche_id)
        opened_on = episode.opened_at.date()
        into_tranche = intent is not None and any(day >= opened_on for day in bought_on.get(episode.tranche_id, []))
        if into_tranche:
            if episode.response != BOUGHT:
                episode.response = BOUGHT
                episode.responded_at = when
            _close(episode, 'bought', now)
            changed = True
        elif intent is None or intent.status not in LIVE_STATUSES:
            _close(episode, 'intent_closed', now)
            changed = True
        elif tranche is None or tranche.status in (SKIPPED, T_FILLED):
            _close(episode, 'tranche_changed', now)
            changed = True
        elif episode.response == PENDING and when - episode.opened_at >= timedelta(days=GRACE_DAYS):
            episode.response = IGNORED
            episode.responded_at = when
            changed = True
    if changed:
        db.session.flush()
    return changed


def alerting(user_id: int) -> list:
    """Open episodes waiting for an answer (pending or ignored), oldest first."""
    return (BuyZoneEpisode.query
            .filter(BuyZoneEpisode.user_id == user_id, BuyZoneEpisode.closed_at.is_(None),
                    BuyZoneEpisode.response.in_(ALERTING))
            .order_by(BuyZoneEpisode.opened_at, BuyZoneEpisode.id).all())


def not_now(user_id: int, episode_id: int, reason, now: datetime) -> BuyZoneEpisode:
    """The user's no: a required reason, saved as a journal entry. Asked again 5% lower."""
    episode = db.session.get(BuyZoneEpisode, episode_id) if episode_id else None
    if episode is None or episode.user_id != user_id:
        raise LookupError('buy zone episode')
    if episode.closed_at is not None or episode.response not in ALERTING:
        raise IntentError(NOT_FOUND_MESSAGE)
    reason = parse_text(reason)
    if not reason:
        raise IntentError('Say why you are not buying now.')
    company = db.session.get(Company, episode.company_id)
    intent = db.session.get(BuyIntent, episode.intent_id)
    value = episode.last_value if episode.last_value is not None else episode.value_at_open
    entry = journal(user_id, episode.company_id,
                    f'Not buying {company.ticker_symbol} now at {money(value, intent.price_currency if intent else None)}',
                    reason, 'buy_intent')
    episode.response = NOT_NOW
    episode.responded_at = naive_utc(now)
    episode.not_now_value = value
    episode.not_now_entry_id = entry.id
    return episode


def answer(episode: BuyZoneEpisode, now: datetime) -> None:
    """Yes, a purchase for the plan that went to another tranche was the answer to this zone: bought,
    still open until its tranche gets a purchase or the price leaves, asked again REASK_PCT lower."""
    when = naive_utc(now)
    episode.response = BOUGHT
    episode.responded_at = when
    episode.answered_value = episode.last_value if episode.last_value is not None else episode.value_at_open
    episode.answered_at = when


def zone_since_label(episode: BuyZoneEpisode) -> str:
    return f'In the zone since {format_day(episode.opened_at.date())}'
