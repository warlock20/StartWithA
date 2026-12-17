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

from sqlalchemy.orm import synonym

from app.models.trade_intent import (CANCELLED, FILLED, LIVE_STATUSES, OPEN, PARTIAL, SELL, STATUSES, SUPERSEDED,
                                     VOID, TradeIntent)

__all__ = ['SellIntent', 'OPEN', 'PARTIAL', 'FILLED', 'CANCELLED', 'SUPERSEDED', 'VOID', 'STATUSES',
           'LIVE_STATUSES', 'REASON_KINDS', 'REASON_LABELS', 'BLOCKERS', 'BLOCKER_LABELS', 'REVIEW_DAYS']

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


class SellIntent(TradeIntent):
    """A decision to sell that has not been carried out yet: the sell side of TradeIntent.

    full_exit means "sell whatever I hold"; a trim stores target_pct, the percentage
    of the holding at decided_on to sell. sold_pct (the base's filled_pct) is
    split-safe: the share of the position held at the decision that has been sold
    since. Queries on SellIntent see sell rows only.
    """
    __mapper_args__ = {'polymorphic_identity': SELL}

    sold_pct = synonym('filled_pct')
