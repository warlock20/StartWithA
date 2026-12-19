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

"""Buy-zone episodes: the nightly check opens them, purchases and the clock answer them."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app import db
from app.models import BuyZoneEpisode, IntentTranche, JournalEntry
from app.models.portfolio import Transaction
from app.services import watchlist_targets
from app.services.currency_service import CurrencyService
from app.services.intents import buy, buy_zones
from app.services.intents.core import IntentError
from app.utils.time_utils import now_utc
from conftest import _make_company, _make_user

NOW = now_utc()
TODAY = NOW.date()


class FakeService:
    def __init__(self, values):
        self.values = values
        self.calls = []

    def get_watch_metrics(self, ticker):
        self.calls.append(ticker)
        value = self.values.get(ticker)
        if isinstance(value, Exception):
            raise value
        return value


def _metrics(price, currency='EUR'):
    return {'price': price, 'market_cap': None, 'enterprise_value': None, 'currency': currency}


@pytest.fixture
def plan(app_context, monkeypatch):
    """A EUR plan for HLG.DE: €5,000 at market, €7,500 up to €8.50, €7,500 up to €7.50."""
    monkeypatch.setattr(CurrencyService, 'get_exchange_rate', classmethod(
        lambda cls, f, t, d=None, strict=False: Decimal('1')))
    user = _make_user()
    user.base_currency = 'EUR'
    company = _make_company(user.id, name='Hellgrund Logistik AG', ticker='HLG.DE')
    company.reporting_currency = 'EUR'
    intent = buy.create(user.id, company.id, {
        'target': '20000', 'reason_kind': 'add_on_price',
        'tranches': [{'amount': '5000'}, {'amount': '7500', 'limit': '8.50'}, {'amount': '7500', 'limit': '7.50'}]},
        NOW)
    db.session.commit()
    return user, company, intent


def _tranches(intent):
    return IntentTranche.query.filter_by(intent_id=intent.id).order_by(IntentTranche.seq).all()


def _check(values):
    service = FakeService(values)
    counts = watchlist_targets.check_all_targets(service)
    return service, counts


def test_nightly_check_opens_an_episode_per_tranche_reached(plan):
    user, company, intent = plan
    service, counts = _check({'HLG.DE': _metrics(8.4)})
    assert service.calls == ['HLG.DE']
    assert counts['plans_checked'] == 1 and counts['zones_opened'] == 1
    episode = BuyZoneEpisode.query.one()
    assert episode.tranche_id == _tranches(intent)[1].id
    assert episode.response == 'pending' and episode.value_at_open == Decimal('8.4')
    assert _tranches(intent)[1].status == 'in_zone'
    db.session.refresh(intent)
    assert intent.last_value == Decimal('8.4')
    assert [e.id for e in buy_zones.alerting(user.id)] == [episode.id]


def test_one_fetch_is_shared_with_the_watchlist(plan):
    user, company, intent = plan
    service, counts = _check({'HLG.DE': _metrics(9.0)})
    assert service.calls == ['HLG.DE'] and counts['tickers'] == 1
    assert BuyZoneEpisode.query.count() == 0


def test_a_currency_mismatch_or_failed_fetch_skips_the_plan(plan):
    _, counts = _check({'HLG.DE': _metrics(8.4, 'USD')})
    assert counts['plans_skipped'] == 1
    _, counts = _check({'HLG.DE': RuntimeError('down')})
    assert counts['plans_skipped'] == 1
    assert BuyZoneEpisode.query.count() == 0


def test_staying_in_the_zone_updates_the_episode(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    _check({'HLG.DE': _metrics(8.1)})
    episode = BuyZoneEpisode.query.one()
    assert episode.best_value == Decimal('8.1') and episode.last_value == Decimal('8.1')


def test_running_away_closes_the_episode(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    _check({'HLG.DE': _metrics(8.6)})  # above the limit but within 2%: still open
    assert BuyZoneEpisode.query.one().closed_at is None
    _check({'HLG.DE': _metrics(8.8)})
    episode = BuyZoneEpisode.query.one()
    assert episode.response == 'ran_away' and episode.close_reason == 'left_zone'
    assert _tranches(intent)[1].status == 'waiting'


def test_a_purchase_into_the_tranche_answers_bought(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    db.session.add(Transaction(user_id=user.id, company_id=company.id, type='BUY', date=TODAY, quantity=700,
                               currency='EUR', price_per_share=Decimal('8.4'), price_per_share_base=Decimal('8.4'),
                               exchange_rate=Decimal('1'), fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    buy.resolve(user.id, NOW)
    episode = BuyZoneEpisode.query.one()
    assert episode.response == 'bought' and episode.close_reason == 'bought'


def test_no_answer_for_two_weeks_is_ignored(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    buy_zones.resolve(user.id, NOW + timedelta(days=14, minutes=1), {})
    episode = BuyZoneEpisode.query.one()
    assert episode.response == 'ignored' and episode.closed_at is None
    assert [e.id for e in buy_zones.alerting(user.id)] == [episode.id]


def test_not_now_journals_and_asks_again_five_percent_lower(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    episode = BuyZoneEpisode.query.one()
    with pytest.raises(IntentError, match='Say why'):
        buy_zones.not_now(user.id, episode.id, '', NOW)
    buy_zones.not_now(user.id, episode.id, 'Waiting for the Q4 numbers', NOW)
    db.session.commit()
    entry = JournalEntry.query.one()
    assert entry.title == 'Not buying HLG.DE now at €8.40' and entry.source == 'buy_intent'
    assert buy_zones.alerting(user.id) == []
    _check({'HLG.DE': _metrics(8.0)})  # 4.8% lower: not yet
    assert BuyZoneEpisode.query.one().response == 'not_now'
    _check({'HLG.DE': _metrics(7.95)})  # 5.4% lower: ask again
    assert BuyZoneEpisode.query.filter_by(tranche_id=episode.tranche_id).one().response == 'pending'


def test_not_now_refuses_another_user(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    other = _make_user('other@example.com')
    with pytest.raises(LookupError):
        buy_zones.not_now(other.id, BuyZoneEpisode.query.one().id, 'no', NOW)


def test_closing_the_plan_closes_its_episodes(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    buy.cancel(user.id, intent.id, 'Changed my mind', NOW)
    assert BuyZoneEpisode.query.one().close_reason == 'intent_closed'
    _, counts = _check({'HLG.DE': _metrics(8.0)})
    assert counts['tickers'] == 0


def test_a_plan_at_market_only_is_not_checked(app_context, monkeypatch):
    monkeypatch.setattr(CurrencyService, 'get_exchange_rate', classmethod(
        lambda cls, f, t, d=None, strict=False: Decimal('1')))
    user = _make_user()
    user.base_currency = 'EUR'
    company = _make_company(user.id, ticker='ABC.DE')
    company.reporting_currency = 'EUR'
    buy.create(user.id, company.id, {'target': '1000', 'reason_kind': 'rebalance'}, NOW)
    db.session.commit()
    service, counts = _check({})
    assert service.calls == [] and counts['tickers'] == 0


def _buy(user, company, amount_eur, price, on=None):
    db.session.add(Transaction(user_id=user.id, company_id=company.id, type='BUY', date=on or TODAY,
                               quantity=int(Decimal(amount_eur) / Decimal(price)), currency='EUR',
                               price_per_share=Decimal(price), price_per_share_base=Decimal(price),
                               exchange_rate=Decimal('1'), fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()


def test_a_purchase_into_an_earlier_tranche_is_asked_about_not_taken_as_the_answer(plan):
    """Tranches fill in order: a purchase made for tranche 2's zone may land in the at-market tranche 1,
    or may be a top-up for another reason. The alert asks which."""
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    episode = BuyZoneEpisode.query.one()
    _buy(user, company, '4200', '8.40')  # all of it into tranche 1, none reaches tranche 2
    buy.resolve(user.id, NOW)
    assert episode.response == 'pending' and [e.id for e in buy_zones.alerting(user.id)] == [episode.id]
    [alert] = buy.zone_alerts(user.id, TODAY)
    assert alert.elsewhere == ('Since the price got here you bought €4,200 for this plan, last on '
                               f'{buy_zones.format_day(TODAY)}. Tranches fill in order, so it went to tranche 1, '
                               'not this one. Was that your answer to this buy zone?')

    buy.answer_zone(user.id, intent.id, NOW)
    db.session.commit()
    db.session.refresh(episode)
    assert episode.response == 'bought' and episode.closed_at is None  # answered, still in the zone
    assert episode.answered_value == Decimal('8.4')
    assert buy_zones.alerting(user.id) == [] and buy.zone_alerts(user.id, TODAY) == []
    _check({'HLG.DE': _metrics(8.0)})  # 4.8% lower: not asked again yet
    assert buy_zones.alerting(user.id) == []
    _check({'HLG.DE': _metrics(7.95)})  # 5.4% below the close it was answered at: the tranche is still to buy
    db.session.refresh(episode)
    assert episode.response == 'pending' and episode.closed_at is None
    [alert] = buy.zone_alerts(user.id, TODAY)
    assert alert.elsewhere is None  # the purchase already answered once is not asked about again
    with pytest.raises(IntentError, match='Nothing was bought'):
        buy.answer_zone(user.id, intent.id, NOW)

    _buy(user, company, '3000', '7.95')  # €800 tops up tranche 1, the rest reaches tranche 2
    buy.resolve(user.id, NOW)
    db.session.refresh(episode)
    assert episode.response == 'bought' and episode.close_reason == 'bought'


def test_answering_needs_a_purchase_since_the_zone_opened(plan):
    user, company, intent = plan
    _buy(user, company, '4200', '8.40', on=TODAY - timedelta(days=3))  # before the price got here
    db.session.commit()
    _check({'HLG.DE': _metrics(8.4)})
    [alert] = buy.zone_alerts(user.id, TODAY)
    assert alert.elsewhere is None
    with pytest.raises(IntentError, match='Nothing was bought'):
        buy.answer_zone(user.id, intent.id, NOW)
    assert BuyZoneEpisode.query.one().response == 'pending'


def test_an_answered_alert_asks_again_after_the_price_left_the_zone(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    _buy(user, company, '4200', '8.40')
    buy.resolve(user.id, NOW)
    buy.answer_zone(user.id, intent.id, NOW)
    db.session.commit()
    _check({'HLG.DE': _metrics(9.0)})  # ran clear of the limit
    episode = BuyZoneEpisode.query.one()
    assert episode.response == 'bought' and episode.close_reason == 'left_zone'
    _check({'HLG.DE': _metrics(8.4)})  # back in a later week: a new question
    assert [e.response for e in buy_zones.alerting(user.id)] == ['pending']


def test_a_top_up_of_another_tranche_does_not_answer_the_alert(plan):
    user, company, intent = plan
    _check({'HLG.DE': _metrics(8.4)})
    episode = BuyZoneEpisode.query.one()
    buy_zones.not_now(user.id, episode.id, 'Q4 numbers first', NOW)
    _buy(user, company, '1000', '8.40')  # goes into tranche 1 (at market)
    buy.resolve(user.id, NOW)
    db.session.refresh(episode)
    assert episode.closed_at is None and episode.response == 'not_now'


def test_a_purchase_into_the_tranche_answers_it_and_not_now_carries_over(plan):
    user, company, intent = plan
    _buy(user, company, '5000', '8.40')  # tranche 1 full
    db.session.commit()
    _check({'HLG.DE': _metrics(8.4)})
    episode = BuyZoneEpisode.query.one()
    buy_zones.not_now(user.id, episode.id, 'Waiting for Q4', NOW)
    _buy(user, company, '2100', '8.40')  # part of tranche 2
    buy.resolve(user.id, NOW)
    db.session.commit()
    db.session.refresh(episode)
    assert episode.response == 'bought'
    _check({'HLG.DE': _metrics(8.3)})  # back in the zone, not 5% below the Not now: still not now
    reopened = BuyZoneEpisode.query.filter(BuyZoneEpisode.closed_at.is_(None)).one()
    assert reopened.response == 'not_now'
    assert buy_zones.alerting(user.id) == []


def test_a_purchase_after_being_asked_again_is_not_overruled_by_the_old_not_now(plan):
    user, company, intent = plan
    _buy(user, company, '5040', '8.40')  # tranche 1 full
    db.session.commit()
    _check({'HLG.DE': _metrics(8.4)})
    episode = BuyZoneEpisode.query.one()
    buy_zones.not_now(user.id, episode.id, 'Waiting for Q4', NOW)
    db.session.commit()
    _check({'HLG.DE': _metrics(7.95)})  # 5.4% below the Not now: asked again
    db.session.refresh(episode)
    assert episode.response == 'pending' and episode.not_now_value is None
    _buy(user, company, '2100', '7.95')  # the answer this time: part of tranche 2
    buy.resolve(user.id, NOW)
    db.session.commit()
    db.session.refresh(episode)
    assert episode.response == 'bought' and episode.close_reason == 'bought'
    _check({'HLG.DE': _metrics(8.0)})  # in the zone again, above 7.98: the old no must not come back
    reopened = BuyZoneEpisode.query.filter(BuyZoneEpisode.closed_at.is_(None)).one()
    assert reopened.response == 'pending'
    assert [e.id for e in buy_zones.alerting(user.id)] == [reopened.id]
