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

"""Sell pending on the Checkpoints page: the JSON routes, the card, the lane, the metric, the add-transaction form."""

import re
from datetime import timedelta
from decimal import Decimal

import pytest

from app import db
from app.models import AIInsight, DestinationCheckpoint, JournalEntry, SellIntent, User
from app.models.portfolio import PortfolioPosition, Transaction, update_portfolio_position_for_company
from app.services.intents import sell as sell_intents
from app.services.currency_service import CurrencyService
from app.services.exit_watch import CONTEXT_TYPE
from app.services.exit_watch import episodes
from app.services.findings import MUST_EXIT
from app.utils.time_utils import now_utc
from conftest import _make_company, _make_user

NOW = now_utc()
TODAY = NOW.date()
JSON = {'Content-Type': 'application/json'}


@pytest.fixture
def pro(client_logged_in, monkeypatch):
    """A pro EUR investor holding 1,500 XYZ.DE at €11.52, with an overdue checkpoint and no exit rule."""
    monkeypatch.setattr(CurrencyService, 'get_exchange_rate', classmethod(
        lambda cls, f, t, d=None, strict=False: Decimal('1')))
    client, uid = client_logged_in
    user = db.session.get(User, uid)
    user.subscription_tier = 'pro'
    user.base_currency = 'EUR'
    company = _make_company(uid, name='Nordhafen Maschinenbau AG', ticker='XYZ.DE')
    db.session.add(Transaction(
        user_id=uid, company_id=company.id, type='BUY', date=TODAY - timedelta(days=400), quantity=1500,
        currency='EUR', price_per_share=Decimal('14'), price_per_share_base=Decimal('14'),
        exchange_rate=Decimal('1'), fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(company.id, uid)
    position = PortfolioPosition.query.filter_by(user_id=uid, company_id=company.id).one()
    position.currency = 'EUR'
    position.current_price = Decimal('11.52')
    position.current_value = position.current_value_base = Decimal('17280.00')
    db.session.add(DestinationCheckpoint(
        user_id=uid, company_id=company.id, target_date=TODAY - timedelta(days=32),
        metric='Q3 EBIT margin', expectation='at least 9%', status='Active'))
    db.session.commit()
    return client, uid, company.id


def _post(client, url, body):
    return client.post(url, json=body, headers=JSON)


def _decide(client, company_id, **kw):
    body = {'company_id': company_id, 'full_exit': True, 'reason_kind': 'valuation'}
    body.update(kw)
    return _post(client, '/portfolio/sell-intents', body)


def _page(client, tab='positions'):
    response = client.get(f'/portfolio/checkpoints?tab={tab}')
    assert response.status_code == 200
    return response.get_data(as_text=True)


# Routes

def test_decide_change_still_selling_and_cancel(pro):
    client, uid, cid = pro
    response = _decide(client, cid)
    assert response.status_code == 200, response.get_json()
    intent_id = response.get_json()['data']['intent_id']

    later = TODAY + timedelta(days=5)
    response = _post(client, f'/portfolio/sell-intents/{intent_id}/still-selling', {'review_on': later.isoformat()})
    assert response.status_code == 200
    db.session.expire_all()
    assert db.session.get(SellIntent, intent_id).review_on == later

    response = _post(client, f'/portfolio/sell-intents/{intent_id}/change',
                     {'full_exit': False, 'target_pct': 40, 'reason_kind': 'valuation',
                      'change_reason': 'Price recovered'})
    assert response.status_code == 200, response.get_json()
    new_id = response.get_json()['data']['intent_id']
    db.session.expire_all()
    assert db.session.get(SellIntent, intent_id).status == 'superseded'

    response = _post(client, f'/portfolio/sell-intents/{new_id}/cancel', {'reason': ''})
    assert response.status_code == 400
    assert 'no longer selling' in response.get_json()['message']
    response = _post(client, f'/portfolio/sell-intents/{new_id}/cancel', {'reason': 'Buyers came back'})
    assert response.status_code == 200
    db.session.expire_all()
    assert db.session.get(SellIntent, new_id).status == 'cancelled'


def test_someone_elses_intent_is_not_found(pro):
    client, uid, cid = pro
    other = _make_user('other@example.com')
    theirs = _make_company(other.id, ticker='OTH')
    db.session.commit()
    assert _decide(client, theirs.id).status_code == 404
    intent_id = _decide(client, cid).get_json()['data']['intent_id']
    intent = db.session.get(SellIntent, intent_id)
    intent.user_id = other.id
    db.session.commit()
    for path, body in (('change', {'reason_kind': 'valuation'}),
                       ('cancel', {'reason': 'x'}), ('still-selling', {}), ('keep-trim', {})):
        assert _post(client, f'/portfolio/sell-intents/{intent_id}/{path}', body).status_code == 404


@pytest.mark.parametrize('body', [None, [], 'text'])
def test_a_bad_body_is_a_json_error(pro, body):
    client, _, _ = pro
    if body is None:
        response = client.post('/portfolio/sell-intents', data='nope')
    else:
        response = _post(client, '/portfolio/sell-intents', body)
    assert response.status_code == 400
    assert response.get_json()['success'] is False


def test_a_second_decision_is_refused(pro):
    client, _, cid = pro
    assert _decide(client, cid).status_code == 200
    response = _decide(client, cid)
    assert response.status_code == 400
    assert 'already pending' in response.get_json()['message']


def test_the_feature_gate_blocks_amateurs(pro):
    client, uid, cid = pro
    db.session.get(User, uid).subscription_tier = 'amateur'
    db.session.commit()
    assert _decide(client, cid).status_code == 403
    assert SellIntent.query.count() == 0


# Page

def test_card_shows_sell_pending_and_drops_the_coverage_nags(pro):
    client, _, cid = pro
    before = _page(client)
    assert 'No exit plan' in before
    assert 'Decide to sell' in before

    _decide(client, cid, decided_price='12.40', limit_price='11')
    html = _page(client)
    assert 'cp-pill cp-pill--selling">Sell pending' in html
    assert 'Checkpoint overdue' in html  # overdue checkpoints still show
    assert 'cp-pill--danger">No exit plan' not in html
    assert 'cp-pill--warning">No checkpoint' not in html
    assert '<strong>Full exit</strong> · decided' in html
    assert '0% sold' in html
    assert '€17,280.00' in html
    assert '€12.40' in html and '€11.52' in html and '€11.00' in html
    assert '−7.1%' in html
    assert 'Blocker:' not in html
    assert 'What is stopping the sale' not in html
    # The Pending trades metric counts it, on its selling line
    assert re.search(r'Pending trades</div>\s*<div class="portfolio-metric-value">1</div>\s*'
                     r'<div class="portfolio-metric-subtext">1 selling · €17,280.00 to sell', html)
    assert 'cp-tone-info' in html


def test_lane_drops_missing_plan_for_a_company_being_sold(pro):
    client, _, cid = pro
    assert 'data-kind="missing_plan"' in _page(client, 'action')
    _decide(client, cid)
    html = _page(client, 'action')
    assert 'data-kind="missing_plan"' not in html
    assert 'data-kind="checkpoint_overdue"' in html


def test_a_passed_review_date_adds_a_sell_review_item(pro):
    client, uid, cid = pro
    intent_id = _decide(client, cid).get_json()['data']['intent_id']
    assert 'data-kind="sell_review"' not in _page(client, 'action')
    intent = db.session.get(SellIntent, intent_id)
    intent.review_on = TODAY
    db.session.commit()
    html = _page(client, 'action')
    assert 'data-kind="sell_review"' in html
    assert 'Sell pending review' in html
    assert 'Still selling? Full exit decided' in html
    assert f'/portfolio/sell-intents/{intent_id}/still-selling' in html
    assert f'/portfolio/sell-intents/{intent_id}/cancel' in html


def _triggered_rule(uid, cid):
    rule = JournalEntry(user_id=uid, company_id=cid, entry_type=MUST_EXIT,
                        title='Order backlog falls two quarters in a row', content='Order backlog falls')
    db.session.add(rule)
    db.session.flush()
    insight = AIInsight(user_id=uid, insight_type='warning', trigger_type='periodic', context_type=CONTEXT_TYPE,
                        context_id=rule.id, company_id=cid, title='Triggered', insight_text='Backlog down',
                        supporting_data={'status': 'triggered'}, is_active=True,
                        expires_at=NOW + timedelta(days=7))
    db.session.add(insight)
    db.session.flush()
    episodes.record_check(rule, None, insight, 'triggered', NOW)
    db.session.commit()
    return rule


def _exit_card(client, cid, rule_id):
    """The Must Exit card of a rule on the company page."""
    html = client.get(f'/companies/{cid}').get_data(as_text=True)
    start = html.index(f'<li data-finding-id="{rule_id}">')
    return html[start:html.index('</li>', start)]


def test_triggered_exit_rule_offers_decide_to_sell(pro):
    client, uid, cid = pro
    rule = _triggered_rule(uid, cid)

    html = _page(client, 'action')
    lane = html[html.index('data-kind="exit_triggered"'):]
    lane = lane[:lane.index('</li>')]
    # Decide to sell and Hold anyway; the sale itself is recorded later on the transaction page
    assert '>Decide to sell</button>' in lane
    assert '>Hold anyway</button>' in lane
    assert 'Can’t sell yet' not in html
    assert 'type=SELL' not in lane
    assert f'value="exit_rule:{rule.id}" selected' in html

    _decide(client, cid, reason_kind='exit_rule', rule_id=rule.id)
    html = _page(client, 'action')
    assert 'data-kind="exit_triggered"' not in html  # selling is quiet
    positions = _page(client)
    assert 'cp-rule--selling">Sell pending' in positions
    assert re.search(r'Exit rules triggered</div>\s*<div class="portfolio-metric-value">0</div>\s*'
                     r'<div class="portfolio-metric-subtext">1 more selling', positions)


def test_add_transaction_shows_the_sell_note_and_the_buy_warning(pro):
    client, uid, cid = pro
    _decide(client, cid)
    db.session.add(Transaction(
        user_id=uid, company_id=cid, type='SELL', date=TODAY, quantity=600, currency='EUR',
        price_per_share=Decimal('11.5'), price_per_share_base=Decimal('11.5'), exchange_rate=Decimal('1'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(cid, uid)
    db.session.commit()
    html = client.get(f'/portfolio/transaction/add?company_id={cid}&type=SELL').get_data(as_text=True)
    day = sell_intents.format_day(TODAY)
    assert f'Part of your sell decision from {day}: full exit, 40% sold so far, 900 shares left.' in html
    assert f'You have a pending decision to sell XYZ.DE (since {day}).' in html


# Company page: the Must Exit card

def test_must_exit_card_offers_decide_to_sell_then_shows_sell_pending(pro):
    client, uid, cid = pro
    rule = _triggered_rule(uid, cid)
    card = _exit_card(client, cid, rule.id)
    assert 'Decide to sell</button>' in card
    assert 'Hold anyway</button>' in card
    assert 'finding-exit-sell"' not in card  # no straight-to-transaction Sell link
    assert 'data-url="/portfolio/sell-intents"' in card
    assert f'data-company-id="{cid}"' in card
    assert f'value="{(TODAY + timedelta(days=14)).isoformat()}"' in card  # review date default
    assert 'Limit price (EUR), optional' in card
    # What the page script needs to mark every alerting rule of the company once a decision is saved
    assert f'data-rule-id="{rule.id}" data-company-id="{cid}"' in card
    assert 'data-response="pending"' in card
    assert 'What is stopping the sale' not in card

    response = _decide(client, cid, reason_kind='exit_rule', rule_id=rule.id, full_exit=False, target_pct=40)
    assert response.status_code == 200, response.get_json()
    card = _exit_card(client, cid, rule.id)
    day = sell_intents.format_day(TODAY)
    assert f'<strong>Sell pending:</strong> Trim 40% decided {day} · 0% sold' in card
    assert f'/portfolio/transaction/add?company_id={cid}&amp;type=SELL' in card
    assert 'Record a sale' in card
    assert f'/portfolio/checkpoints?tab=positions#cp-card-{cid}' in card
    assert 'Decide to sell</button>' not in card


def test_must_exit_card_without_the_feature_keeps_the_sell_link(pro):
    client, uid, cid = pro
    rule = _triggered_rule(uid, cid)
    db.session.get(User, uid).subscription_tier = 'amateur'
    db.session.commit()
    card = _exit_card(client, cid, rule.id)
    assert 'Decide to sell' not in card
    assert 'finding-exit-sell"' in card
    assert 'Hold anyway</button>' in card


def test_company_summary_counts_sales_since_the_decision(pro):
    client, uid, cid = pro
    assert sell_intents.company_summary(uid, cid) is None
    _decide(client, cid)
    db.session.add(Transaction(
        user_id=uid, company_id=cid, type='SELL', date=TODAY, quantity=600, currency='EUR',
        price_per_share=Decimal('11.5'), price_per_share_base=Decimal('11.5'), exchange_rate=Decimal('1'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(cid, uid)
    db.session.commit()
    day = sell_intents.format_day(TODAY)
    assert sell_intents.company_summary(uid, cid) == f'Full exit decided {day} · 40% sold'


def test_company_page_brings_a_filled_decision_up_to_date(pro):
    """A sale recorded since the decision fills it on the company page, not only on Checkpoints."""
    client, uid, cid = pro
    rule = _triggered_rule(uid, cid)
    intent_id = _decide(client, cid, reason_kind='exit_rule', rule_id=rule.id).get_json()['data']['intent_id']
    db.session.add(Transaction(
        user_id=uid, company_id=cid, type='SELL', date=TODAY, quantity=1500, currency='EUR',
        price_per_share=Decimal('11.5'), price_per_share_base=Decimal('11.5'), exchange_rate=Decimal('1'),
        fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(cid, uid)
    db.session.commit()
    card = _exit_card(client, cid, rule.id)
    assert 'Sell pending' not in card
    db.session.expire_all()
    assert db.session.get(SellIntent, intent_id).status == 'filled'


def test_a_rule_asked_again_while_a_decision_is_live_offers_no_second_decision(pro):
    client, uid, cid = pro
    rule = _triggered_rule(uid, cid)
    episode = episodes.hold(uid, rule.id, 'Debt is long-dated', NOW)
    db.session.commit()
    assert _decide(client, cid).status_code == 200  # decided for another reason: the rule stays held
    episode = db.session.get(type(episode), episode.id)
    episode.realerted_at, episode.realert_reason = NOW, 'reask'
    db.session.commit()
    card = _exit_card(client, cid, rule.id)
    assert 'Still holding</button>' in card  # it alerts
    assert 'Decide to sell' not in card
    assert 'finding-exit-sell"' not in card
    assert 'finding-exit-sell-form' not in card
    day = sell_intents.format_day(TODAY)
    assert f'<strong>Sell pending:</strong> Full exit decided {day} · 0% sold' in card
    assert 'Record a sale' in card
