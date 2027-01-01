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

"""Buy intents: plans to build a position in tranches (create, filling, within plan, edits, Stop here)."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app import db
from app.models import BuyIntent, BuyZoneEpisode, IntentTranche, IntentTrancheChange, JournalEntry, SellIntent
from app.models.portfolio import ExchangeRate, PortfolioPosition, Transaction, update_portfolio_position_for_company
from app.services.currency_service import CurrencyService
from app.services.intents import buy, core
from app.services.intents import sell as sell_intents
from app.research_workflow.session_routes import _apply_screening_kill
from app.services.intents.core import IntentError
from app.utils.time_utils import now_utc
from conftest import _make_company, _make_project, _make_user

NOW = now_utc()
TODAY = NOW.date()
DECIDED = TODAY - timedelta(days=14)


def _txn(user_id, company_id, txn_type, on, quantity, price, currency='EUR', base_price=None, **kw):
    txn = Transaction(
        user_id=user_id, company_id=company_id, type=txn_type, date=on, quantity=quantity, currency=currency,
        price_per_share=Decimal(str(price)),
        price_per_share_base=Decimal(str(base_price if base_price is not None else price)),
        exchange_rate=Decimal('1'), fees=Decimal('0'), fees_base=Decimal('0'), **kw)
    db.session.add(txn)
    db.session.flush()
    return txn


def _update(user_id, company_id, price=None):
    update_portfolio_position_for_company(company_id, user_id)
    position = PortfolioPosition.query.filter_by(user_id=user_id, company_id=company_id).one()
    position.currency = 'EUR'
    if price is not None and position.is_active:
        position.current_price = Decimal(str(price))
        position.current_value_base = position.current_value = Decimal(str(price)) * position.total_shares
    db.session.flush()
    return position


@pytest.fixture
def investor(app_context, monkeypatch):
    """A EUR investor with €100,000 cash and no HLG.DE yet."""
    monkeypatch.setattr(CurrencyService, 'get_exchange_rate', classmethod(
        lambda cls, f, t, d=None, strict=False: Decimal('1')))
    user = _make_user()
    user.base_currency = 'EUR'
    user.cash_balance = Decimal('100000')
    company = _make_company(user.id, name='Hellgrund Logistik AG', ticker='HLG.DE')
    company.reporting_currency = 'EUR'
    db.session.commit()
    return user, company


def _plan(target='20000', tranches=None, **kw):
    data = {'target': target, 'reason_kind': 'add_on_price',
            'tranches': tranches if tranches is not None else [
                {'amount': '5000', 'limit': ''}, {'amount': '7500', 'limit': '8.50'},
                {'amount': '7500', 'limit': '7.50'}]}
    data.update(kw)
    return data


def _rows(intent):
    return IntentTranche.query.filter_by(intent_id=intent.id).order_by(IntentTranche.seq).all()


def _resolve(user_id):
    changed = buy.resolve(user_id, NOW)
    db.session.flush()
    return changed


# Create

def test_create_one_at_market_tranche_by_default(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, {'target': '6000', 'reason_kind': 'rebalance'}, NOW)
    assert intent.side == 'buy' and intent.status == 'open'
    assert intent.target_amount_base == Decimal('6000.00')
    assert intent.amount_currency == 'EUR' and intent.price_currency == 'EUR'
    assert intent.limit_metric == 'price'
    assert intent.review_on == TODAY + timedelta(days=90)
    assert intent.blocker is None and intent.full_exit is None
    rows = _rows(intent)
    assert [(r.seq, r.amount_base, r.limit_value, r.status) for r in rows] == [(1, Decimal('6000.00'), None, 'waiting')]


def test_create_with_tranches_that_must_add_up(investor):
    user, company = investor
    with pytest.raises(IntentError, match='add up to €19,500.00, not the target €20,000.00'):
        buy.create(user.id, company.id, _plan(tranches=[{'amount': '12000'}, {'amount': '7500'}]), NOW)
    intent = buy.create(user.id, company.id, _plan(), NOW)
    assert [r.limit_value for r in _rows(intent)] == [None, Decimal('8.5000'), Decimal('7.5000')]


def test_target_as_a_percentage_of_the_portfolio(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, {'target_pct': '8', 'reason_kind': 'rebalance'}, NOW)
    assert intent.target_amount_base == Decimal('8000.00')  # 8% of €100,000 cash


def test_a_percentage_target_counts_what_is_already_held(investor):
    """10% of the portfolio with 2% held means buying 8% more, not 10%."""
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 200, 10)
    _update(user.id, company.id, price=10)  # €2,000 held; portfolio €102,000 with the cash
    intent = buy.create(user.id, company.id, {'target_pct': '10', 'reason_kind': 'add_on_price'}, NOW)
    assert intent.target_amount_base == Decimal('8200.00')  # €10,200 less the €2,000 held
    assert [r.amount_base for r in _rows(intent)] == [Decimal('8200.00')]


def test_a_percentage_target_at_or_below_the_holding_is_refused(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 2000, 10)
    _update(user.id, company.id, price=10)  # €20,000 held, 16.7% of €120,000
    with pytest.raises(IntentError, match=r'already hold €20,000, 16.7% of the portfolio: at or above 10%'):
        buy.create(user.id, company.id, {'target_pct': '10', 'reason_kind': 'add_on_price'}, NOW)


def test_an_amount_target_is_what_to_buy_whatever_is_held(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 200, 10)
    _update(user.id, company.id, price=10)
    intent = buy.create(user.id, company.id, {'target': '6000', 'reason_kind': 'add_on_price'}, NOW)
    assert intent.target_amount_base == Decimal('6000.00')


def test_the_sizing_step_gets_what_is_held_and_the_cash(investor):
    user, company = investor
    assert buy.sizing_context(user.id, company.id, TODAY, 'x')['held'] == 0
    _txn(user.id, company.id, 'BUY', DECIDED, 200, 10)
    _txn(user.id, company.id, 'BUY', TODAY, 100, 10)
    _update(user.id, company.id, price=10)
    sizing = buy.sizing_context(user.id, company.id, TODAY, 'x')
    assert (sizing['held'], sizing['cash']) == (2000.0, 100000.0)  # today's buy counts for the plan


def test_a_purchase_on_the_decision_day_counts_for_the_plan_not_the_holding(investor):
    """It fills the plan's first tranche, so taking it off the target too would count it twice."""
    user, company = investor
    _txn(user.id, company.id, 'BUY', TODAY, 200, 10)
    _update(user.id, company.id, price=10)  # portfolio €102,000 with the cash
    intent = buy.create(user.id, company.id, {'target_pct': '10', 'reason_kind': 'add_on_price'}, NOW)
    assert intent.target_amount_base == Decimal('10200.00')
    assert _rows(intent)[0].filled_base == Decimal('2000.00')  # €10,200 held at the end: 10%


def test_the_holding_is_valued_from_today_s_shares_not_the_stored_value(investor):
    """A trade recorded since the last price refresh changes the share count, not current_value."""
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 200, 10)
    position = _update(user.id, company.id, price=10)
    position.current_price_base = Decimal('10')
    _txn(user.id, company.id, 'BUY', DECIDED, 300, 10)
    position = _update(user.id, company.id)
    assert position.total_shares == 500 and position.current_value_base == Decimal('2000')  # stale
    assert buy.held_value(user.id, company.id, TODAY) == Decimal('5000')
    assert buy.portfolio_value(user.id) == Decimal('105000')
    intent = buy.create(user.id, company.id, {'target_pct': '10', 'reason_kind': 'add_on_price'}, NOW)
    assert intent.target_amount_base == Decimal('5500.00')  # €10,500 less the €5,000 held


def test_a_holding_with_no_price_yet_is_valued_at_cost(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 500, 10)
    position = _update(user.id, company.id)
    assert position.current_price is None and position.current_value_base is None
    assert buy.held_value(user.id, company.id, TODAY) == Decimal('5000.00')
    intent = buy.create(user.id, company.id, {'target_pct': '5', 'reason_kind': 'add_on_price'}, NOW)
    assert intent.target_amount_base == Decimal('250.00')  # 5% of €105,000 less the €5,000 held


def test_a_holding_with_neither_price_nor_cost_refuses_a_percentage(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 500, 10)
    position = _update(user.id, company.id)
    position.average_cost_basis = position.average_cost_basis_base = None
    db.session.flush()
    assert buy.held_value(user.id, company.id, TODAY) is None
    assert buy.sizing_context(user.id, company.id, TODAY, 'x')['held'] is None
    with pytest.raises(IntentError, match='no price or cost yet'):
        buy.create(user.id, company.id, {'target_pct': '5', 'reason_kind': 'add_on_price'}, NOW)
    intent = buy.create(user.id, company.id, {'target': '500', 'reason_kind': 'add_on_price'}, NOW)
    assert intent.target_amount_base == Decimal('500.00')


def test_a_percentage_target_uses_the_figures_the_form_showed(investor):
    """A price refresh while the form is open does not move the target away from its tranches."""
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 200, 10)
    _update(user.id, company.id, price=10)  # now €102,000 with €2,000 held
    data = {'target_pct': '10', 'reason_kind': 'add_on_price', 'portfolio_basis': '101000.0',
            'held_basis': '1000.0', 'cash_basis': '100000.0', 'tranches': [{'amount': '9100.00', 'limit': ''}]}
    assert buy.create(user.id, company.id, data, NOW).target_amount_base == Decimal('9100.00')


def test_a_percentage_beyond_the_cash_allows_for_the_deposit(investor):
    """Past the cash a deposit is recorded for the rest, so the portfolio grows with the buy."""
    user, company = investor
    user.cash_balance = Decimal('0')
    other = _make_company(user.id, name='Other AG', ticker='OTH.DE')
    _txn(user.id, other.id, 'BUY', DECIDED, 900, 10)
    _update(user.id, other.id, price=10)
    _txn(user.id, company.id, 'BUY', DECIDED, 100, 10)
    _update(user.id, company.id, price=10)  # €1,000 of €10,000
    intent = buy.create(user.id, company.id, {'target_pct': '20', 'reason_kind': 'add_on_price'}, NOW)
    assert intent.target_amount_base == Decimal('1250.00')  # €2,250 of €11,250 = 20%
    with pytest.raises(IntentError, match='At 100% every other holding would have to go'):
        buy.create(user.id, company.id, {'target_pct': '100', 'reason_kind': 'add_on_price'}, NOW,
                   replace=True)


def test_today_s_purchase_is_not_taken_for_a_cash_shortfall(investor):
    """The cash is already down by it, and it counts for the plan: no deposit is needed for it again."""
    user, company = investor
    user.cash_balance = Decimal('8000')
    _txn(user.id, company.id, 'BUY', TODAY, 200, 10)
    _update(user.id, company.id, price=10)  # €2,000 bought today and €8,000 cash
    sizing = buy.sizing_context(user.id, company.id, TODAY, 'x')
    assert (sizing['cash'], sizing['available']) == (8000.0, 10000.0)
    intent = buy.create(user.id, company.id, {'target_pct': '90', 'reason_kind': 'add_on_price'}, NOW)
    assert intent.target_amount_base == Decimal('9000.00')  # €2,000 of it bought, €7,000 from cash


def test_a_price_under_a_cent_keeps_the_holding_s_value(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 1000000, '0.01')
    position = _update(user.id, company.id)
    position.current_price_base = Decimal('0.00')  # €0.004, rounded by the column
    position.current_value = position.current_value_base = Decimal('4000')
    db.session.flush()
    assert buy.held_value(user.id, company.id, TODAY) == Decimal('4000')


def test_a_split_since_the_price_refresh_does_not_change_the_value(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 200, 10)
    position = _update(user.id, company.id, price=10)
    position.current_price_base = Decimal('10')
    position.last_price_update = NOW - timedelta(days=2)
    _txn(user.id, company.id, 'SPLIT', TODAY - timedelta(days=1), 0, 10)
    position = _update(user.id, company.id)
    assert position.total_shares == 2000
    assert buy.held_value(user.id, company.id, TODAY) == Decimal('2000')


@pytest.mark.parametrize('pct, total, held, cash, buy_amount', [
    ('10', '100000', '2000', '100000', '8000.00'),   # from cash: the total stays
    ('20', '10000', '1000', '0', '1250.00'),          # all of it a deposit
    ('20', '11000', '1000', '1000', '1250.00'),       # €1,000 cash and a €250 deposit: €2,250 of €11,250
    ('20', '10000', '1000', '-500', '1250.00'),       # cash below 0 counts as none
])
def test_pct_target(pct, total, held, cash, buy_amount):
    assert buy.pct_target(Decimal(pct), Decimal(total), Decimal(held), Decimal(cash)) == Decimal(buy_amount)


def test_a_frankfurt_listing_of_a_dollar_reporter_plans_in_euros(investor):
    """7K6.F reports in USD and trades in EUR: limits and today's price are in EUR."""
    user, company = investor
    amr = _make_company(user.id, name='Alpha Metallurgical Resources', ticker='7K6.F')
    amr.reporting_currency = 'USD'
    _txn(user.id, amr.id, 'BUY', DECIDED, 10, 120)
    update_portfolio_position_for_company(amr.id, user.id)
    position = PortfolioPosition.query.filter_by(user_id=user.id, company_id=amr.id).one()
    position.current_price = Decimal('128')
    db.session.flush()
    assert position.currency == 'EUR'
    sizing = buy.sizing_context(user.id, amr.id, TODAY, 'x')
    assert (sizing['currency'], sizing['currency_symbol'], sizing['price']) == ('EUR', '€', 128.0)


def test_at_most_six_tranches(investor):
    user, company = investor
    with pytest.raises(IntentError, match='at most 6'):
        buy.create(user.id, company.id, _plan('7000', [{'amount': '1000'}] * 7), NOW)


def test_reason_is_required_without_research(investor):
    user, company = investor
    with pytest.raises(IntentError, match='Choose why'):
        buy.create(user.id, company.id, {'target': '1000'}, NOW)
    with pytest.raises(IntentError, match='Say why'):
        buy.create(user.id, company.id, {'target': '1000', 'reason_kind': 'other'}, NOW)


def test_one_live_plan_per_company(investor):
    user, company = investor
    buy.create(user.id, company.id, _plan(), NOW)
    with pytest.raises(IntentError, match='already live'):
        buy.create(user.id, company.id, _plan(), NOW)


def test_a_pending_sell_decision_blocks_a_plan(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 100, 10)
    _update(user.id, company.id, 10)
    sell_intents.create(user.id, company.id, {'full_exit': True, 'reason_kind': 'valuation'}, NOW)
    with pytest.raises(IntentError, match='A sell decision is pending. Cancel it first.'):
        buy.create(user.id, company.id, _plan(), NOW)


def test_deciding_to_sell_replaces_a_buy_plan(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 100, 10)
    _update(user.id, company.id, 10)
    plan = buy.create(user.id, company.id, _plan(), NOW)
    tranche = _rows(plan)[1]
    db.session.add(BuyZoneEpisode(user_id=user.id, company_id=company.id, intent_id=plan.id, tranche_id=tranche.id,
                                  opened_at=NOW, limit_value=Decimal('8.5'), value_at_open=Decimal('8.4'),
                                  best_value=Decimal('8.4'), last_value=Decimal('8.4'), response='pending'))
    db.session.flush()
    sale = sell_intents.create(user.id, company.id, {'full_exit': True, 'reason_kind': 'valuation'}, NOW)
    assert sale.status == 'open'
    assert plan.status == 'superseded' and plan.close_note == 'Replaced by a decision to sell'
    assert BuyZoneEpisode.query.one().close_reason == 'intent_closed'


def test_a_filled_trim_does_not_reopen_over_a_live_buy_plan(investor):
    """Deleting the sale that filled a trim must not re-open it while a buy plan is live."""
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED, 100, 10)
    _update(user.id, company.id, 10)
    trim = sell_intents.create(user.id, company.id, {'full_exit': False, 'target_pct': '30',
                                                     'reason_kind': 'valuation'}, NOW)
    sale = _txn(user.id, company.id, 'SELL', TODAY, 30, 10)
    _update(user.id, company.id, 10)
    core.resolve(user.id, NOW)
    assert trim.status == 'filled'
    plan = buy.create(user.id, company.id, _plan(), NOW)
    db.session.delete(sale)
    db.session.flush()
    _update(user.id, company.id, 10)
    core.resolve(user.id, NOW)  # flushed: the one-live-intent index would refuse a re-opened trim
    assert trim.status == 'filled' and plan.status == 'open'


def test_shares_at_decision_leave_out_the_decision_days_purchases(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED - timedelta(days=30), 100, 10)
    _txn(user.id, company.id, 'BUY', DECIDED, 50, 10)
    _update(user.id, company.id, 10)
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    assert intent.shares_at_decision == 100
    assert intent.filled_pct == pytest.approx(2.5)  # the decision day's €500 counts


# Filling

def test_purchases_fill_the_tranches_in_order(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 500, '9.40')  # €4,700: tranche 1 partly
    _resolve(user.id)
    rows = _rows(intent)
    assert [(r.status, r.filled_base) for r in rows] == [
        ('partial', Decimal('4700.00')), ('waiting', 0), ('waiting', 0)]
    assert intent.status == 'partial'
    _txn(user.id, company.id, 'BUY', DECIDED + timedelta(days=3), 1000, '8.40')  # €8,400: €300 to T1, €8,100 on
    _resolve(user.id)
    rows = _rows(intent)
    assert [r.status for r in rows] == ['filled', 'filled', 'partial']
    assert [r.filled_base for r in rows] == [Decimal('5000.00'), Decimal('7500.00'), Decimal('600.00')]
    assert intent.filled_pct == pytest.approx(65.5)


def test_purchases_before_the_decision_do_not_count(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED - timedelta(days=1), 500, 10)
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    assert intent.filled_pct == 0 and intent.status == 'open'


def test_a_small_spill_stays_with_its_tranche(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 520, 10)  # €5,200: €200 is under 5% of tranche 2's €7,500
    _resolve(user.id)
    rows = _rows(intent)
    assert [r.filled_base for r in rows] == [Decimal('5200.00'), 0, 0]
    assert rows[0].status == 'filled' and rows[1].status == 'waiting'


def test_a_bigger_spill_goes_to_the_next_tranche(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 600, 10)  # €6,000: €1,000 is over 5% of €7,500
    _resolve(user.id)
    assert [r.filled_base for r in _rows(intent)] == [Decimal('5000.00'), Decimal('1000.00'), 0]


def test_within_and_above_plan_with_the_tolerance(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 500, 10)  # T1 at market: within
    _txn(user.id, company.id, 'BUY', DECIDED + timedelta(days=1), 400, '8.58')  # €3,432, within 1% of €8.50
    _txn(user.id, company.id, 'BUY', DECIDED + timedelta(days=2), 400, '8.60')  # €3,440, above
    _resolve(user.id)
    rows = _rows(intent)
    assert rows[0].within_plan_base == Decimal('5000.00')
    assert rows[1].filled_base == Decimal('6872.00')
    assert rows[1].within_plan_base == Decimal('3432.00')


def test_a_purchase_in_another_currency_is_converted_at_its_days_rate(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('7500', [{'amount': '7500', 'limit': '8.50'}],
                                                   decided_on=DECIDED.isoformat()), NOW)
    on = DECIDED + timedelta(days=1)
    db.session.add(ExchangeRate(from_currency='USD', to_currency='EUR', rate=Decimal('0.954198'), date=on))
    # $8.80 is above 8.50 in dollars, but €8.40 in the limit's currency (base price recorded as €8.40)
    _txn(user.id, company.id, 'BUY', on, 100, '8.80', currency='USD', base_price='8.40')
    _resolve(user.id)
    assert _rows(intent)[0].within_plan_base == Decimal('840.00')


def test_a_price_limit_is_split_adjusted(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('7500', [{'amount': '7500', 'limit': '8.50'}],
                                                   decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 100, 10)
    _txn(user.id, company.id, 'SPLIT', DECIDED + timedelta(days=1), 0, 2)  # 2-for-1: the limit is €4.25 now
    _txn(user.id, company.id, 'BUY', DECIDED + timedelta(days=2), 100, '4.20')
    _txn(user.id, company.id, 'BUY', DECIDED + timedelta(days=3), 100, '4.40')
    _resolve(user.id)
    row = _rows(intent)[0]
    assert row.filled_base == Decimal('1860.00')
    assert row.within_plan_base == Decimal('420.00')


def test_market_cap_limits_are_judged_by_the_buy_zone(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('7500', [{'amount': '7500', 'limit': '2000000000'}],
                                                   limit_metric='market_cap', decided_on=DECIDED.isoformat()), NOW)
    tranche = _rows(intent)[0]
    opened = datetime.combine(DECIDED + timedelta(days=2), datetime.min.time())
    db.session.add(BuyZoneEpisode(user_id=user.id, company_id=company.id, intent_id=intent.id,
                                  tranche_id=tranche.id, opened_at=opened, limit_value=Decimal('2000000000'),
                                  value_at_open=Decimal('1900000000'), best_value=Decimal('1900000000'),
                                  last_value=Decimal('1900000000'), response='pending'))
    _txn(user.id, company.id, 'BUY', DECIDED + timedelta(days=1), 100, 10)  # before the zone: above plan
    _txn(user.id, company.id, 'BUY', DECIDED + timedelta(days=3), 100, 9)  # in the zone: within
    _resolve(user.id)
    db.session.refresh(tranche)
    assert tranche.filled_base == Decimal('1900.00')
    assert tranche.within_plan_base == Decimal('900.00')


def test_the_plan_fills_and_reopens_when_a_purchase_is_deleted(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('2000', [{'amount': '2000'}], decided_on=DECIDED.isoformat()),
                        NOW)
    txn = _txn(user.id, company.id, 'BUY', DECIDED, 200, 10)
    _resolve(user.id)
    assert intent.status == 'filled' and intent.closed_at is not None
    db.session.delete(txn)
    db.session.flush()
    _resolve(user.id)
    assert intent.status == 'open' and intent.closed_at is None


def test_overshoot_asks_raise_or_keep(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('2000', [{'amount': '2000'}], decided_on=DECIDED.isoformat()),
                        NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 250, 10)  # €2,500: 25% over
    _resolve(user.id)
    assert buy.overshoot(intent) == (Decimal('500.00'), Decimal('2500.00'))
    buy.answer_overshoot(user.id, intent.id, False, NOW)
    assert buy.overshoot(intent) is None
    assert IntentTrancheChange.query.filter_by(intent_id=intent.id, field='kept').count() == 1


def test_overshoot_raise_adds_a_filled_tranche(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('2000', [{'amount': '2000'}], decided_on=DECIDED.isoformat()),
                        NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 250, 10)
    _resolve(user.id)
    buy.answer_overshoot(user.id, intent.id, True, NOW)
    assert intent.target_amount_base == Decimal('2500.00')
    assert [(r.amount_base, r.status) for r in _rows(intent)] == [
        (Decimal('2000.00'), 'filled'), (Decimal('500.00'), 'filled')]
    assert buy.overshoot(intent) is None


# Edits

def test_overshoot_raise_fills_exactly_when_the_percentage_rounds_up(investor):
    """€2,654.99 on a €2,500 plan is 106.1996%, kept as 106.2: the extra still is €154.99, to the cent."""
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('2500', [{'amount': '2500'}], decided_on=DECIDED.isoformat()),
                        NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 1, '2654.99')
    _resolve(user.id)
    assert intent.filled_pct == 106.2
    assert buy.overshoot(intent) == (Decimal('154.99'), Decimal('2654.99'))
    buy.answer_overshoot(user.id, intent.id, True, NOW)
    assert intent.status == 'filled' and intent.target_amount_base == Decimal('2654.99')
    assert [r.status for r in _rows(intent)] == ['filled', 'filled']


def test_a_limit_edit_does_not_rejudge_earlier_purchases(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('10000', [{'amount': '10000', 'limit': '10'}],
                                                   decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED + timedelta(days=1), 400, '9.90')  # within the €10 limit
    _resolve(user.id)
    tranche = _rows(intent)[0]
    assert tranche.within_plan_base == Decimal('3960.00')
    change_day = datetime(TODAY.year, TODAY.month, TODAY.day) - timedelta(days=5)
    buy.edit_plan(user.id, intent.id, {'tranches': [{'id': tranche.id, 'amount': '10000', 'limit': '9'}]},
                  change_day)
    assert tranche.limit_value == Decimal('9.0000')
    assert tranche.within_plan_base == Decimal('3960.00')  # judged by the €10 of its day
    _txn(user.id, company.id, 'BUY', TODAY, 100, '9.50')  # after the edit: above the €9 limit
    _resolve(user.id)
    assert tranche.within_plan_base == Decimal('3960.00') and tranche.filled_base == Decimal('4910.00')


def test_edit_plan_changes_open_tranches_with_history(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 500, 10)
    _resolve(user.id)
    t1, t2, t3 = _rows(intent)
    buy.edit_plan(user.id, intent.id, {'tranches': [
        {'id': t1.id, 'amount': '9000'},  # filled: left alone
        {'id': t2.id, 'amount': '5000', 'limit': '8.00'},
        {'id': t3.id, 'skip': True}], 'add': [{'amount': '2500', 'limit': '6.50'}], 'note': 'Q4 numbers'}, NOW)
    rows = _rows(intent)
    assert [(r.seq, r.amount_base, r.status) for r in rows] == [
        (1, Decimal('5000.00'), 'filled'), (2, Decimal('5000.00'), 'waiting'),
        (3, Decimal('7500.00'), 'skipped'), (4, Decimal('2500.00'), 'waiting')]
    assert intent.target_amount_base == Decimal('12500.00')
    fields = sorted(c.field for c in IntentTrancheChange.query.filter_by(intent_id=intent.id))
    assert fields == ['added', 'amount', 'limit', 'skipped']


def test_edit_cannot_go_below_what_is_bought(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 600, 10)  # T1 full, T2 €1,000
    _resolve(user.id)
    t2 = _rows(intent)[1]
    with pytest.raises(IntentError, match='cannot be lower'):
        buy.edit_plan(user.id, intent.id, {'tranches': [{'id': t2.id, 'amount': '500'}]}, NOW)
    with pytest.raises(IntentError, match='bought already'):
        buy.edit_plan(user.id, intent.id, {'tranches': [{'id': t2.id, 'skip': True}]}, NOW)


def test_a_limit_edited_after_a_split_is_stored_in_decision_day_terms(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('7500', [{'amount': '7500', 'limit': '8.50'}],
                                                   decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'SPLIT', DECIDED + timedelta(days=1), 0, 2)
    tranche = _rows(intent)[0]
    buy.edit_plan(user.id, intent.id, {'tranches': [{'id': tranche.id, 'limit': '4.00'}]}, NOW)
    assert tranche.limit_value == Decimal('8.0000')


def test_editing_a_limit_closes_its_buy_zone_episode(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(), NOW)
    tranche = _rows(intent)[1]
    db.session.add(BuyZoneEpisode(user_id=user.id, company_id=company.id, intent_id=intent.id,
                                  tranche_id=tranche.id, opened_at=NOW, limit_value=Decimal('8.5'),
                                  value_at_open=Decimal('8.4'), best_value=Decimal('8.4'),
                                  last_value=Decimal('8.4'), response='pending'))
    db.session.flush()
    buy.edit_plan(user.id, intent.id, {'tranches': [{'id': tranche.id, 'limit': '8.00'}]}, NOW)
    assert BuyZoneEpisode.query.one().close_reason == 'tranche_changed'


# Stop here, cancel, review

def test_stop_here_keeps_the_smaller_size_and_journals(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 600, 10)  # T1 full, T2 €1,000
    _resolve(user.id)
    with pytest.raises(IntentError, match='Say why'):
        buy.stop(user.id, intent.id, ' ', NOW)
    buy.stop(user.id, intent.id, 'Occupancy slipped; enough exposure.', NOW)
    assert intent.status == 'filled'
    assert intent.target_amount_base == Decimal('6000.00')
    assert [r.status for r in _rows(intent)] == ['filled', 'filled', 'skipped']
    entry = JournalEntry.query.one()
    assert entry.title == 'Stopped building HLG.DE' and entry.source == 'buy_intent'
    assert intent.close_entry_id == entry.id


def test_stop_here_with_nothing_bought_is_a_cancel(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(), NOW)
    buy.stop(user.id, intent.id, 'Changed my mind', NOW)
    assert intent.status == 'cancelled'
    assert JournalEntry.query.one().title == 'Cancelled buy plan for HLG.DE'


def test_still_building_sets_the_next_review(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(), NOW)
    buy.still_building(user.id, intent.id, {}, NOW)
    assert intent.review_on == TODAY + timedelta(days=90)
    assert intent.last_reviewed_at is not None


def test_actions_refuse_another_users_plan(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(), NOW)
    other = _make_user('other@example.com')
    with pytest.raises(LookupError):
        buy.cancel(other.id, intent.id, 'no', NOW)


# Views

def test_view_and_company_summary(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan(decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'BUY', DECIDED, 500, 10)
    _update(user.id, company.id, '9.20')
    _resolve(user.id)
    view = buy.views_for(user.id, [company.id], TODAY)[company.id]
    assert view.headline == '€20,000 in 3 tranches'
    assert view.bought_label == '€5,000' and view.to_invest_label == '€15,000'
    assert [r.pill for r in view.tranches] == ['Filled · within plan', 'Waiting', 'Waiting']
    assert view.tranches[1].detail == 'now 8.2% above'
    assert view.markers_label == 'now €9.20; T2 €8.50; T3 €7.50; bought €10.00'
    assert buy.company_summary(user.id, company.id) == \
        f'€20,000 in 3 tranches decided {core.format_day(DECIDED)} · €5,000 bought (25%)'


def test_transaction_notes_carry_the_plan(investor):
    user, company = investor
    _txn(user.id, company.id, 'BUY', DECIDED - timedelta(days=30), 100, 10)
    _update(user.id, company.id, 10)
    buy.create(user.id, company.id, _plan(), NOW)
    note = buy.transaction_notes(user.id, TODAY)[company.id]
    assert [t['room'] for t in note['plan']['tranches']] == [5000.0, 7500.0, 7500.0]
    assert note['plan']['tolerance_pct'] == 1.0
    assert note['sell'] == 'You are building HLG.DE (€0 of €20,000). Stop building first, or sell anyway.'


# Research

def test_research_invest_with_a_sizing_step_creates_the_plan(investor):
    user, company = investor
    project = _make_project(user.id, company.id)
    project.decision, project.decision_confidence = 'invest', 8
    project.decision_date = NOW
    intent = buy.on_research_decision(project, None, _plan(), NOW)
    assert intent.reason_kind == 'research_invest' and intent.research_project_id == project.id
    assert buy.on_research_decision(project, 'invest', {}, NOW) is None  # no sizing: nothing changes
    assert intent.status == 'open'


def test_research_watchlist_with_an_amount_waits_at_the_target(investor):
    user, company = investor
    project = _make_project(user.id, company.id)
    project.decision = 'watchlist'
    project.watch_target_metric, project.watch_target_value, project.watch_target_currency = \
        'price', Decimal('7.90'), 'EUR'
    intent = buy.on_research_decision(project, None, {'watch_amount': '7500'}, NOW)
    assert [(r.amount_base, r.limit_value) for r in _rows(intent)] == [(Decimal('7500.00'), Decimal('7.9000'))]
    assert buy.on_research_decision(project, 'watchlist', {'watch_amount': '7500'}, NOW) is intent
    buy.on_research_decision(project, 'watchlist', {'watch_amount': ''}, NOW)  # amount taken away
    assert intent.status == 'cancelled'


def test_research_pass_closes_this_projects_plan(investor):
    user, company = investor
    project = _make_project(user.id, company.id)
    project.decision = 'invest'
    intent = buy.on_research_decision(project, None, _plan(), NOW)
    project.decision, project.decision_notes = 'pass', 'Too much debt'
    buy.on_research_decision(project, 'invest', {}, NOW)
    assert intent.status == 'cancelled' and intent.close_note == 'Too much debt'


def test_research_pass_closes_a_plan_made_elsewhere(investor):
    """Research results come first: a pass also ends a Decide to add plan."""
    user, company = investor
    manual = buy.create(user.id, company.id, _plan(), NOW)
    project = _make_project(user.id, company.id)
    project.decision, project.decision_notes = 'pass', 'Too much debt'
    buy.on_research_decision(project, None, {}, NOW)
    assert manual.status == 'cancelled' and manual.close_note == 'Too much debt'


def test_a_failed_screening_closes_a_plan_made_elsewhere(investor):
    user, company = investor
    manual = buy.create(user.id, company.id, _plan(), NOW)
    _apply_screening_kill(_make_project(user.id, company.id), 'Debt covenant breach')
    assert manual.status == 'cancelled'


def test_core_resolve_runs_both_sides(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('1000', [{'amount': '1000'}]), NOW)
    _txn(user.id, company.id, 'BUY', TODAY, 100, 10)
    assert core.resolve(user.id, NOW) is True
    assert intent.status == 'filled'
    assert BuyIntent.query.count() == 1 and SellIntent.query.count() == 0


# Review fixes (PR 482)

def _watch_plan(user, company, amount='5000'):
    project = _make_project(user.id, company.id)
    project.decision = 'watchlist'
    project.watch_target_metric, project.watch_target_value, project.watch_target_currency = \
        'price', Decimal('7.90'), 'EUR'
    intent = buy.on_research_decision(project, None, {'watch_amount': amount}, NOW)
    return project, intent


def test_resaving_watchlist_without_the_amount_field_keeps_the_plan(investor):
    user, company = investor
    project, intent = _watch_plan(user, company)
    assert buy.on_research_decision(project, 'watchlist', {'decision': 'watchlist'}, NOW) is intent
    assert intent.status == 'open'


def test_moving_to_watchlist_from_invest_without_an_amount_closes_this_projects_plan(investor):
    user, company = investor
    project = _make_project(user.id, company.id)
    project.decision = 'invest'
    intent = buy.on_research_decision(project, None, _plan(), NOW)
    project.decision = 'watchlist'
    buy.on_research_decision(project, 'invest', {}, NOW)
    assert intent.status == 'cancelled'


def test_moving_to_watchlist_keeps_a_part_bought_plan(investor):
    """Stop here or Cancel plan ends a plan with purchases; a decision change on the summary page does not."""
    user, company = investor
    project = _make_project(user.id, company.id)
    project.decision = 'invest'
    intent = buy.on_research_decision(project, None, _plan(), NOW)
    _txn(user.id, company.id, 'BUY', TODAY, 500, 10)
    _resolve(user.id)
    assert intent.status == 'partial'
    project.decision = 'watchlist'
    buy.on_research_decision(project, 'invest', {}, NOW)  # the summary page: no amount field
    assert intent.status == 'partial'
    assert buy.on_research_decision(project, 'watchlist', {'watch_amount': ''}, NOW) is None
    assert intent.status == 'partial'


def test_market_cap_limits_above_ten_billion(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('7500', [{'amount': '7500', 'limit': '50000000000'}],
                                                   limit_metric='market_cap'), NOW)
    tranche = _rows(intent)[0]
    assert tranche.limit_value == Decimal('50000000000.0000')
    buy.edit_plan(user.id, intent.id, {'tranches': [{'id': tranche.id, 'amount': '8000',
                                                      'limit': buy.edit_context(user.id, intent, TODAY)['rows'][0]['limit']}]}, NOW)
    assert tranche.amount_base == Decimal('8000.00')
    assert IntentTrancheChange.query.filter_by(intent_id=intent.id, field='limit').count() == 0
    with pytest.raises(IntentError, match='too large'):
        buy.create(user.id, _make_company(user.id, ticker='BIG.DE').id,
                   _plan('7500', [{'amount': '7500', 'limit': '1' + '0' * 19}], limit_metric='market_cap'), NOW)


def test_saving_edit_plan_leaves_a_split_adjusted_limit_alone(investor):
    user, company = investor
    intent = buy.create(user.id, company.id, _plan('15000', [{'amount': '7500', 'limit': '100'},
                                                             {'amount': '7500', 'limit': '90'}],
                                                   decided_on=DECIDED.isoformat()), NOW)
    _txn(user.id, company.id, 'SPLIT', DECIDED + timedelta(days=1), 0, 3)
    t1, t2 = _rows(intent)
    db.session.add(BuyZoneEpisode(user_id=user.id, company_id=company.id, intent_id=intent.id, tranche_id=t1.id,
                                  opened_at=NOW, limit_value=Decimal('33.3333'), value_at_open=Decimal('33'),
                                  best_value=Decimal('33'), last_value=Decimal('33'), response='pending'))
    db.session.flush()
    rows = buy.edit_context(user.id, intent, TODAY)['rows']
    assert rows[0]['limit'] == '33.3333'
    buy.edit_plan(user.id, intent.id, {'tranches': [{'id': t1.id, 'amount': '7500', 'limit': rows[0]['limit']},
                                                    {'id': t2.id, 'amount': '8000', 'limit': rows[1]['limit']}]}, NOW)
    assert t1.limit_value == Decimal('100.0000')
    assert BuyZoneEpisode.query.one().closed_at is None
    assert [c.field for c in IntentTrancheChange.query.filter_by(intent_id=intent.id)] == ['amount']


def test_research_never_replaces_a_plan_it_did_not_make(investor):
    user, company = investor
    manual = buy.create(user.id, company.id, _plan(), NOW)
    project = _make_project(user.id, company.id)
    project.decision = 'invest'
    with pytest.raises(IntentError, match='already live'):
        buy.on_research_decision(project, None, _plan(), NOW)
    project.decision = 'watchlist'
    project.watch_target_metric, project.watch_target_value, project.watch_target_currency = \
        'price', Decimal('7.90'), 'EUR'
    with pytest.raises(IntentError, match='already live'):
        buy.on_research_decision(project, 'watchlist', {'watch_amount': '5000'}, NOW)
    buy.on_research_decision(project, 'watchlist', {'watch_amount': ''}, NOW)  # empty: not this project's
    assert manual.status == 'open'


def test_limit_currency_is_the_trading_currency(investor):
    user, company = investor
    adr = _make_company(user.id, name='Formosa Chips', ticker='TSM')
    adr.reporting_currency = 'TWD'
    assert buy.create(user.id, adr.id, _plan(), NOW).price_currency == 'USD'
    fetched = _make_company(user.id, name='Somewhere', ticker='XYZ.QQ')
    intent = buy.create(user.id, fetched.id, _plan(limit_currency='chf'), NOW)
    assert intent.price_currency == 'CHF'


def test_without_the_feature_research_only_closes_plans(investor):
    user, company = investor
    project = _make_project(user.id, company.id)
    project.decision = 'invest'
    assert buy.on_research_decision(project, None, _plan(), NOW, can_create=False) is None
    assert BuyIntent.query.count() == 0


def test_a_failed_screening_closes_the_plan(investor):
    user, company = investor
    project, intent = _watch_plan(user, company)
    _apply_screening_kill(project, 'Debt covenant breach')
    assert intent.status == 'cancelled'
