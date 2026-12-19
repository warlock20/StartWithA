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

# app/models/buy_intent.py

from sqlalchemy import text

from app import db
from app.models.research import WATCH_TARGET_METRICS
from app.models.trade_intent import (BUY, CANCELLED, FILLED, LIVE_STATUSES, OPEN, PARTIAL, STATUSES, SUPERSEDED,
                                     VOID, TradeIntent)
from app.utils.time_utils import now_utc

__all__ = ['BuyIntent', 'IntentTranche', 'IntentTrancheChange', 'BuyZoneEpisode', 'OPEN', 'PARTIAL', 'FILLED',
           'CANCELLED', 'SUPERSEDED', 'VOID', 'STATUSES', 'LIVE_STATUSES', 'REASON_KINDS', 'REASON_LABELS',
           'REVIEW_DAYS', 'LIMIT_METRICS', 'MAX_TRANCHES', 'TRANCHE_STATUSES', 'ZONE_RESPONSES']

REASON_KINDS = ('research_invest', 'add_on_price', 'add_on_evidence', 'rebalance', 'other')
REASON_LABELS = {
    'research_invest': 'Research decided invest',
    'add_on_price': 'Adding on price: it got cheaper and the thesis holds',
    'add_on_evidence': 'Adding on evidence: a checkpoint was met or a quarter confirmed the thesis',
    'rebalance': 'Rebalancing back to a target weight',
    'other': 'Other',
}
# Days until a plan is looked at again, unless the user picks another date. Longer than the sell
# side's 14: a plan waiting for its price usually waits longer.
REVIEW_DAYS = 90
LIMIT_METRICS = WATCH_TARGET_METRICS  # price, market_cap, enterprise_value
MAX_TRANCHES = 6

WAITING, IN_ZONE, T_PARTIAL, T_FILLED, SKIPPED = 'waiting', 'in_zone', 'partial', 'filled', 'skipped'
TRANCHE_STATUSES = (WAITING, IN_ZONE, T_PARTIAL, T_FILLED, SKIPPED)

PENDING, BOUGHT, NOT_NOW, IGNORED, RAN_AWAY = 'pending', 'bought', 'not_now', 'ignored', 'ran_away'
ZONE_RESPONSES = (PENDING, BOUGHT, NOT_NOW, IGNORED, RAN_AWAY)


class BuyIntent(TradeIntent):
    """A plan to build a position in tranches: the buy side of TradeIntent.

    target_amount_base is the money to put in from the decision on, in amount_currency (the
    user's reporting currency at the decision). The tranches (IntentTranche) split it, each
    with a maximum in limit_metric; filled_pct = money bought ÷ target × 100. limit_price stays
    null: the limits live on the tranches. price_currency is the currency of the limits (the
    stock's trading currency). Queries on BuyIntent see buy rows only.
    """
    __mapper_args__ = {'polymorphic_identity': BUY}


class IntentTranche(db.Model):
    """One tranche of a buy plan: an amount and a maximum, filled in seq order by BUYs.

    limit_value is in the intent's limit_metric, split-adjusted to the decision day; null means
    at market. filled_base and within_plan_base are cached by intents.buy.resolve.
    """
    __tablename__ = 'intent_tranche'

    id = db.Column(db.Integer, primary_key=True)
    intent_id = db.Column(db.Integer, db.ForeignKey('trade_intent.id', ondelete='CASCADE'), nullable=False)
    seq = db.Column(db.SmallInteger, nullable=False)
    amount_base = db.Column(db.Numeric(14, 2), nullable=False)
    limit_value = db.Column(db.Numeric(24, 4), nullable=True)
    filled_base = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    within_plan_base = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    status = db.Column(db.String(12), nullable=False, default=WAITING)  # TRANCHE_STATUSES
    filled_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)
    updated_at = db.Column(db.DateTime, default=now_utc, onupdate=now_utc)

    __table_args__ = (
        db.UniqueConstraint('intent_id', 'seq', name='uq_intent_tranche_seq'),
        db.CheckConstraint('amount_base > 0', name='ck_intent_tranche_amount'),
    )

    def __repr__(self):
        return f'<IntentTranche {self.intent_id}#{self.seq} {self.status}>'


class IntentTrancheChange(db.Model):
    """One edit of a tranche that was not filled yet: the plan's history.

    field: amount, limit, skipped or added. A limit row with new_value > old_value is a raised limit.
    """
    __tablename__ = 'intent_tranche_change'

    id = db.Column(db.Integer, primary_key=True)
    intent_id = db.Column(db.Integer, db.ForeignKey('trade_intent.id', ondelete='CASCADE'), nullable=False)
    tranche_id = db.Column(db.Integer, db.ForeignKey('intent_tranche.id', ondelete='CASCADE'), nullable=False)
    changed_at = db.Column(db.DateTime, nullable=False, default=now_utc)
    field = db.Column(db.String(10), nullable=False)
    old_value = db.Column(db.Numeric(24, 4), nullable=True)
    new_value = db.Column(db.Numeric(24, 4), nullable=True)
    note = db.Column(db.Text, nullable=True)

    __table_args__ = (db.Index('ix_intent_tranche_change_intent', 'intent_id', 'changed_at'),)


class BuyZoneEpisode(db.Model):
    """One stretch of closes at or below a tranche's limit, like ExitRuleTrigger for exit rules.

    The response records what the user did: bought, not_now (with a journal entry), ignored after
    the grace days, or ran_away (the close rose clear of the limit while still pending). Bought on
    an open episode means the user confirmed that a purchase into another tranche was the answer.
    best_value is the lowest close seen while open, so a missed pitch shows how low it went.
    """
    __tablename__ = 'buy_zone_episode'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='CASCADE'), nullable=False)
    intent_id = db.Column(db.Integer, db.ForeignKey('trade_intent.id', ondelete='CASCADE'), nullable=False)
    tranche_id = db.Column(db.Integer, db.ForeignKey('intent_tranche.id', ondelete='CASCADE'), nullable=False)
    opened_at = db.Column(db.DateTime, nullable=False, default=now_utc)
    limit_value = db.Column(db.Numeric(24, 4), nullable=False)
    value_at_open = db.Column(db.Numeric(24, 4), nullable=False)
    best_value = db.Column(db.Numeric(24, 4), nullable=False)
    last_value = db.Column(db.Numeric(24, 4), nullable=True)
    response = db.Column(db.String(10), nullable=False, default=PENDING)  # ZONE_RESPONSES
    responded_at = db.Column(db.DateTime, nullable=True)
    not_now_value = db.Column(db.Numeric(24, 4), nullable=True)  # the close the user said no at
    not_now_entry_id = db.Column(db.Integer, db.ForeignKey('journal_entry.id', ondelete='SET NULL'), nullable=True)
    # "Yes, that was my answer": a purchase for the plan that went to another tranche answered the zone
    answered_value = db.Column(db.Numeric(24, 4), nullable=True)  # the close it was confirmed at
    answered_at = db.Column(db.DateTime, nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)
    close_reason = db.Column(db.String(20), nullable=True)  # bought, left_zone, intent_closed, tranche_changed
    created_at = db.Column(db.DateTime, default=now_utc)

    __table_args__ = (
        db.Index('uq_buy_zone_episode_open_tranche', 'tranche_id', unique=True,
                 postgresql_where=text('closed_at IS NULL')),
        db.Index('ix_buy_zone_episode_user_closed', 'user_id', 'closed_at'),
    )

    def __repr__(self):
        return f'<BuyZoneEpisode tranche={self.tranche_id} {self.response}>'
