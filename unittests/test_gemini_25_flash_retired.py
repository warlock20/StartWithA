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

"""Gemini 2.5 Flash was retired in favour of 3.5 Flash-Lite; saved choices must keep working.
Also covers the January 2027 Gemini prices."""

from types import SimpleNamespace

import pytest

from app.models import AICheckRun
from app.models.user_ai_preferences import UserAIPreference
from app.services.ai.analytics import TOKEN_PRICING
from app.services.ai.config import AIModel, get_ai_config
from app.services.ai.prompt_service import _MODEL_DISPLAY_NAMES, resolve_model_provider
from app.services.ai.providers.gemini import GeminiProvider
from app.services.ai.tool_calling import Message, ToolSpec
from app.services.ai_check import setup
from app.services.ai_check.pricing import FALLBACK_PRICES
from app.settings import ai_model_routes

OLD, NEW = 'gemini-2.5-flash', 'gemini-3.5-flash-lite'
SAMPLING = {'temperature', 'top_p', 'top_k'}


@pytest.fixture
def saved_old_model(monkeypatch):
    """Every category has the retired model saved, and Gemini is configured."""
    pref = UserAIPreference(model_override=OLD)
    monkeypatch.setattr(UserAIPreference, 'get_preference', lambda *args: pref)
    monkeypatch.setattr(get_ai_config(), 'gemini_api_key', 'test')


class FakeModels:
    def __init__(self):
        self.config = None

    def generate_content(self, model, contents, config):
        self.config = config or {}
        part = SimpleNamespace(function_call=None, text='{}', thought_signature=None)
        candidate = SimpleNamespace(finish_reason='STOP', content=SimpleNamespace(parts=[part]),
                                    safety_ratings=None)
        return SimpleNamespace(candidates=[candidate], text='{}', prompt_feedback=None,
                               usage_metadata=None)


def provider_for(model_id):
    provider = GeminiProvider(model=AIModel.from_string(model_id))
    provider._client = SimpleNamespace(models=FakeModels())
    return provider, provider._client.models


def test_saved_override_runs_on_the_replacement(app_context, saved_old_model):
    model, _ = resolve_model_provider({}, user_id=1, prompt_category='companion')
    assert model.model_id == NEW


@pytest.mark.parametrize('stage', ('extract', 'analyze'))
def test_ai_check_reading_stages_run_on_the_replacement(app_context, saved_old_model, stage):
    assert setup.check_stage_model(stage, setup.my_setup_choice(1, stage)) == NEW
    assert setup.stage_model(AICheckRun(models={stage: OLD}), stage) == NEW


def test_old_id_is_gone_and_replacement_is_in_every_registry(app_context, saved_old_model):
    picker = [model['id'] for model in ai_model_routes._get_available_models()]
    for registry in (picker, _MODEL_DISPLAY_NAMES, TOKEN_PRICING, setup.MODEL_LABELS):
        assert NEW in registry and OLD not in registry
    assert OLD not in FALLBACK_PRICES


@pytest.mark.parametrize('method', ('generate_text', 'generate_json'))
def test_replacement_is_not_sent_sampling_parameters(app_context, method):
    provider, models = provider_for(OLD)
    getattr(provider, method)('hi', max_tokens=100, temperature=0.5, top_p=0.9, top_k=40)
    assert not SAMPLING & set(models.config)
    assert models.config['max_output_tokens'] == 100


def test_tool_turn_raises_the_thinking_level(app_context):
    provider, models = provider_for(OLD)
    tool = ToolSpec(name='t', description='d', parameters={'type': 'object', 'properties': {}})
    provider.generate_turn([Message(role='user', content='hi')], [tool])
    assert models.config['thinking_config'] == {'thinking_level': 'MEDIUM'}
    assert not SAMPLING & set(models.config)

    provider.generate_turn([Message(role='user', content='hi')], [])
    assert 'thinking_config' not in models.config


def test_other_models_keep_their_request(app_context):
    provider, models = provider_for('gemini-3.8-flash')
    provider.generate_text('hi', temperature=0.5)
    assert models.config['temperature'] == 0.5


@pytest.mark.parametrize('model_id', ('gemini-3.8-flash', 'gemini-3.6-flash', 'gemini-2.5-pro'))
def test_prices_since_january_2027(model_id):
    assert TOKEN_PRICING[model_id] == {'input': 1.50, 'output': 7.50}
