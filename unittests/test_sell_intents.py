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

"""Sell intents: decided to sell, not sold yet (create, progress across splits, status, closing)."""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import JournalEntry, SellIntent, TradeIntent
from app.models.portfolio import (CorporateAction, PortfolioPosition, Transaction,
                                  update_portfolio_position_for_company)
from app.services.intents import sell as sell_intents
from app.services.corporate_action_service import CorporateActionInput, CorporateActionService
from app.services.currency_service import CurrencyService
from app.services.intents.sell import SellIntentError
from app.utils.time_utils import now_utc
from conftest import _make_company, _make_user

NOW = now_utc()
TODAY = NOW.date()
DECIDED = TODAY - timedelta(days=14)


def _txn(user_id, company_id, txn_type, on, quantity, price, **kw):
    txn = Transaction(
        user_id=user_id, company_id=company_id, type=txn_type, date=on, quantity=quantity,
        currency='EUR', price_per_share=Decimal(str(price)), price_per_share_base=Decimal(str(price)),
        exchange_rate=Decimal('1'), fees=Decimal('0'), fees_base=Decimal('0'), **kw)
    db.session.add(txn)
    db.session.flush()
    return txn


def _update(user_id, company_id, price=None):
    update_portfolio_position_for_company(company_id, user_id)
    position = PortfolioPosition.query.filter_by(user_id=user_id, company_id=company_id).one()
    if price is not None and position.is_active:
        position.current_price = Decimal(str(price))
        position.current_value_base = position.current_value = Decimal(str(price)) * position.total_shares
    db.session.flush()
    return position


@pytest.fixture
def held(app_context, monkeypatch):
    """A EUR investor with 1,000 XYZ.DE bought 100 days ago at €10, now €12."""
    monkeypatch.setattr(CurrencyService, 'get_exchange_rate', classmethod(
        lambda cls, f, t, d=None, strict=False: Decimal('1')))
    user = _make_user()
    user.base_currency = 'EUR'
    company = _make_company(user.id, name='XYZ Kleinwerte AG', ticker='XYZ.DE')
    company.reporting_currency = 'EUR'
    _txn(user.id, company.id, 'BUY', TODAY - timedelta(days=100), 1000, 10)
    position = _update(user.id, company.id, 12)
    position.currency = 'EUR'
    db.session.commit()
    return user, company


def _data(**kw):
    data = {'full_exit': True, 'reason_kind': 'valuation'}
    data.update(kw)
    return data


def _resolve():
    changed = sell_intents.resolve(_user_id(), NOW)
    db.session.flush()
    return changed


def _user_id():
    return SellIntent.query.first().user_id


# Create

def test_create_today_takes_the_current_price_and_review_default(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(), NOW)
    assert intent.status == 'open'
    assert intent.decided_on == TODAY
    assert intent.shares_at_decision == 1000
    assert intent.decided_price == Decimal('12')
    assert intent.price_currency == 'EUR'
    assert intent.review_on == TODAY + timedelta(days=14)
    assert intent.blocker is None


def test_create_backdated_takes_the_historical_price(held, monkeypatch):
    user, company = held
    asked = []

    def price(ticker, on):
        asked.append((ticker, on))
        return 12.4
    monkeypatch.setattr(sell_intents, 'get_historical_price', price)
    intent = sell_intents.create(user.id, company.id, _data(decided_on=DECIDED.isoformat()), NOW)
    assert asked == [('XYZ.DE', DECIDED)]
    assert intent.decided_price == Decimal('12.4000')


def test_create_keeps_a_typed_price(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(decided_price='11.5'), NOW)
    assert intent.decided_price == Decimal('11.5')


@pytest.mark.parametrize('data, message', [
    (_data(decided_on=(TODAY - timedelta(days=200)).isoformat()), 'no shares'),
    (_data(decided_on=(TODAY + timedelta(days=1)).isoformat()), 'future'),
    (_data(reason_kind='other'), 'why'),
    (_data(full_exit=False, target_pct=100), 'trim'),
    (_data(full_exit=False), 'percentage'),
    (_data(review_on=(TODAY - timedelta(days=1)).isoformat()), 'past'),
    (_data(decided_price='-1'), 'above 0'),
    (_data(limit_price='1.123456'), '4 decimal'),
])
def test_create_refuses_bad_input(held, data, message):
    user, company = held
    with pytest.raises(SellIntentError, match=f'(?i){message}'):
        sell_intents.create(user.id, company.id, data, NOW)


def test_create_refuses_a_second_live_intent(held):
    user, company = held
    sell_intents.create(user.id, company.id, _data(), NOW)
    with pytest.raises(SellIntentError, match='already pending'):
        sell_intents.create(user.id, company.id, _data(), NOW)


def test_unique_index_refuses_a_second_live_intent(held):
    user, company = held
    first = sell_intents.create(user.id, company.id, _data(), NOW)
    twin = SellIntent(**{c.name: getattr(first, c.name) for c in SellIntent.__table__.columns if c.name != 'id'})
    with pytest.raises(SellIntentError, match='already pending'):
        sell_intents.save(twin)


def test_sell_intent_is_the_sell_side_of_trade_intent(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(), NOW)
    assert intent.side == 'sell'
    db.session.expire_all()
    loaded = TradeIntent.query.filter_by(company_id=company.id).one()
    assert isinstance(loaded, SellIntent)
    assert loaded.sold_pct == loaded.filled_pct == 0


def _raw_intent(user_id, company_id, side, full_exit):
    db.session.execute(text(
        "INSERT INTO trade_intent (side, user_id, company_id, decided_on, shares_at_decision, reason_kind, "
        "blocker, review_on, status, filled_pct, full_exit) "
        "VALUES (:side, :user_id, :company_id, :today, 1000, 'valuation', 'illiquid', :today, 'open', 0, :full_exit)"
    ), {'side': side, 'user_id': user_id, 'company_id': company_id, 'today': TODAY, 'full_exit': full_exit})


def test_no_buy_and_sell_intent_live_at_once(held):
    user, company = held
    sell_intents.create(user.id, company.id, _data(), NOW)
    db.session.commit()
    with pytest.raises(IntegrityError):
        _raw_intent(user.id, company.id, 'buy', None)
    db.session.rollback()


def test_a_sell_row_must_say_full_exit_or_trim(held):
    user, company = held
    with pytest.raises(IntegrityError, match='ck_trade_intent_sell_full_exit'):
        _raw_intent(user.id, company.id, 'sell', None)
    db.session.rollback()


def test_create_refuses_someone_elses_company(held):
    user, _ = held
    other = _make_user('other@example.com')
    theirs = _make_company(other.id, ticker='OTH')
    with pytest.raises(LookupError):
        sell_intents.create(user.id, theirs.id, _data(), NOW)


# Progress

def test_progress_one_and_several_sales(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(decided_on=DECIDED.isoformat(), decided_price='12'), NOW)
    _txn(user.id, company.id, 'SELL', DECIDED + timedelta(days=1), 250, 12)
    _update(user.id, company.id, 12)
    assert _resolve() is True
    assert intent.status == 'partial'
    assert intent.sold_pct == pytest.approx(25.0)
    _txn(user.id, company.id, 'SELL', DECIDED + timedelta(days=2), 150, 12)
    _update(user.id, company.id, 12)
    _resolve()
    assert intent.sold_pct == pytest.approx(40.0)
    assert _resolve() is False


def test_sale_before_the_decision_does_not_count(held):
    user, company = held
    _txn(user.id, company.id, 'SELL', DECIDED - timedelta(days=1), 100, 12)
    _update(user.id, company.id, 12)
    intent = sell_intents.create(user.id, company.id, _data(decided_on=DECIDED.isoformat(), decided_price='12'), NOW)
    assert intent.shares_at_decision == 900
    assert intent.sold_pct == 0
    assert intent.status == 'open'


@pytest.mark.parametrize('in_app', [True, False])
def test_progress_is_right_across_a_split(held, in_app):
    """1,000 shares, sell 100, 2-for-1 split, sell 400 of 1,800: r = 0.9 × 1,400/1,800 = 0.7 → 30%."""
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(decided_on=DECIDED.isoformat(), decided_price='12'), NOW)
    _txn(user.id, company.id, 'SELL', DECIDED + timedelta(days=1), 100, 12)
    split_on = DECIDED + timedelta(days=3)
    if in_app:
        action = CorporateAction(user_id=user.id, action_type='SPLIT', effective_date=split_on,
                                 source_company_id=company.id, ratio=Decimal('2'))
        db.session.add(action)
        db.session.flush()
        _txn(user.id, company.id, 'SPLIT', split_on, 0, 0, corporate_action_id=action.id)
    else:
        _txn(user.id, company.id, 'SPLIT', split_on, 0, 2)
    _txn(user.id, company.id, 'SELL', DECIDED + timedelta(days=5), 400, 6)
    _update(user.id, company.id, 6)
    _resolve()
    assert intent.sold_pct == pytest.approx(30.0)
    assert sell_intents.split_factor_since(user.id, company.id, DECIDED) == Decimal('2')
    view = sell_intents.views_for(user.id, {company.id: _position(user, company)}, TODAY)[company.id]
    assert view.decided_price == '€6.00'
    assert view.split_note == f'€12.00 before the split on {split_on.day} {split_on.strftime("%b")}'
    assert view.change_pct == pytest.approx(0.0)


def _position(user, company):
    return PortfolioPosition.query.filter_by(user_id=user.id, company_id=company.id).one()


# Status

def test_full_exit_fills_when_the_position_is_sold(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(), NOW)
    sale = _txn(user.id, company.id, 'SELL', TODAY, 1000, 12)
    _update(user.id, company.id)
    _resolve()
    assert intent.status == 'filled'
    assert intent.closed_at is not None
    assert intent.sold_pct == pytest.approx(100.0)

    # Deleting the sale re-opens it
    db.session.delete(sale)
    _update(user.id, company.id, 12)
    assert _resolve() is True
    assert intent.status == 'open'
    assert intent.closed_at is None


def test_trim_fills_at_its_target_and_flags_over_target(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(full_exit=False, target_pct='30'), NOW)
    _txn(user.id, company.id, 'SELL', TODAY, 200, 12)
    _update(user.id, company.id, 12)
    _resolve()
    assert intent.status == 'partial'
    position = _position(user, company)
    # €9,600 held, 20% sold: (0.8 − 0.7) / 0.8 of it is still to sell
    assert sell_intents.pending_value_base(intent, position) == Decimal('1200.00')

    _txn(user.id, company.id, 'SELL', TODAY, 250, 12)
    _update(user.id, company.id, 12)
    _resolve()
    assert intent.status == 'filled'
    assert sell_intents.is_over_target(intent)
    views = sell_intents.views_for(user.id, {company.id: _position(user, company)}, TODAY)
    assert views[company.id].over_target is True
    assert views[company.id].sold_label == '45% sold'

    sell_intents.keep_trim(user.id, intent.id, NOW + timedelta(seconds=1))
    db.session.flush()
    assert sell_intents.views_for(user.id, {company.id: _position(user, company)}, TODAY) == {}


def test_over_target_trim_can_become_a_full_exit(held):
    user, company = held
    trim = sell_intents.create(user.id, company.id, _data(full_exit=False, target_pct='30'), NOW)
    _txn(user.id, company.id, 'SELL', TODAY, 450, 12)
    _update(user.id, company.id, 12)
    _resolve()
    full = sell_intents.supersede(user.id, trim.id, _data(), NOW)
    assert trim.status == 'filled'
    assert full.supersedes_id == trim.id
    assert full.status == 'partial'  # today's sale counts for the new decision too


def test_pending_value_for_a_full_exit(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(), NOW)
    assert sell_intents.pending_value_base(intent, _position(user, company)) == Decimal('12000.00')
    view = sell_intents.views_for(user.id, {company.id: _position(user, company)}, TODAY)[company.id]
    assert view.pending_value == '€12,000.00'
    assert view.target_label == 'Full exit'
    assert view.review_label == f'Review {sell_intents.format_day(TODAY + timedelta(days=14))}'


# Supersede and cancel

def test_supersede_splits_the_sales_by_date(held):
    user, company = held
    trim = sell_intents.create(user.id, company.id, _data(full_exit=False, target_pct='50',
                                                          decided_on=DECIDED.isoformat(), decided_price='12'), NOW)
    _txn(user.id, company.id, 'SELL', DECIDED + timedelta(days=1), 100, 12)
    change_on = DECIDED + timedelta(days=5)
    _txn(user.id, company.id, 'SELL', change_on, 180, 12)
    _update(user.id, company.id, 12)
    full = sell_intents.supersede(user.id, trim.id, _data(decided_on=change_on.isoformat(), decided_price='12'), NOW)
    assert trim.status == 'superseded'
    assert trim.sold_pct == pytest.approx(10.0)
    assert full.shares_at_decision == 900
    assert full.sold_pct == pytest.approx(20.0)  # the change-day sale: 180 of 900
    assert full.status == 'partial'


def test_a_smaller_target_needs_a_reason(held):
    user, company = held
    full = sell_intents.create(user.id, company.id, _data(), NOW)
    with pytest.raises(SellIntentError, match='less than you decided'):
        sell_intents.supersede(user.id, full.id, _data(full_exit=False, target_pct='40'), NOW)
    trim = sell_intents.supersede(user.id, full.id, _data(full_exit=False, target_pct='40',
                                                          change_reason='Price recovered'), NOW)
    entry = db.session.get(JournalEntry, full.close_entry_id)
    assert entry.content == 'Price recovered'
    assert entry.source == 'sell_intent'
    assert trim.target_pct == Decimal('40.00')


def test_cancel_needs_a_reason_and_ignores_later_sales(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(), NOW)
    with pytest.raises(SellIntentError, match='no longer selling'):
        sell_intents.cancel(user.id, intent.id, '  ', NOW)
    sell_intents.cancel(user.id, intent.id, 'Buyers came back at a fair price', NOW)
    assert intent.status == 'cancelled'
    entry = db.session.get(JournalEntry, intent.close_entry_id)
    assert entry.title == 'Cancelled sell decision'
    assert entry.entry_type == 'observation'
    _txn(user.id, company.id, 'SELL', TODAY, 500, 12)
    _update(user.id, company.id, 12)
    assert _resolve() is False
    assert intent.sold_pct == 0
    with pytest.raises(SellIntentError):
        sell_intents.cancel(user.id, intent.id, 'again', NOW)


def test_still_selling_moves_the_review_date(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(), NOW)
    intent.review_on = TODAY
    sell_intents.still_selling(user.id, intent.id, {}, NOW)
    assert intent.review_on == TODAY + timedelta(days=14)
    assert intent.last_reviewed_at is not None
    later = TODAY + timedelta(days=3)
    sell_intents.still_selling(user.id, intent.id, {'review_on': later.isoformat()}, NOW)
    assert intent.review_on == later
    view = sell_intents.views_for(user.id, {company.id: _position(user, company)}, TODAY)[company.id]
    assert view.blocker_label is None
    assert view.current_price_label == 'Now'


def test_an_older_decision_keeps_its_blocker(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(), NOW)
    intent.blocker, intent.blocker_note = 'halted', 'Suspended pending results'
    db.session.flush()
    view = sell_intents.views_for(user.id, {company.id: _position(user, company)}, TODAY)[company.id]
    assert view.blocker_label == 'Trading halted or suspended'
    assert view.blocker_note == 'Suspended pending results'
    assert view.current_price_label == 'Last traded price'


# Closing by corporate action

def test_cash_takeover_fills_the_intent(held):
    user, company = held
    intent = sell_intents.create(user.id, company.id, _data(decided_on=DECIDED.isoformat(), decided_price='12'), NOW)
    db.session.commit()
    CorporateActionService.create(user, CorporateActionInput(
        action_type='MERGER', effective_date=TODAY - timedelta(days=2), source_company_id=company.id,
        cash_received=Decimal('13000')))
    _resolve()
    assert intent.status == 'filled'
    assert intent.close_note == 'Taken over for cash'


def test_share_merger_voids_the_intent(held):
    user, company = held
    target = _make_company(user.id, name='Grossbank AG', ticker='GBK.DE')
    intent = sell_intents.create(user.id, company.id, _data(decided_on=DECIDED.isoformat(), decided_price='12'), NOW)
    db.session.commit()
    CorporateActionService.create(user, CorporateActionInput(
        action_type='MERGER', effective_date=TODAY - timedelta(days=2), source_company_id=company.id,
        target_company_id=target.id, shares_received=500, price_per_share=Decimal('25')))
    _resolve()
    assert intent.status == 'void'
    assert intent.close_note == 'Merged into GBK.DE. Decide again on the new holding.'
    assert sell_intents.live_for(user.id) == {}
