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

"""Sell pending: decide to sell, change, cancel and review a decision that is not carried out yet.

Every route answers JSON; the Checkpoints page reloads on success. Each one brings the intents and
the exit-rule episodes up to date in the same transaction, so an episode moves to or from
'selling' with the decision.
"""

from flask import request
from flask_login import current_user, login_required

from app import db
from app.portfolio import portfolio_bp
from app.services import sell_intents as sell_intent_service
from app.services.exit_watch import episodes as exit_episodes
from app.services.sell_intents import SellIntentError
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


def _run(action, message: str):
    """Run a service call, then resolve and commit; errors roll back and answer JSON."""
    body = _body()
    if body is None:
        return json_error('A JSON object is required')
    for key in ('reason', 'reason_note', 'blocker_note', 'change_reason'):
        value = body.get(key)
        if value is not None and not isinstance(value, str):
            return json_error('Notes must be text')
        if isinstance(value, str) and len(value) > REASON_MAX:
            return json_error(f'Keep notes under {REASON_MAX} characters')
    now = now_utc()
    try:
        sell_intent_service.resolve(current_user.id, now)
        intent = action(body, now)
    except LookupError:
        db.session.rollback()
        return json_not_found('Sell decision')
    except SellIntentError as exc:
        db.session.rollback()
        return json_error(str(exc))
    exit_episodes.resolve(current_user.id, now)
    db.session.commit()
    return json_success(message, data={'intent_id': intent.id, 'status': intent.status})


@portfolio_bp.route('/sell-intents', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def create_sell_intent():
    """Decide to sell: record the decision, the blocker and when to look again."""
    def action(body, now):
        company_id = body.get('company_id')
        if isinstance(company_id, bool) or not isinstance(company_id, (int, str)):
            raise LookupError('company')
        try:
            company_id = int(company_id)
        except ValueError:
            raise LookupError('company')
        return sell_intent_service.create(current_user.id, company_id, body, now)
    return _run(action, 'Sell decision saved')


@portfolio_bp.route('/sell-intents/<int:intent_id>/change', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def change_sell_intent(intent_id):
    """Change a decision (or make an over-target trim a full exit): the old one is kept as history."""
    return _run(lambda body, now: sell_intent_service.supersede(current_user.id, intent_id, body, now),
                'Sell decision changed')


@portfolio_bp.route('/sell-intents/<int:intent_id>/cancel', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def cancel_sell_intent(intent_id):
    """No longer selling; the reason is required and kept in the journal."""
    return _run(lambda body, now: sell_intent_service.cancel(current_user.id, intent_id, body.get('reason'), now),
                'Sell decision cancelled')


@portfolio_bp.route('/sell-intents/<int:intent_id>/still-selling', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def still_selling_sell_intent(intent_id):
    """Answer a review: still selling, with the next review date and maybe a new blocker."""
    return _run(lambda body, now: sell_intent_service.still_selling(current_user.id, intent_id, body, now),
                'Review saved')


@portfolio_bp.route('/sell-intents/<int:intent_id>/keep-trim', methods=['POST'])
@login_required
@require_feature('portfolio_intelligence')
@json_errors
def keep_trim_sell_intent(intent_id):
    """A trim sold beyond its target stays a trim: the extra shares were an unplanned sale."""
    return _run(lambda body, now: sell_intent_service.keep_trim(current_user.id, intent_id, now),
                'Kept as a trim')
