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

"""Building up on the Checkpoints page: the routes, the card, the lane items, the metric."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app import db
from app.models import BuyIntent, BuyZoneEpisode, IntentTranche, JournalEntry, ResearchProject, User
from app.models.portfolio import PortfolioPosition, Transaction, update_portfolio_position_for_company
from app.services.currency_service import CurrencyService
from app.services.intents import buy
from app.utils.time_utils import now_utc
from conftest import _make_company, _make_project, _make_user

NOW = now_utc()
TODAY = NOW.date()
JSON = {'Content-Type': 'application/json'}
PLAN = {'target': '20000', 'reason_kind': 'add_on_price',
        'tranches': [{'amount': '5000'}, {'amount': '7500', 'limit': '8.50'}, {'amount': '7500', 'limit': '7.50'}]}


@pytest.fixture
def pro(client_logged_in, monkeypatch):
    """A pro EUR investor holding 500 HLG.DE bought at €10, now €9.20, with €20,000 cash."""
    monkeypatch.setattr(CurrencyService, 'get_exchange_rate', classmethod(
        lambda cls, f, t, d=None, strict=False: Decimal('1')))
    client, uid = client_logged_in
    user = db.session.get(User, uid)
    user.subscription_tier = 'pro'
    user.base_currency = 'EUR'
    user.cash_balance = Decimal('20000')
    company = _make_company(uid, name='Hellgrund Logistik AG', ticker='HLG.DE')
    company.reporting_currency = 'EUR'
    db.session.add(Transaction(
        user_id=uid, company_id=company.id, type='BUY', date=TODAY - timedelta(days=30), quantity=500,
        currency='EUR', price_per_share=Decimal('10'), price_per_share_base=Decimal('10'),
        exchange_rate=Decimal('1'), fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(company.id, uid)
    position = PortfolioPosition.query.filter_by(user_id=uid, company_id=company.id).one()
    position.currency = 'EUR'
    position.current_price = Decimal('9.20')
    position.current_value = position.current_value_base = Decimal('4600.00')
    db.session.commit()
    return client, uid, company.id


def _post(client, url, body):
    return client.post(url, json=body, headers=JSON)


def _page(client):
    response = client.get('/portfolio/checkpoints?tab=positions')
    assert response.status_code == 200
    return response.get_data(as_text=True)


def _create(client, company_id, **kw):
    body = dict(PLAN, company_id=company_id)
    body.update(kw)
    return _post(client, '/portfolio/buy-intents', body)


def test_decide_to_add_then_edit_stop(pro):
    client, uid, cid = pro
    html = _page(client)
    assert 'Decide to add' in html and 'id="bp-add-%d"' % cid in html
    response = _create(client, cid)
    assert response.status_code == 200, response.get_json()
    intent_id = response.get_json()['data']['intent_id']

    html = _page(client)
    assert 'Building up' in html
    assert '€20,000 in 3 tranches' in html
    assert 'id="bp-add-%d"' % cid not in html  # one live intent per company
    assert 'Pending trades' in html and '1 building · €20,000 to invest' in html

    t1, t2, t3 = IntentTranche.query.filter_by(intent_id=intent_id).order_by(IntentTranche.seq).all()
    response = _post(client, f'/portfolio/buy-intents/{intent_id}/edit',
                     {'tranches': [{'id': t3.id, 'skip': True}], 'add': [], 'note': ''})
    assert response.status_code == 200, response.get_json()
    db.session.expire_all()
    assert db.session.get(BuyIntent, intent_id).target_amount_base == Decimal('12500.00')

    response = _post(client, f'/portfolio/buy-intents/{intent_id}/stop', {'reason': ''})
    assert response.status_code == 400
    response = _post(client, f'/portfolio/buy-intents/{intent_id}/stop', {'reason': 'Enough for now'})
    assert response.status_code == 200
    db.session.expire_all()
    assert db.session.get(BuyIntent, intent_id).status == 'cancelled'  # nothing bought: a cancel


def test_a_purchase_shows_in_the_tranche_table(pro):
    client, uid, cid = pro
    intent_id = _create(client, cid).get_json()['data']['intent_id']
    db.session.add(Transaction(
        user_id=uid, company_id=cid, type='BUY', date=TODAY, quantity=500, currency='EUR',
        price_per_share=Decimal('10'), price_per_share_base=Decimal('10'), exchange_rate=Decimal('1'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.commit()
    html = _page(client)
    assert 'Filled · within plan' in html
    assert '€5,000</strong> of €20,000 bought' in html
    assert 'now 8.2% above' in html
    assert db.session.get(BuyIntent, intent_id).status == 'partial'


def test_buy_zone_item_and_not_now(pro):
    client, uid, cid = pro
    intent_id = _create(client, cid).get_json()['data']['intent_id']
    tranche = IntentTranche.query.filter_by(intent_id=intent_id, seq=2).one()
    episode = BuyZoneEpisode(user_id=uid, company_id=cid, intent_id=intent_id, tranche_id=tranche.id,
                             opened_at=NOW, limit_value=Decimal('8.5'), value_at_open=Decimal('8.4'),
                             best_value=Decimal('8.4'), last_value=Decimal('8.4'), response='pending')
    db.session.add(episode)
    db.session.commit()
    html = _page(client)
    assert 'In your buy zone' in html
    assert 'Closed at €8.40, inside your €8.50 limit for tranche 2 (€7,500)' in html
    assert 'cash €20,000' in html
    assert 'We&#39;ll ask again if it closes below €7.98' in html
    response = _post(client, f'/portfolio/buy-zones/{episode.id}/not-now', {'reason': 'Q4 numbers first'})
    assert response.status_code == 200, response.get_json()
    assert JournalEntry.query.filter_by(source='buy_intent').count() == 1
    assert 'In your buy zone' not in _page(client)


def test_buy_zone_item_asks_whether_a_purchase_elsewhere_was_the_answer(pro):
    client, uid, cid = pro
    intent_id = _create(client, cid).get_json()['data']['intent_id']
    tranche = IntentTranche.query.filter_by(intent_id=intent_id, seq=2).one()
    episode = BuyZoneEpisode(user_id=uid, company_id=cid, intent_id=intent_id, tranche_id=tranche.id,
                             opened_at=NOW, limit_value=Decimal('8.5'), value_at_open=Decimal('8.4'),
                             best_value=Decimal('8.4'), last_value=Decimal('8.4'), response='pending')
    db.session.add(episode)
    db.session.add(Transaction(
        user_id=uid, company_id=cid, type='BUY', date=TODAY, quantity=500, currency='EUR',
        price_per_share=Decimal('8.4'), price_per_share_base=Decimal('8.4'), exchange_rate=Decimal('1'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.commit()
    html = _page(client)
    assert 'In your buy zone' in html
    assert 'so it went to tranche 1, not this one. Was that your answer to this buy zone?' in html
    assert f'/portfolio/buy-intents/{intent_id}/zone-answered' in html
    assert 'Yes, that was my answer' in html
    response = _post(client, f'/portfolio/buy-intents/{intent_id}/zone-answered', {})
    assert response.status_code == 200, response.get_json()
    db.session.expire_all()
    episode = db.session.get(BuyZoneEpisode, episode.id)
    assert episode.response == 'bought' and episode.closed_at is None
    assert 'In your buy zone' not in _page(client)
    response = _post(client, f'/portfolio/buy-intents/{intent_id}/zone-answered', {})
    assert response.status_code == 400  # nothing waits for an answer any more


def test_review_and_overshoot_items(pro):
    client, uid, cid = pro
    intent_id = _create(client, cid, target='2000', tranches=[{'amount': '2000'}],
                        review_on=TODAY.isoformat()).get_json()['data']['intent_id']
    html = _page(client)
    assert 'Still building? Plan decided' in html
    db.session.add(Transaction(
        user_id=uid, company_id=cid, type='BUY', date=TODAY, quantity=250, currency='EUR',
        price_per_share=Decimal('10'), price_per_share_base=Decimal('10'), exchange_rate=Decimal('1'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.commit()
    html = _page(client)
    assert 'You bought €2,500 of a €2,000 plan. Raise the target to €2,500?' in html
    response = _post(client, f'/portfolio/buy-intents/{intent_id}/overshoot', {'raise': True})
    assert response.status_code == 200, response.get_json()
    assert 'Raise the target' not in _page(client)


def test_research_decision_creates_a_plan(pro):
    client, uid, cid = pro
    project = _make_project(uid, cid)
    db.session.commit()
    response = client.post(f'/research/workflow/projects/{project.id}/save-decision', data={
        'decision': 'invest', 'confidence': '8', 'target': '6000',
        'tranches': '[{"amount": "6000", "limit": ""}]'},
        headers={'Content-Type': 'application/x-www-form-urlencoded'})
    assert response.status_code == 200, response.get_data(as_text=True)
    intent = BuyIntent.query.one()
    assert intent.research_project_id == project.id and intent.reason_kind == 'research_invest'
    response = client.post(f'/research/workflow/projects/{project.id}/save-decision', data={
        'decision': 'invest', 'target': '1000', 'tranches': '[{"amount": "999"}]'},
        headers={'Content-Type': 'application/x-www-form-urlencoded'})
    assert response.status_code == 400
    assert 'add up to' in response.get_json()['message']


def test_summary_page_shows_the_sizing_step(pro):
    client, uid, cid = pro
    project = _make_project(uid, cid)
    db.session.commit()
    html = client.get(f'/research/workflow/projects/{project.id}/summary').get_data(as_text=True)
    assert 'id="summaryBuyPlan"' in html and 'saving creates your buy plan' in html


def test_summary_page_warns_which_plan_a_save_closes(pro):
    """Pass closes any live plan; Watchlist only this research's, while nothing is bought."""
    client, uid, cid = pro
    project = _make_project(uid, cid)
    project.decision = 'invest'
    plan = buy.on_research_decision(project, None, {'target': '6000'}, NOW)
    db.session.commit()
    html = client.get(f'/research/workflow/projects/{project.id}/summary').get_data(as_text=True)
    assert '<p class="bp-pass-note" data-bp-pass-note' in html and 'data-bp-watchlist-note hidden>' in html
    buy.cancel(uid, plan.id, 'Changed my mind', NOW)
    buy.create(uid, cid, {'target': '6000', 'reason_kind': 'rebalance'}, NOW)  # Decide to add
    db.session.commit()
    html = client.get(f'/research/workflow/projects/{project.id}/summary').get_data(as_text=True)
    assert 'Buy plan:' in html
    assert '<p class="bp-pass-note" data-bp-pass-note' in html and 'data-bp-watchlist-note hidden>' not in html


def _watch_project(uid, cid):
    project = _make_project(uid, cid)
    project.decision = 'watchlist'
    project.watch_reason = 'valuation_too_high'
    db.session.commit()
    return project


def test_set_target_with_an_amount_makes_a_plan_and_editing_keeps_it(pro):
    client, uid, cid = pro
    project = _watch_project(uid, cid)
    form = {'target_metric': 'price', 'target_value': '7.90', 'target_currency': 'EUR', 'watch_amount': '7500'}
    response = client.post(f'/research/workflow/projects/{project.id}/watch-target', data=form)
    assert response.status_code == 302
    intent = BuyIntent.query.one()
    assert IntentTranche.query.filter_by(intent_id=intent.id).one().limit_value == Decimal('7.9000')
    html = client.get('/research/workflow/my-projects').get_data(as_text=True)
    assert '"buy_plan_state": "waiting"' in html
    assert '"buy_plan_text": "Waiting for \\u20ac7.90 \\u00b7 16.5% above \\u00b7 \\u20ac7,500"' in html

    # The same amount with a new target: the plan follows (a new plan, the old one superseded)
    form['target_value'] = '7.50'
    client.post(f'/research/workflow/projects/{project.id}/watch-target', data=form)
    live = buy.live_for(uid, [cid])[cid]
    assert IntentTranche.query.filter_by(intent_id=live.id).one().limit_value == Decimal('7.5000')

    # The amount removed: no plan, a plain target
    form['watch_amount'] = ''
    client.post(f'/research/workflow/projects/{project.id}/watch-target', data=form)
    assert buy.live_for(uid, [cid]) == {}


def test_company_page_shows_the_plan_when_not_held(pro):
    client, uid, cid = pro
    other = _make_company(uid, name='Travemünde Hafen AG', ticker='TRV.DE')
    other.reporting_currency = 'EUR'
    db.session.commit()
    _create(client, other.id, target='12000',
            tranches=[{'amount': '6000', 'limit': '24'}, {'amount': '6000', 'limit': '21'}])
    html = client.get(f'/companies/{other.id}').get_data(as_text=True)
    assert 'id="buy-plan"' in html
    assert '€12,000 in 2 tranches decided' in html
    assert 'id="bp-edit-company"' in html and 'js/buy-plan-actions.js' in html


def test_company_page_shows_one_line_when_held(pro):
    client, uid, cid = pro
    _create(client, cid)
    html = client.get(f'/companies/{cid}').get_data(as_text=True)
    assert 'Held · building up' in html and 'Change or cancel' in html
    assert 'id="bp-edit-company"' not in html


def test_add_transaction_carries_the_plan(pro):
    client, uid, cid = pro
    _create(client, cid)
    html = client.get(f'/portfolio/transaction/add?company_id={cid}&type=BUY').get_data(as_text=True)
    assert 'id="buy-plan-note"' in html
    assert '"tolerance_pct": 1.0' in html
    assert 'You are building HLG.DE' in html



def test_needs_action_edit_plan_opens_the_positions_tab(pro):
    client, uid, cid = pro
    _create(client, cid, review_on=TODAY.isoformat())
    html = client.get('/portfolio/checkpoints?tab=action').get_data(as_text=True)
    assert f'/portfolio/checkpoints?tab=positions&amp;edit_plan={cid}#cp-card-{cid}' in html


def test_summary_page_offers_a_new_plan_once_its_own_has_closed(pro):
    """Decide to add is only on held positions: for any company the summary page is a way to a new plan."""
    client, uid, cid = pro
    project = _make_project(uid, cid)
    project.decision = 'invest'
    db.session.commit()
    intent = buy.on_research_decision(project, None, dict(PLAN), NOW)
    buy.cancel(uid, intent.id, 'Changed my mind', NOW)
    db.session.commit()
    html = client.get(f'/research/workflow/projects/{project.id}/summary').get_data(as_text=True)
    assert 'id="summaryBuyPlan"' in html
    assert 'The buy plan from this research was cancelled' in html and 'Enter a target below' in html
    # Saving Invest again with no target starts nothing; with one, a new plan from this research
    response = client.post(f'/research/workflow/projects/{project.id}/save-decision',
                           data={'decision': 'invest', 'decision_notes': 'Still a buy'},
                           headers={'Content-Type': 'application/x-www-form-urlencoded'})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert buy.live_for(uid, [cid]) == {}
    response = client.post(f'/research/workflow/projects/{project.id}/save-decision',
                           data={'decision': 'invest', 'target': '6000',
                                 'tranches': '[{"amount": "6000", "limit": "8.00"}]'},
                           headers={'Content-Type': 'application/x-www-form-urlencoded'})
    assert response.status_code == 200, response.get_data(as_text=True)
    new = buy.live_for(uid, [cid])[cid]
    assert new.id != intent.id and new.research_project_id == project.id


def test_core_users_get_no_plan_screens(pro):
    client, uid, cid = pro
    _create(client, cid)
    db.session.get(User, uid).subscription_tier = 'free'
    db.session.commit()
    project = _make_project(uid, cid)
    db.session.commit()
    assert 'id="summaryBuyPlan"' not in client.get(f'/research/workflow/projects/{project.id}/summary').get_data(as_text=True)
    assert 'id="buy-plan"' not in client.get(f'/companies/{cid}').get_data(as_text=True)
