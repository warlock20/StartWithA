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

"""Currencies on trades: exchange rates by date, no made-up rate, the form's currency, oversells."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app import db
from app.models import DecisionJournal, User
from app.models.portfolio import (ExchangeRate, PortfolioPosition, Transaction,
                                  update_portfolio_position_for_company)
from app.services.currency_service import CurrencyService, ExchangeRateUnavailable
from app.services.intelligence_engine import IntelligenceEngine
from app.services.intents import buy as buy_intents
from app.services.price_service import PriceService
from app.services.transaction_service import TransactionService
from app.utils.time_utils import now_utc
from conftest import _make_company

TODAY = now_utc().date()
PAST = TODAY - timedelta(days=90)
JSON = {'Content-Type': 'application/json'}


@pytest.fixture
def fx(monkeypatch):
    """Fake provider calls: {'today': rate or Exception, 'history': {date: rate}}; logs each call."""
    state = {'today': Decimal('1.10'), 'history': {}, 'calls': []}

    def current(cls, f, t):
        state['calls'].append(('today', f, t))
        if isinstance(state['today'], Exception):
            raise state['today']
        return state['today']

    def historical(cls, f, t, on):
        state['calls'].append(('history', f, t, on))
        if on not in state['history']:
            raise ValueError('no data')
        return state['history'][on]

    monkeypatch.setattr(CurrencyService, 'fetch_exchange_rate_from_api', classmethod(current))
    monkeypatch.setattr(CurrencyService, 'fetch_historical_exchange_rate', classmethod(historical))
    return state


@pytest.fixture
def chf_holder(client_logged_in, fx):
    """A EUR investor who bought 100 TIBN.SW in CHF 200 days ago."""
    client, uid = client_logged_in
    db.session.get(User, uid).base_currency = 'EUR'
    company = _make_company(uid, name='Bergbahnen Titlis', ticker='TIBN.SW')
    db.session.add(Transaction(
        user_id=uid, company_id=company.id, type='BUY', date=TODAY - timedelta(days=200), quantity=100,
        currency='CHF', price_per_share=Decimal('40'), price_per_share_base=Decimal('42'),
        exchange_rate=Decimal('1.05'), fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(company.id, uid)
    db.session.commit()
    return client, uid, company


def _sell(uid, company, **kw):
    form = {'type': 'SELL', 'company_id': str(company.id), 'date': TODAY.isoformat(), 'quantity': '40',
            'price_per_share': '38.50', 'fees': '0', 'currency': 'CHF'}
    form.update(kw)
    return TransactionService.create_transaction(user_id=uid, form_data=form, user_base_currency='EUR')


# Exchange rates

def test_a_past_date_gets_that_days_rate_and_caches_it_there(app_context, fx):
    fx['history'][PAST] = Decimal('1.04')
    assert CurrencyService.get_exchange_rate('CHF', 'EUR', PAST) == Decimal('1.04')
    assert fx['calls'] == [('history', 'CHF', 'EUR', PAST)]  # never today's rate
    cached = ExchangeRate.query.filter_by(from_currency='CHF', to_currency='EUR', date=PAST).one()
    assert cached.rate == Decimal('1.04')


def test_today_gets_the_current_rate(app_context, fx):
    assert CurrencyService.get_exchange_rate('chf', 'eur') == Decimal('1.10')
    assert fx['calls'] == [('today', 'CHF', 'EUR')]


def test_a_failed_fetch_takes_the_nearest_earlier_cached_rate(app_context, fx):
    CurrencyService.cache_exchange_rate('CHF', 'EUR', Decimal('1.03'), PAST - timedelta(days=3))
    CurrencyService.cache_exchange_rate('CHF', 'EUR', Decimal('1.20'), PAST + timedelta(days=1))  # later: not used
    db.session.flush()
    assert CurrencyService.get_exchange_rate('CHF', 'EUR', PAST, strict=True) == Decimal('1.03')


def test_no_rate_at_all_raises_when_strict_and_falls_back_to_one_otherwise(app_context, fx):
    fx['today'] = RuntimeError('provider down')
    CurrencyService.cache_exchange_rate('JPY', 'EUR', Decimal('0.006'), TODAY - timedelta(days=30))  # too old
    db.session.flush()
    with pytest.raises(ExchangeRateUnavailable, match='JPY to EUR'):
        CurrencyService.get_exchange_rate('JPY', 'EUR', strict=True)
    assert CurrencyService.get_exchange_rate('JPY', 'EUR') == Decimal('1.0')


def test_ticker_suffixes_and_the_currency_list():
    assert CurrencyService.detect_currency_from_ticker('PETR4.SA') == 'BRL'  # São Paulo, not Saudi
    assert CurrencyService.detect_currency_from_ticker('2222.SR') == 'SAR'
    assert CurrencyService.detect_currency_from_ticker('D05.SI') == 'SGD'
    codes = [code for code, _, _ in CurrencyService.currency_options()]
    assert codes[:3] == ['USD', 'EUR', 'GBP']
    assert {'BRL', 'SGD', 'PLN', 'CHF'} <= set(codes)


# Recording a trade

def test_a_trade_is_refused_rather_than_saved_at_a_made_up_rate(chf_holder, fx):
    _, uid, company = chf_holder
    fx['today'] = RuntimeError('provider down')
    result = _sell(uid, company)
    assert not result.success
    assert 'CHF to EUR exchange rate' in result.error
    assert Transaction.query.filter_by(type='SELL').count() == 0


def test_an_unknown_currency_is_refused(chf_holder):
    _, uid, company = chf_holder
    result = _sell(uid, company, currency='XXX')
    assert not result.success
    assert result.error == 'Choose a currency from the list.'


def test_a_backdated_sale_uses_that_days_rate(chf_holder, fx):
    _, uid, company = chf_holder
    fx['history'][PAST] = Decimal('1.04')
    result = _sell(uid, company, date=PAST.isoformat())
    assert result.success, result.error
    sale = Transaction.query.filter_by(type='SELL').one()
    assert sale.exchange_rate == Decimal('1.04')
    assert sale.price_per_share_base == Decimal('38.50') * Decimal('1.04')


def test_the_sell_journal_uses_the_trade_currency(chf_holder):
    _, uid, company = chf_holder
    assert _sell(uid, company).success
    journal = DecisionJournal.query.filter_by(decision_type='SELL').one()
    assert journal.investment_thesis == 'Selling 40 shares at CHF38.50'


def test_a_sale_in_another_currency_than_the_earlier_trades_warns(chf_holder):
    _, uid, company = chf_holder
    same = _sell(uid, company, quantity='10')
    assert same.success, same.error
    assert not any('You traded' in str(w) for w in same.warnings)
    result = _sell(uid, company, currency='EUR')
    assert result.success, result.error
    assert any('You traded TIBN.SW in CHF before; this sale is recorded in EUR' in str(w) for w in result.warnings)


def test_a_sale_dated_before_the_buy_is_refused(chf_holder, fx):
    _, uid, company = chf_holder
    day = TODAY - timedelta(days=300)
    fx['history'][day] = Decimal('1.04')
    result = _sell(uid, company, date=day.isoformat())
    assert not result.success
    assert result.error == (f'You held 0 shares of TIBN.SW on {day.day} {day.strftime("%b %Y")}, '
                            'so you cannot sell 40.')
    assert Transaction.query.filter_by(type='SELL').count() == 0


def test_a_backdated_sale_before_a_later_full_sale_names_the_later_sale(chf_holder, fx):
    _, uid, company = chf_holder
    later = TODAY - timedelta(days=10)
    fx['history'][later] = Decimal('1.05')
    fx['history'][PAST] = Decimal('1.04')
    # Buy 20 more today: 120 held, then the 100-share sale 10 days ago leaves 0 until today's buy
    db.session.add(Transaction(
        user_id=uid, company_id=company.id, type='BUY', date=TODAY, quantity=20, currency='CHF',
        price_per_share=Decimal('38'), price_per_share_base=Decimal('40'), exchange_rate=Decimal('1.05'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(company.id, uid)
    db.session.commit()
    assert _sell(uid, company, date=later.isoformat(), quantity='100').success  # 20 held today
    result = _sell(uid, company, date=PAST.isoformat(), quantity='10')  # 10 <= 20 held today
    assert not result.success
    day, sale_day = PAST, later
    assert result.error == (f'Selling 10 shares of TIBN.SW on {day.day} {day.strftime("%b %Y")} would leave '
                            f'too few shares for your sale of 100 on {sale_day.day} {sale_day.strftime("%b %Y")}.')


def test_the_live_concentration_check_values_the_buy_in_the_base_currency(chf_holder, monkeypatch):
    client, uid, company = chf_holder
    seen = []
    monkeypatch.setattr(IntelligenceEngine, 'check_buy_transaction',
                        lambda self, company_id, amount: seen.append(amount) or [])
    response = client.post('/portfolio/api/check-warnings', headers=JSON, json={
        'company_id': company.id, 'transaction_type': 'BUY', 'quantity': 10, 'price_per_share': 40,
        'currency': 'CHF'})
    assert response.status_code == 200
    assert seen == [pytest.approx(440.0)]  # 400 CHF at 1.10


# The form

def test_the_form_starts_at_the_currency_of_earlier_trades(chf_holder):
    client, uid, company = chf_holder
    db.session.get(User, uid).subscription_tier = 'pro'
    other = _make_company(uid, name='Petrobras', ticker='PETR4.SA')
    db.session.commit()
    html = client.get(f'/portfolio/transaction/add?company_id={company.id}&type=SELL').get_data(as_text=True)
    assert 'data-currency="CHF"\n                                data-currency-source="trades"' in html
    assert f'value="{other.id}"' in html
    assert 'data-currency="BRL"\n                                data-currency-source="ticker"' in html
    assert '<option value="BRL" >BRL - Brazilian Real (R$)</option>' in html
    assert '(in your base currency, EUR)' in html
    assert 'TICKER_CURRENCY_MAP' not in html


def test_editing_a_note_keeps_the_recorded_rate(chf_holder, fx):
    client, uid, company = chf_holder
    buy = Transaction.query.filter_by(type='BUY').one()
    response = client.post(f'/portfolio/transaction/{buy.id}/edit', data={
        'date': buy.date.isoformat(), 'quantity': '100', 'price_per_share': '40', 'fees': '0', 'notes': 'Note'})
    assert response.status_code == 302
    db.session.expire_all()
    buy = db.session.get(Transaction, buy.id)
    assert buy.notes == 'Note'
    assert buy.exchange_rate == Decimal('1.05')  # not today's 1.10
    assert fx['calls'] == []


class _NanHistory:
    def get_historical_price(self, ticker, on):
        return float('nan')


def test_a_nan_closing_rate_is_never_cached_or_used(app_context, monkeypatch):
    monkeypatch.setattr(CurrencyService, '_provider', staticmethod(lambda: _NanHistory()))
    with pytest.raises(ExchangeRateUnavailable):
        CurrencyService.get_exchange_rate('CHF', 'EUR', PAST, strict=True)
    assert ExchangeRate.query.count() == 0


def test_a_nan_current_rate_is_never_cached_or_used(app_context, fx):
    fx['today'] = Decimal('NaN')
    with pytest.raises(ExchangeRateUnavailable):
        CurrencyService.get_exchange_rate('CHF', 'EUR', strict=True)
    assert ExchangeRate.query.count() == 0


@pytest.mark.parametrize('ticker, currency', [
    ('7K6.F', 'EUR'), ('SAP.DE', 'EUR'), ('AMR.BE', 'EUR'), ('AMR.MU', 'EUR'), ('AMR.SG', 'EUR'),
    ('AMR', 'USD'), ('BRK.B', 'USD'), ('BP.L', 'GBP')])
def test_the_ticker_names_the_currency_it_trades_in(ticker, currency):
    assert CurrencyService.detect_currency_from_ticker(ticker) == currency


def test_a_price_refresh_sets_the_position_currency_to_the_quote_s(chf_holder, monkeypatch):
    """A position stored in the reporting currency takes the currency its price is quoted in."""
    client, uid, company = chf_holder
    position = PortfolioPosition.query.filter_by(user_id=uid, company_id=company.id).one()
    position.currency = 'USD'
    db.session.flush()
    monkeypatch.setattr(PriceService, 'get_current_price_with_currency',
                        staticmethod(lambda ticker: {'price': 41.5, 'currency': 'CHF'}))
    assert PriceService.update_position_price(position, force=True)
    assert (position.currency, position.current_price) == ('CHF', Decimal('41.5'))


def test_a_new_position_takes_the_listing_s_currency_not_the_reporting_one(client_logged_in, fx):
    client, uid = client_logged_in
    company = _make_company(uid, name='Alpha Metallurgical Resources', ticker='7K6.F')
    company.reporting_currency = 'USD'
    db.session.add(Transaction(
        user_id=uid, company_id=company.id, type='BUY', date=PAST, quantity=10, currency='EUR',
        price_per_share=Decimal('120'), price_per_share_base=Decimal('120'), exchange_rate=Decimal('1'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(company.id, uid)
    assert PortfolioPosition.query.filter_by(user_id=uid, company_id=company.id).one().currency == 'EUR'


def test_an_unknown_exchange_keeps_the_reporting_currency(client_logged_in, fx):
    """OPAP.AT: .AT is not in the ticker map, so the reporting currency beats the USD default."""
    client, uid = client_logged_in
    assert CurrencyService.known_ticker_currency('OPAP.AT') is None
    assert CurrencyService.detect_currency_from_ticker('OPAP.AT') == 'USD'
    company = _make_company(uid, name='OPAP', ticker='OPAP.AT')
    company.reporting_currency = 'EUR'
    assert buy_intents.limit_currency(company, None) == 'EUR'
    db.session.add(Transaction(
        user_id=uid, company_id=company.id, type='BUY', date=PAST, quantity=10, currency='EUR',
        price_per_share=Decimal('15'), price_per_share_base=Decimal('15'), exchange_rate=Decimal('1'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(company.id, uid)
    assert PortfolioPosition.query.filter_by(user_id=uid, company_id=company.id).one().currency == 'EUR'
