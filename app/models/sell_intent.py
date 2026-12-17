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

# app/models/sell_intent.py

from sqlalchemy import text

from app import db
from app.utils.time_utils import now_utc

# Live intents can still sell; closed ones are history.
OPEN, PARTIAL = 'open', 'partial'
FILLED, CANCELLED, SUPERSEDED, VOID = 'filled', 'cancelled', 'superseded', 'void'
STATUSES = (OPEN, PARTIAL, FILLED, CANCELLED, SUPERSEDED, VOID)
LIVE_STATUSES = (OPEN, PARTIAL)

REASON_KINDS = ('exit_rule', 'checkpoint', 'thesis', 'valuation', 'rebalance', 'other')
REASON_LABELS = {
    'exit_rule': 'Exit rule triggered',
    'checkpoint': 'Checkpoint failed',
    'thesis': 'Thesis broken',
    'valuation': 'Valuation too high',
    'rebalance': 'Rebalancing',
    'other': 'Other',
}

BLOCKERS = ('illiquid', 'halted', 'delisted', 'lockup', 'tax', 'other')
BLOCKER_LABELS = {
    'illiquid': 'Illiquid: few or no buyers',
    'halted': 'Trading halted or suspended',
    'delisted': 'Delisted',
    'lockup': 'Lock-up period',
    'tax': 'Waiting for tax reasons',
    'other': 'Other',
}
# Days until the next review, by blocker. None: the user picks the date
# (the lock-up end, the date the holding turns tax-free).
REVIEW_DAYS = {'illiquid': 14, 'halted': 30, 'delisted': 90, 'lockup': None, 'tax': None, 'other': 30}


class SellIntent(db.Model):
    """A decision to sell that has not been carried out yet.

    At most one live (open or partial) intent per user and company. Sales are
    matched by date (SELL transactions on or after decided_on), not by a key on
    Transaction. sold_pct is split-safe: the share of the position held at the
    decision that has been sold since. A trim stores target_pct, the percentage
    of that position to sell. Datetimes are naive UTC. No relationships: the
    database cascades deletes.
    """
    __tablename__ = 'sell_intent'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='CASCADE'), nullable=False)
    decided_on = db.Column(db.Date, nullable=False)
    shares_at_decision = db.Column(db.Integer, nullable=False)
    full_exit = db.Column(db.Boolean, nullable=False, default=True)
    target_pct = db.Column(db.Numeric(5, 2), nullable=True)
    reason_kind = db.Column(db.String(20), nullable=False)
    exit_rule_trigger_id = db.Column(db.Integer, db.ForeignKey('exit_rule_trigger.id', ondelete='SET NULL'),
                                     nullable=True)
    checkpoint_id = db.Column(db.Integer, db.ForeignKey('destination_checkpoint.id', ondelete='SET NULL'),
                              nullable=True)
    reason_note = db.Column(db.Text, nullable=True)
    blocker = db.Column(db.String(20), nullable=False)
    blocker_note = db.Column(db.Text, nullable=True)
    decided_price = db.Column(db.Numeric(14, 4), nullable=True)
    price_currency = db.Column(db.String(3), nullable=True)
    limit_price = db.Column(db.Numeric(14, 4), nullable=True)
    review_on = db.Column(db.Date, nullable=False)
    last_reviewed_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(12), nullable=False, default=OPEN)
    sold_pct = db.Column(db.Float, nullable=False, default=0.0)
    supersedes_id = db.Column(db.Integer, db.ForeignKey('sell_intent.id', ondelete='SET NULL'), nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)
    close_note = db.Column(db.Text, nullable=True)
    close_entry_id = db.Column(db.Integer, db.ForeignKey('journal_entry.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)
    updated_at = db.Column(db.DateTime, default=now_utc, onupdate=now_utc)

    __table_args__ = (
        db.Index('uq_sell_intent_live_company', 'user_id', 'company_id', unique=True,
                 postgresql_where=text("status IN ('open', 'partial')")),
        db.Index('ix_sell_intent_user_status', 'user_id', 'status'),
        db.CheckConstraint('full_exit OR (target_pct > 0 AND target_pct < 100)', name='ck_sell_intent_target'),
    )

    @property
    def is_live(self):
        return self.status in LIVE_STATUSES

    def __repr__(self):
        return f'<SellIntent company={self.company_id} {self.status} {self.sold_pct:.0f}%>'
