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

"""User-facing messages for failed AI calls: the exception mapping, and the task wrapper that uses it.

Errors are the SDKs' own exception classes, built by hand. No provider is called.
"""

import logging
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import anthropic
import httpx
import openai
import pytest
from google.genai import errors as genai_errors

from app import db
from app.celery_tasks import base
from app.celery_tasks.tasks_chart_data import portfolio_chart_data_task
from app.celery_tasks.tasks_companion import companion_ask_task
from app.models import BackgroundTask, User
from app.models.prompt_management import PromptUsageLog
from app.services.ai.ai_service import AIService
from app.services.ai.config import AIModel
from app.services.ai.error_messages import ADMIN_ACTION_NEEDED, GENERIC_FAILURE, failure_message
from app.services.ai.providers.gemini import GeminiProvider
from app.services.ai.tool_calling import AnswerCutOff
from app.services.argos import agent as agent_module
from app.services.portfolio_data_extractor import PortfolioDataExtractor

SECRET = 'AIzaSecretKey-internal-detail'

BILLING = 'AI credits are used up. Top up the {} billing account to continue.'
API_KEY = 'The AI service rejected the API key. Check the {} configuration.'
ACCESS = 'The AI service denied access. Check the {} key and its permissions.'
SPEND_LIMIT = 'The AI spending limit was reached. Raise the {} limit or wait until it resets.'
MODEL = 'The configured {} model is not available. Check the model name, or choose another model in Settings → AI.'
MODEL_USER = 'The selected AI model is not available. Choose another model in Settings → AI.'
RATE_LIMIT = 'The AI usage limit was reached. Wait a few minutes and try again.'
UNAVAILABLE = 'The AI service is temporarily unavailable. Try again shortly.'
TIMEOUT = 'The AI service took too long to respond. Please try again.'
OTHER = 'The AI service could not process this request.'

GEMINI_URL = 'https://generativelanguage.googleapis.com/v1beta/models'
CLAUDE_URL = 'https://api.anthropic.com/v1/messages'
DEEPSEEK_URL = 'https://api.deepseek.com/chat/completions'
OPENAI_URL = 'https://api.openai.com/v1/embeddings'


def gemini_error(code, status='SOME_STATUS', message=SECRET, details=()):
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, {'error': {'code': code, 'status': status, 'message': message, 'details': list(details)}})


def sdk_error(sdk, url, status, message=SECRET, body=None):
    """An anthropic or openai APIStatusError for a response from url."""
    request = httpx.Request('POST', url)
    return sdk.APIStatusError(message, response=httpx.Response(status, request=request), body=body)


def depleted_credits():
    return gemini_error(402, 'RESOURCE_EXHAUSTED', f'Your prepayment credits are depleted. {SECRET}')


# =========================================================================
# The mapping
# =========================================================================

@pytest.mark.parametrize('exc, admin_text, user_text', [
    (depleted_credits(), BILLING.format('Gemini'), ADMIN_ACTION_NEEDED),
    (gemini_error(401), API_KEY.format('Gemini'), ADMIN_ACTION_NEEDED),
    (gemini_error(403), ACCESS.format('Gemini'), ADMIN_ACTION_NEEDED),
    (gemini_error(404), MODEL.format('Gemini'), MODEL_USER),
    (gemini_error(429, 'RESOURCE_EXHAUSTED'), RATE_LIMIT, RATE_LIMIT),
    (gemini_error(500), UNAVAILABLE, UNAVAILABLE),
    (gemini_error(503), UNAVAILABLE, UNAVAILABLE),
    (httpx.ReadTimeout(SECRET, request=httpx.Request('POST', GEMINI_URL)), TIMEOUT, TIMEOUT),
    (gemini_error(400, 'INVALID_ARGUMENT'), OTHER, OTHER),
    (gemini_error(408), TIMEOUT, TIMEOUT),
    (httpx.ConnectError(SECRET, request=httpx.Request('POST', GEMINI_URL)), UNAVAILABLE, UNAVAILABLE),
    (httpx.RemoteProtocolError(SECRET, request=httpx.Request('POST', GEMINI_URL)), UNAVAILABLE, UNAVAILABLE),
    (ValueError(SECRET), GENERIC_FAILURE, GENERIC_FAILURE),
], ids=['402', '401', '403', '404', '429', '500', '503', 'timeout', 'other-400', '408', 'connection', 'disconnect', 'not-ai'])
def test_each_case_for_admins_and_other_users(exc, admin_text, user_text):
    assert failure_message(exc, is_admin=True) == admin_text
    assert failure_message(exc, is_admin=False) == user_text


@pytest.mark.parametrize('exc', [
    gemini_error(400, 'INVALID_ARGUMENT', 'API key not valid. Please pass a valid API key.'),
    gemini_error(400, 'INVALID_ARGUMENT', 'API key expired.', details=[{'reason': 'API_KEY_INVALID'}]),
], ids=['message', 'reason'])
def test_gemini_400_for_an_invalid_key(exc):
    assert failure_message(exc, is_admin=True) == API_KEY.format('Gemini')
    assert failure_message(exc) == ADMIN_ACTION_NEEDED


@pytest.mark.parametrize('text', [
    'The supported API model names are deepseek-flash or deepseek-v4-pro, but you passed deepseek-chat.',
    'Model Not Exist',
])
def test_deepseek_400_for_an_unknown_model(text):
    exc = sdk_error(openai, DEEPSEEK_URL, 400, f"Error code: 400 - {{'error': {{'message': '{text}'}}}}")
    assert failure_message(exc, is_admin=True) == MODEL.format('DeepSeek')
    assert failure_message(exc) == MODEL_USER


@pytest.mark.parametrize('exc, provider', [
    (gemini_error(429, 'RESOURCE_EXHAUSTED', 'Your project has exceeded its monthly spending cap.'), 'Gemini'),
    (gemini_error(429, 'RESOURCE_EXHAUSTED', 'Your billing account has exceeded its monthly spending cap.'),
     'Gemini'),
    (sdk_error(anthropic, CLAUDE_URL, 400, 'You have reached your specified API usage limits.'), 'Claude'),
    (sdk_error(anthropic, CLAUDE_URL, 400, 'You have reached your specified workspace API usage limits.'),
     'Claude'),
    (sdk_error(anthropic, CLAUDE_URL, 429, "{'details': {'error_code': 'enforced_spend_limit_reached'}}"),
     'Claude'),
], ids=['gemini-project', 'gemini-account', 'claude-organization', 'claude-workspace', 'claude-tier'])
def test_spending_limits_are_not_ordinary_rate_limits(exc, provider):
    assert failure_message(exc, is_admin=True) == SPEND_LIMIT.format(provider)
    assert failure_message(exc) == ADMIN_ACTION_NEEDED


@pytest.mark.parametrize('exc, expected', [
    (sdk_error(anthropic, CLAUDE_URL, 402), BILLING.format('Claude')),
    (sdk_error(anthropic, CLAUDE_URL, 400, 'Your credit balance is too low to access the API'),
     BILLING.format('Claude')),
    (sdk_error(anthropic, CLAUDE_URL, 401), API_KEY.format('Claude')),
    (sdk_error(anthropic, CLAUDE_URL, 529), UNAVAILABLE),
    (anthropic.APITimeoutError(request=httpx.Request('POST', CLAUDE_URL)), TIMEOUT),
    (anthropic.APIConnectionError(request=httpx.Request('POST', CLAUDE_URL)), UNAVAILABLE),
    (openai.APIConnectionError(request=httpx.Request('POST', DEEPSEEK_URL)), UNAVAILABLE),
    (sdk_error(openai, DEEPSEEK_URL, 400), OTHER),
    (sdk_error(openai, OPENAI_URL, 404), MODEL.format('OpenAI')),
    (sdk_error(openai, DEEPSEEK_URL, 402), BILLING.format('DeepSeek')),
    (sdk_error(openai, DEEPSEEK_URL, 403), ACCESS.format('DeepSeek')),
    (sdk_error(openai, DEEPSEEK_URL, 429), RATE_LIMIT),
    (sdk_error(openai, DEEPSEEK_URL, 422), OTHER),
    (openai.APITimeoutError(request=httpx.Request('POST', DEEPSEEK_URL)), TIMEOUT),
    (sdk_error(openai, OPENAI_URL, 401), API_KEY.format('OpenAI')),
    (sdk_error(openai, OPENAI_URL, 429, "Error code: 429 - {'code': 'insufficient_quota'}",
               body={'code': 'insufficient_quota'}), BILLING.format('OpenAI')),
])
def test_other_providers_are_named(exc, expected):
    assert failure_message(exc, is_admin=True) == expected


@pytest.mark.parametrize('exc', [
    httpx.ReadTimeout(SECRET, request=httpx.Request('GET', 'https://query1.finance.yahoo.com/')),
    httpx.ConnectError(SECRET, request=httpx.Request('GET', 'https://query1.finance.yahoo.com/')),
    httpx.ReadTimeout(SECRET),  # no request attached
    TimeoutError(SECRET),
])
def test_errors_from_other_services_are_not_blamed_on_the_ai(exc):
    assert failure_message(exc, is_admin=True) == GENERIC_FAILURE


# =========================================================================
# The task wrapper
# =========================================================================

@pytest.fixture
def run_task(app_context, _app, monkeypatch):
    """Run a wrapped task in-process for a new user. Returns (the task's return value, its row)."""
    monkeypatch.setattr(base, 'create_app', lambda: _app)

    def run(celery_task, *args, is_admin):
        user = User(email='asker@example.com', is_admin=is_admin, ai_consent_given=True)
        db.session.add(user)
        db.session.flush()
        user_id = user.id
        db.session.add(BackgroundTask(id='t-1', user_id=user_id, task_type='test', status='pending'))
        db.session.commit()
        returned = celery_task.apply(args=('t-1', user_id, *args)).get()
        db.session.expire_all()
        return returned, db.session.get(BackgroundTask, 't-1')
    return run


@pytest.fixture
def gemini_out_of_credits(monkeypatch):
    """Route the companion to a Gemini provider whose client answers 402."""
    def generate_content(**kwargs):
        raise depleted_credits()

    provider = GeminiProvider(model=AIModel.GEMINI_38_FLASH)
    provider._client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    monkeypatch.setattr(AIService, '_get_provider', lambda self, *args: provider)


@pytest.mark.parametrize('is_admin, expected', [
    (True, BILLING.format('Gemini')), (False, ADMIN_ACTION_NEEDED)])
def test_companion_reports_depleted_credits(run_task, gemini_out_of_credits, caplog, is_admin, expected):
    with caplog.at_level(logging.ERROR, logger=base.__name__):
        returned, row = run_task(companion_ask_task, 'hi', [], {}, is_admin=is_admin)

    assert returned == {'status': 'failed', 'message': expected}
    assert (row.status, row.error_message) == ('failed', expected)
    # The cause stays in the server log, with its traceback, and in the usage log.
    assert 'Traceback' in caplog.text and 'prepayment credits are depleted' in caplog.text
    usage = PromptUsageLog.query.one()
    assert usage.success is False and 'prepayment credits' in usage.error_message


@pytest.mark.parametrize('exc', [
    depleted_credits(), gemini_error(400), sdk_error(openai, DEEPSEEK_URL, 401), RuntimeError(SECRET)],
    ids=['billing', 'other', 'deepseek-key', 'not-ai'])
@pytest.mark.parametrize('is_admin', [True, False])
def test_raw_exception_text_never_reaches_the_user(run_task, monkeypatch, exc, is_admin):
    def ask(*args):
        raise exc
    monkeypatch.setattr(agent_module.CompanionAgent, 'ask', ask)

    returned, row = run_task(companion_ask_task, 'hi', [], {}, is_admin=is_admin)

    assert returned['status'] == 'failed'
    assert returned['message'] == row.error_message == failure_message(exc, is_admin)
    assert SECRET not in returned['message']


def test_companion_says_when_the_ai_stopped_before_answering(run_task, monkeypatch):
    def ask(*args):
        raise AnswerCutOff('internal')
    monkeypatch.setattr(agent_module.CompanionAgent, 'ask', ask)

    returned, row = run_task(companion_ask_task, 'hi', [], {}, is_admin=False)

    assert row.status == 'failed'
    assert returned['message'] == row.error_message
    assert row.error_message.startswith('The AI stopped before it wrote an answer.')


def test_non_ai_task_keeps_the_generic_message(run_task, monkeypatch):
    def fail(*args, **kwargs):
        raise httpx.ReadTimeout(SECRET)
    monkeypatch.setattr(PortfolioDataExtractor, 'calculate_performance_chart_data', fail)

    returned, _row = run_task(portfolio_chart_data_task, is_admin=True)

    assert returned == {'status': 'failed', 'message': GENERIC_FAILURE}
