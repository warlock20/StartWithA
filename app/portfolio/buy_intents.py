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

"""Buy plans: decide to add, edit the plan, stop here, cancel, review, and answer a buy zone.

Every route answers JSON; the page reloads on success. Each brings both sides' intents and the
buy-zone episodes up to date in the same transaction before acting.
"""

from flask import request
from flask_login import current_user, login_required

from app import db
from app.portfolio import portfolio_bp
from app.services.intents import buy as buy_intent_service
from app.services.intents import buy_zones
from app.services.intents import core as intents_core
from app.services.intents.core import IntentError
from app.utils.decorators import json_errors, require_feature
from app.utils.response_utils import json_error, json_not_found, json_success
from app.utils.time_utils import now_utc

REASON_MAX = 2000


def _body():
    """The JSON object of the request, or None."""
    if not request.is_json:
        return None
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else None


def _run(action, message: str, what: str = 'Buy plan'):
    """Run a service call after resolving; errors roll back and answer JSON."""
    body = _body()
    if body is None:
        return json_error('A JSON object is required')
    for key in ('reason', 'reason_note', 'note'):
        value = body.get(key)
        if value is not None and not isinstance(value, str):
            return json_error('Notes must be text')
        if isinstance(value, str) and len(value) > REASON_MAX:
            return json_error(f'Keep notes under {REASON_MAX} characters')
    now = now_utc()
    try:
        intents_core.resolve(current_user.id, now)
        row, data = action(body, now)
    except LookupError:
        db.session.rollback()
        return json_not_found(what)
    except IntentError as exc:
        db.session.rollback()
        return json_error(str(exc))
    db.session.commit()
    return json_success(message, data=data)


def _intent_data(intent):
    return intent, {'intent_id': intent.id, 'status': intent.status,
                    'research_project_id': intent.research_project_id}


def _company_id(body):
    company_id = body.get('company_id')
    if isinstance(company_id, bool) or not isinstance(company_id, (int, str)):
        raise LookupError('company')
    try:
        return int(company_id)
    except ValueError:
        raise LookupError('company')


@portfolio_bp.route('/buy-intents', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def create_buy_intent():
    """Decide to add: a plan in tranches, each with its own maximum."""
    return _run(lambda body, now: _intent_data(
        buy_intent_service.create(current_user.id, _company_id(body), body, now)), 'Buy plan saved')


@portfolio_bp.route('/buy-intents/<int:intent_id>/edit', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def edit_buy_intent(intent_id):
    """Change tranches that are not filled, in place, with a history."""
    return _run(lambda body, now: _intent_data(
        buy_intent_service.edit_plan(current_user.id, intent_id, body, now)), 'Plan changed')


@portfolio_bp.route('/buy-intents/<int:intent_id>/stop', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def stop_buy_intent(intent_id):
    """Stop here: keep what is bought as the position; the reason goes to the journal."""
    return _run(lambda body, now: _intent_data(
        buy_intent_service.stop(current_user.id, intent_id, body.get('reason'), now)), 'Stopped building')


@portfolio_bp.route('/buy-intents/<int:intent_id>/cancel', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def cancel_buy_intent(intent_id):
    """No longer buying; the reason is required and kept in the journal."""
    return _run(lambda body, now: _intent_data(
        buy_intent_service.cancel(current_user.id, intent_id, body.get('reason'), now)), 'Buy plan cancelled')


@portfolio_bp.route('/buy-intents/<int:intent_id>/still-building', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def still_building_buy_intent(intent_id):
    """Answer a review: still building, with the next review date."""
    return _run(lambda body, now: _intent_data(
        buy_intent_service.still_building(current_user.id, intent_id, body, now)), 'Review saved')


@portfolio_bp.route('/buy-intents/<int:intent_id>/overshoot', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def overshoot_buy_intent(intent_id):
    """Bought beyond the plan: raise the target to match, or keep it and call the extra unplanned."""
    def action(body, now):
        if not isinstance(body.get('raise'), bool):
            raise IntentError('Choose Raise or Keep.')
        return _intent_data(buy_intent_service.answer_overshoot(current_user.id, intent_id, body['raise'], now))
    return _run(action, 'Target raised' if (_body() or {}).get('raise') is True else 'Target kept')


@portfolio_bp.route('/buy-intents/<int:intent_id>/zone-answered', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def zone_answered_buy_intent(intent_id):
    """Yes, a purchase that went to another tranche was the answer to the buy zone. Asked again 5% lower."""
    return _run(lambda body, now: _intent_data(
        buy_intent_service.answer_zone(current_user.id, intent_id, now)), 'Saved', 'Buy zone')


@portfolio_bp.route('/buy-zones/<int:episode_id>/not-now', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def not_now_buy_zone(episode_id):
    """Not buying now at this price; the reason goes to the journal. Asked again 5% lower."""
    def action(body, now):
        episode = buy_zones.not_now(current_user.id, episode_id, body.get('reason'), now)
        return episode, {'episode_id': episode.id, 'response': episode.response}
    return _run(action, 'Saved', 'Buy zone')
