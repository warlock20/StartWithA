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

"""
User-facing messages for failed AI calls.

failure_message(exc, is_admin) turns any exception into fixed text, so exception
details never reach the UI. Billing and key problems are spelled out to admins
only; other users are told that the administrator has to act. An unavailable model
may be the user's own choice, so everyone is told they can pick another one.
"""

GENERIC_FAILURE = 'Something went wrong. Please try again.'
ADMIN_ACTION_NEEDED = 'AI is temporarily unavailable. The administrator needs to fix this.'

# Shown to admins. Other users get the _USER_MESSAGES text, or ADMIN_ACTION_NEEDED if there is none.
_ADMIN_MESSAGES = {
    'billing': 'AI credits are used up. Top up the {provider} billing account to continue.',
    'spend_limit': 'The AI spending limit was reached. Raise the {provider} limit or wait until it resets.',
    'api_key': 'The AI service rejected the API key. Check the {provider} configuration.',
    'access': 'The AI service denied access. Check the {provider} key and its permissions.',
    'model': ('The configured {provider} model is not available. Check the model name, '
              'or choose another model in Settings → AI.'),
}
_USER_MESSAGES = {
    'model': 'The selected AI model is not available. Choose another model in Settings → AI.',
    'rate_limit': 'The AI usage limit was reached. Wait a few minutes and try again.',
    'unavailable': 'The AI service is temporarily unavailable. Try again shortly.',
    'timeout': 'The AI service took too long to respond. Please try again.',
    'other': 'The AI service could not process this request.',
}
_STATUS_KINDS = {402: 'billing', 401: 'api_key', 403: 'access', 404: 'model', 408: 'timeout',
                 429: 'rate_limit'}

# The host comes first: DeepSeek is called through the openai SDK, and the Gemini
# SDK lets plain httpx errors (timeouts, lost connections) through.
_PROVIDER_HOSTS = {
    'generativelanguage.googleapis.com': 'Gemini',
    'api.anthropic.com': 'Claude',
    'api.deepseek.com': 'DeepSeek',
    'api.openai.com': 'OpenAI',
}
# Matched by module name because the anthropic and openai packages are optional.
_PROVIDER_SDKS = {'google.genai': 'Gemini', 'anthropic': 'Claude', 'openai': 'OpenAI'}
_TIMEOUT_CLASSES = {'TimeoutException', 'APITimeoutError'}  # httpx; anthropic and openai
# Checked after the timeouts, which are subclasses of these.
_CONNECTION_CLASSES = {'TransportError', 'APIConnectionError'}

# Causes some providers report under a 400 or 429 instead of 401, 402 or 404.
_API_KEY_MARKERS = ('api_key_invalid', 'api key not valid')  # Gemini 400
_MODEL_MARKERS = ('supported api model names are', 'model not exist')  # DeepSeek 400 (second one unconfirmed)
_BILLING_MARKERS = (
    'prepayment credits are depleted',  # Gemini
    'credit balance is too low',        # Claude 400
    'insufficient_quota',               # OpenAI 429
)
_SPEND_LIMIT_MARKERS = (
    'monthly spending cap',                     # Gemini 429, project or billing account
    'specified api usage limits',               # Claude 400, limit set by the organization
    'specified workspace api usage limits',     # Claude 400, limit set on the workspace
    'enforced_spend_limit_reached',             # Claude 429, cap of the usage tier
)


def failure_message(exc, is_admin=False):
    """The message to show for exc. Errors that didn't come from an AI provider get GENERIC_FAILURE."""
    provider = _provider(exc)
    if provider is None:
        return GENERIC_FAILURE
    kind = _kind(exc)
    if is_admin and kind in _ADMIN_MESSAGES:
        return _ADMIN_MESSAGES[kind].format(provider=provider)
    return _USER_MESSAGES.get(kind, ADMIN_ACTION_NEEDED)


def _provider(exc):
    """Name of the AI provider exc came from, or None."""
    try:
        host = exc.request.url.host
    except (AttributeError, RuntimeError):  # httpx raises RuntimeError when no request is attached
        host = None
    if host in _PROVIDER_HOSTS:
        return _PROVIDER_HOSTS[host]
    for cls in type(exc).__mro__:
        for package, name in _PROVIDER_SDKS.items():
            if f'{cls.__module__}.'.startswith(f'{package}.'):
                return name
    return None


def _kind(exc):
    class_names = {cls.__name__ for cls in type(exc).__mro__}
    if class_names & _TIMEOUT_CLASSES:
        return 'timeout'
    if class_names & _CONNECTION_CLASSES:
        return 'unavailable'
    status = _http_status(exc)
    if status in (400, 429):
        text = str(exc).lower()
        if any(marker in text for marker in _API_KEY_MARKERS):
            return 'api_key'
        if any(marker in text for marker in _MODEL_MARKERS):
            return 'model'
        if any(marker in text for marker in _BILLING_MARKERS):
            return 'billing'
        if any(marker in text for marker in _SPEND_LIMIT_MARKERS):
            return 'spend_limit'
    if status in _STATUS_KINDS:
        return _STATUS_KINDS[status]
    if status is not None and 500 <= status < 600:
        return 'unavailable'
    return 'other'


def _http_status(exc):
    """HTTP status: `code` on Gemini errors, `status_code` on the others (whose `code` is a string)."""
    for attr in ('status_code', 'code'):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    return None
