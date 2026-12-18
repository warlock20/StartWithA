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

"""A merger books the new shares at the old shares' cost (carry over) or at market value."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app import db
from app.models.portfolio import CorporateAction, PortfolioPosition, Transaction
from app.portfolio.corporate_actions import _form_from_action
from app.services.corporate_action_service import (
    CorporateActionError, CorporateActionInput, CorporateActionService,
)
from app.services.currency_service import CurrencyService
from app.utils.time_utils import now_utc
from conftest import _make_company, _make_user

TODAY = now_utc().date()
MERGED_ON = TODAY - timedelta(days=8)
USD_TO_EUR = Decimal('0.9')


@pytest.fixture
def held(app_context, monkeypatch):
    """A EUR investor holding 100 VAL (USD) bought at $40 (EUR 36), and RIG not yet held."""
    monkeypatch.setattr(CurrencyService, 'get_exchange_rate', classmethod(
        lambda cls, f, t, d=None, strict=False: Decimal('1') if f == t else USD_TO_EUR))
    user = _make_user()
    user.base_currency = 'EUR'
    val = _make_company(user.id, name='Valaris', ticker='VAL')
    rig = _make_company(user.id, name='Transocean', ticker='RIG')
    val.reporting_currency = rig.reporting_currency = 'USD'
    db.session.add(Transaction(
        user_id=user.id, company_id=val.id, type='BUY', date=TODAY - timedelta(days=400),
        quantity=100, currency='USD', price_per_share=Decimal('40'),
        price_per_share_base=Decimal('36'), exchange_rate=USD_TO_EUR, fees=0, fees_base=0))
    db.session.commit()
    return user, val, rig


def _merger(val, rig, **kw):
    fields = dict(action_type='MERGER', effective_date=MERGED_ON, source_company_id=val.id,
                  target_company_id=rig.id if rig else None, shares_received=1523, ratio=Decimal('15.235'),
                  cash_received=Decimal('2.50'))
    fields.update(kw)
    return CorporateActionInput(**fields)


def _position(user, company):
    return PortfolioPosition.query.filter_by(user_id=user.id, company_id=company.id).one()


def test_carry_over_moves_the_old_cost_to_the_new_shares(held):
    user, val, rig = held

    action = CorporateActionService.create(user, _merger(val, rig, carry_over_cost=True))

    assert action.carry_over_cost is True
    rig_pos = _position(user, rig)
    assert rig_pos.total_shares == 1523
    # EUR 3,600 of VAL cost now sits on 1,523 RIG shares
    assert Decimal(str(rig_pos.total_cost)) == Decimal('3600.00')
    assert float(rig_pos.average_cost_basis) == pytest.approx(3600 / 1523, abs=0.01)
    val_pos = _position(user, val)
    assert val_pos.total_shares == 0
    # Only the cash for the fractional share is a gain: $2.50 at 0.9
    assert Decimal(str(val_pos.realized_gain_loss)) == Decimal('2.25')
    # The leg's price is the carried cost per share in USD, not a closing price
    leg = next(t for t in action.legs if t.type == 'MERGER_IN')
    assert leg.price_per_share == Decimal('2.63')


def test_carry_over_needs_no_closing_price(held):
    user, val, rig = held

    preview = CorporateActionService.preview(user, _merger(val, rig, carry_over_cost=True, price_per_share=None))

    assert preview.realized_gain_base == Decimal('2.25')
    rig_change = next(c for c in preview.changes if c.company_id == rig.id)
    assert rig_change.cost_after == Decimal('3600.00')


def test_market_value_books_the_gain_on_the_old_shares(held):
    user, val, rig = held

    CorporateActionService.create(user, _merger(val, rig, price_per_share=Decimal('5')))

    # 1,523 x $5 x 0.9 = EUR 6,853.50
    assert Decimal(str(_position(user, rig).total_cost)) == Decimal('6853.50')
    assert Decimal(str(_position(user, val).realized_gain_loss)) == Decimal('3255.75')


def test_market_value_still_needs_the_closing_price(held):
    user, val, rig = held

    with pytest.raises(CorporateActionError, match='closing price'):
        CorporateActionService.create(user, _merger(val, rig, price_per_share=None))


def test_cash_only_takeover_cannot_carry_over(held):
    user, val, _ = held

    with pytest.raises(CorporateActionError, match='cash-only'):
        CorporateActionService.create(user, _merger(
            val, None, target_company_id=None, shares_received=None, ratio=None,
            cash_received=Decimal('5000'), carry_over_cost=True))


def test_switching_an_existing_merger_to_carry_over(held):
    user, val, rig = held
    action = CorporateActionService.create(user, _merger(val, rig, price_per_share=Decimal('5')))

    CorporateActionService.update(user, action.id, _merger(val, rig, carry_over_cost=True))

    assert db.session.get(CorporateAction, action.id).carry_over_cost is True
    assert Decimal(str(_position(user, rig).total_cost)) == Decimal('3600.00')
    assert Decimal(str(_position(user, val).realized_gain_loss)) == Decimal('2.25')


def test_edit_form_leaves_the_price_blank_for_carry_over(held):
    user, val, rig = held
    action = CorporateActionService.create(user, _merger(val, rig, carry_over_cost=True))

    form = _form_from_action(action)

    assert form['carry_over_cost'] == '1'
    assert form['price_per_share'] == ''
    assert form['shares_received'] == '1523'
