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

"""Exit watch: a live sell intent puts the rule's trigger episode in 'selling' (never ignored, quiet)."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app import db
from app.models import AIInsight, ExitRuleTrigger, JournalEntry
from app.models.portfolio import Transaction, update_portfolio_position_for_company
from app.services import sell_intents
from app.services.exit_watch import CONTEXT_TYPE
from app.services.exit_watch import episodes
from app.services.findings import MUST_EXIT
from app.utils.time_utils import now_utc
from conftest import _make_company, _make_user

NOW = now_utc()
TODAY = NOW.date()


def _txn(user_id, company_id, txn_type, on, quantity, price):
    db.session.add(Transaction(
        user_id=user_id, company_id=company_id, type=txn_type, date=on, quantity=quantity,
        currency='EUR', price_per_share=Decimal(str(price)), price_per_share_base=Decimal(str(price)),
        exchange_rate=Decimal('1'), fees=Decimal('0'), fees_base=Decimal('0')))
    db.session.flush()
    update_portfolio_position_for_company(company_id, user_id)


@pytest.fixture
def triggered(app_context):
    """1,000 XYZ.DE held; a must-exit rule triggered `days` ago with a fresh check."""
    def make(days=20):
        user = _make_user()
        company = _make_company(user.id, name='XYZ Kleinwerte AG', ticker='XYZ.DE')
        _txn(user.id, company.id, 'BUY', TODAY - timedelta(days=200), 1000, 10)
        rule = JournalEntry(user_id=user.id, company_id=company.id, entry_type=MUST_EXIT,
                            title='Sell if the order book shrinks', content='Sell if the order book shrinks')
        db.session.add(rule)
        db.session.flush()
        opened = NOW - timedelta(days=days)
        insight = AIInsight(user_id=user.id, insight_type='warning', trigger_type='periodic',
                            context_type=CONTEXT_TYPE, context_id=rule.id, company_id=company.id,
                            title='Triggered', insight_text='Order book down 40%',
                            supporting_data={'status': 'triggered'}, is_active=True,
                            expires_at=NOW + timedelta(days=7), created_at=opened)
        db.session.add(insight)
        db.session.flush()
        episode = episodes.record_check(rule, None, insight, 'triggered', opened)
        db.session.commit()
        return user, company, rule, episode, insight
    return make


def _decide(user, company, **kw):
    data = {'full_exit': True, 'reason_kind': 'exit_rule', 'blocker': 'illiquid'}
    data.update(kw)
    return sell_intents.create(user.id, company.id, data, NOW)


def test_live_intent_turns_pending_into_selling_and_stays_quiet(triggered):
    user, company, rule, episode, insight = triggered(days=3)
    assert episodes.is_alerting(episode, insight, NOW)
    intent = _decide(user, company, rule_id=rule.id)
    assert intent.exit_rule_trigger_id == episode.id
    assert episodes.resolve(user.id, NOW) is True
    assert episode.response == episodes.SELLING
    assert episode.responded_at is not None
    assert not episodes.is_alerting(episode, insight, NOW)
    assert episodes.alerting(user.id, NOW) == []


def test_selling_never_turns_ignored(triggered):
    user, company, rule, episode, _ = triggered(days=20)
    _decide(user, company)
    episodes.resolve(user.id, NOW)
    assert episode.response == episodes.SELLING
    episodes.resolve(user.id, NOW + timedelta(days=60))
    assert episode.response == episodes.SELLING
    assert episode.ignored_at is None


def test_without_an_intent_the_episode_turns_ignored(triggered):
    user, _, _, episode, insight = triggered(days=20)
    episodes.resolve(user.id, NOW)
    assert episode.response == episodes.IGNORED
    assert episodes.is_alerting(episode, insight, NOW)


def test_ignored_episode_becomes_selling_and_keeps_ignored_at(triggered):
    user, company, _, episode, _ = triggered(days=20)
    episodes.resolve(user.id, NOW)
    ignored_at = episode.ignored_at
    _decide(user, company)
    episodes.resolve(user.id, NOW)
    assert episode.response == episodes.SELLING
    assert episode.ignored_at == ignored_at


def test_cancel_turns_selling_back_to_pending_then_ignored(triggered):
    user, company, _, episode, insight = triggered(days=20)
    intent = _decide(user, company)
    episodes.resolve(user.id, NOW)
    sell_intents.cancel(user.id, intent.id, 'Buyers came back', NOW)
    assert episodes.resolve(user.id, NOW) is True
    # Pending again, and the 14-day grace ran out long ago: ignored at once, alerting
    assert episode.response == episodes.IGNORED
    assert episodes.is_alerting(episode, insight, NOW)


def test_sale_while_selling_sets_sold(triggered):
    user, company, _, episode, insight = triggered(days=20)
    _decide(user, company)
    episodes.resolve(user.id, NOW)
    _txn(user.id, company.id, 'SELL', TODAY, 400, 9)
    episodes.resolve(user.id, NOW)
    assert episode.response == episodes.SOLD
    assert episode.sold_pct == pytest.approx(40.0)
    assert not episodes.is_alerting(episode, insight, NOW)


def test_held_episode_stays_held(triggered):
    user, company, _, episode, _ = triggered(days=3)
    episodes.hold(user.id, episode.rule_id, 'Order book shrink is seasonal', NOW)
    _decide(user, company)
    episodes.resolve(user.id, NOW)
    assert episode.response == episodes.HELD


def test_new_trigger_while_selling_becomes_selling(app_context, triggered):
    user, company, rule, episode, insight = triggered(days=3)
    _decide(user, company)
    episodes.record_check(rule, None, insight, 'intact', NOW)
    assert episode.closed_at is not None
    fresh = episodes.record_check(rule, None, insight, 'triggered', NOW)
    assert fresh.response == episodes.PENDING
    episodes.resolve(user.id, NOW)
    assert fresh.response == episodes.SELLING


def test_sold_pct_is_right_across_a_split(triggered):
    """1,000 shares: sell 100, 2-for-1 split, sell 400 of 1,800 → 30% sold (adding shares said 50%)."""
    user, company, _, episode, _ = triggered(days=5)
    _txn(user.id, company.id, 'SELL', TODAY - timedelta(days=4), 100, 9)
    db.session.add(Transaction(user_id=user.id, company_id=company.id, type='SPLIT',
                               date=TODAY - timedelta(days=3), quantity=0, currency='EUR',
                               price_per_share=Decimal('2'), fees=Decimal('0')))
    db.session.flush()
    _txn(user.id, company.id, 'SELL', TODAY - timedelta(days=2), 400, 4.5)
    episodes.resolve(user.id, NOW)
    assert episode.response == episodes.SOLD
    assert episode.sold_pct == pytest.approx(30.0)
