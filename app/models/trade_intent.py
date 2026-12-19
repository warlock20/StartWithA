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

# app/models/trade_intent.py

from sqlalchemy import text

from app import db
from app.utils.time_utils import now_utc

BUY, SELL = 'buy', 'sell'
SIDES = (BUY, SELL)

# Live intents can still trade; closed ones are history.
OPEN, PARTIAL = 'open', 'partial'
FILLED, CANCELLED, SUPERSEDED, VOID = 'filled', 'cancelled', 'superseded', 'void'
STATUSES = (OPEN, PARTIAL, FILLED, CANCELLED, SUPERSEDED, VOID)
LIVE_STATUSES = (OPEN, PARTIAL)


class TradeIntent(db.Model):
    """A decision to trade a company that has not been carried out yet, or not in full.

    One table for both sides (single-table inheritance on `side`): SellIntent is
    the sell side, BuyIntent the buy side (building a position in tranches). At
    most one live (open or partial) intent per user and company, whatever the
    side: you cannot be buying and selling the same company at once.

    Trades are matched by date (transactions on or after decided_on), not by a
    key on Transaction. filled_pct caches how far the intent has got, 0 to 100;
    each side defines what it measures. Columns only one side uses are nullable
    and guarded by that side's check constraints. Datetimes are naive UTC. No
    relationships: the database cascades deletes.
    """
    __tablename__ = 'trade_intent'

    id = db.Column(db.Integer, primary_key=True)
    side = db.Column(db.String(4), nullable=False)  # SIDES
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='CASCADE'), nullable=False)
    decided_on = db.Column(db.Date, nullable=False)
    shares_at_decision = db.Column(db.Integer, nullable=False)
    reason_kind = db.Column(db.String(20), nullable=False)  # the side's REASON_KINDS
    reason_note = db.Column(db.Text, nullable=True)
    # What stopped the trade (the side's BLOCKER_LABELS). No longer asked; older decisions keep theirs.
    blocker = db.Column(db.String(20), nullable=True)
    blocker_note = db.Column(db.Text, nullable=True)
    decided_price = db.Column(db.Numeric(14, 4), nullable=True)
    price_currency = db.Column(db.String(3), nullable=True)
    limit_price = db.Column(db.Numeric(14, 4), nullable=True)
    review_on = db.Column(db.Date, nullable=False)
    last_reviewed_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(12), nullable=False, default=OPEN)  # STATUSES
    filled_pct = db.Column(db.Float, nullable=False, default=0.0)
    supersedes_id = db.Column(db.Integer, db.ForeignKey('trade_intent.id', ondelete='SET NULL'), nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)
    close_note = db.Column(db.Text, nullable=True)
    close_entry_id = db.Column(db.Integer, db.ForeignKey('journal_entry.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)
    updated_at = db.Column(db.DateTime, default=now_utc, onupdate=now_utc)

    # Sell side
    full_exit = db.Column(db.Boolean, nullable=True)
    target_pct = db.Column(db.Numeric(5, 2), nullable=True)
    exit_rule_trigger_id = db.Column(db.Integer, db.ForeignKey('exit_rule_trigger.id', ondelete='SET NULL'),
                                     nullable=True)
    checkpoint_id = db.Column(db.Integer, db.ForeignKey('destination_checkpoint.id', ondelete='SET NULL'),
                              nullable=True)

    # Buy side
    target_amount_base = db.Column(db.Numeric(14, 2), nullable=True)
    amount_currency = db.Column(db.String(3), nullable=True)
    limit_metric = db.Column(db.String(20), nullable=True)  # LIMIT_METRICS
    research_project_id = db.Column(db.Integer, db.ForeignKey('research_project.id', ondelete='SET NULL'),
                                    nullable=True)
    # The last close of limit_metric the nightly check saw, in price_currency (limits' currency)
    last_value = db.Column(db.Numeric(24, 4), nullable=True)
    last_checked_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.Index('uq_trade_intent_live_company', 'user_id', 'company_id', unique=True,
                 postgresql_where=text("status IN ('open', 'partial')")),
        db.Index('ix_trade_intent_user_side_status', 'user_id', 'side', 'status'),
        db.CheckConstraint("side IN ('buy', 'sell')", name='ck_trade_intent_side'),
        db.CheckConstraint("side <> 'sell' OR full_exit IS NOT NULL", name='ck_trade_intent_sell_full_exit'),
        db.CheckConstraint("side <> 'sell' OR full_exit OR (target_pct > 0 AND target_pct < 100)",
                           name='ck_trade_intent_sell_target'),
        db.CheckConstraint("side <> 'buy' OR (target_amount_base > 0 AND amount_currency IS NOT NULL "
                           "AND limit_metric IS NOT NULL)", name='ck_trade_intent_buy_target'),
        db.CheckConstraint("side <> 'buy' OR full_exit IS NULL", name='ck_trade_intent_buy_no_exit'),
    )

    __mapper_args__ = {'polymorphic_on': side}

    @property
    def is_live(self):
        return self.status in LIVE_STATUSES

    def __repr__(self):
        return f'<{type(self).__name__} company={self.company_id} {self.status} {self.filled_pct:.0f}%>'
