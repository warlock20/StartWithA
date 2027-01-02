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

"""Gemini 4 Argon was retired in favour of Gemini 4 Carbon; saved choices must keep working."""

import pytest

from app.celery_tasks import tasks_ai_check
from app.models import AICheckRun
from app.models.user_ai_preferences import UserAIPreference
from app.services.ai.analytics import TOKEN_PRICING
from app.services.ai.config import AIModel, get_ai_config
from app.services.ai.prompt_service import _MODEL_DISPLAY_NAMES, resolve_model_provider
from app.services.ai_check import setup
from app.services.ai_check.pipeline import STALE_AFTER
from app.settings import ai_model_routes

OLD, NEW = 'gemini-4-argon', 'gemini-4-carbon'


@pytest.fixture
def saved_old_model(monkeypatch):
    """Every category has the retired model saved, and Gemini is configured."""
    pref = UserAIPreference(model_override=OLD)
    monkeypatch.setattr(UserAIPreference, 'get_preference', lambda *args: pref)
    monkeypatch.setattr(get_ai_config(), 'gemini_api_key', 'test')


def test_companion_override_runs_on_the_replacement(app_context, saved_old_model):
    model, _ = resolve_model_provider({}, user_id=1, prompt_category='companion')
    assert model.model_id == NEW


@pytest.mark.parametrize('stage', setup.STAGES)
def test_ai_check_stage_runs_on_the_replacement(app_context, saved_old_model, stage):
    assert setup.check_stage_model(stage, setup.my_setup_choice(1, stage)) == NEW


def test_settings_page_selects_the_replacement(app_context, saved_old_model):
    for row in ai_model_routes._ai_check_rows(1):
        assert row['current'] == NEW
        assert NEW in [option['id'] for option in row['options']]


def test_replacement_is_in_every_registry(app_context, saved_old_model):
    picker = [model['id'] for model in ai_model_routes._get_available_models()]
    assert NEW in picker and OLD not in picker
    assert NEW in _MODEL_DISPLAY_NAMES and NEW in TOKEN_PRICING and NEW in setup.MODEL_LABELS
    assert AIModel.from_string(NEW).model_id == NEW


def test_gemini_preset_resolves(app_context, saved_old_model):
    assert setup.resolve_setup(1, 'gemini')['analyze'] == NEW


@pytest.mark.parametrize('stage', setup.STAGES)
def test_run_frozen_on_the_old_model_uses_the_replacement(stage):
    assert setup.stage_model(AICheckRun(models={stage: OLD}), stage) == NEW


def test_one_pass_at_the_stage_limits_is_not_reaped():
    limits = (tasks_ai_check.GATHER_SOFT_LIMIT, tasks_ai_check.EXTRACT_SOFT_LIMIT,
              tasks_ai_check.ANALYZE_SOFT_LIMIT)
    assert sum(limits) < STALE_AFTER.total_seconds()
