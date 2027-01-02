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
details never reach the UI. Billing, key and model problems are spelled out to
admins only; other users are told that the administrator has to act.
"""

GENERIC_FAILURE = 'Something went wrong. Please try again.'
ADMIN_ACTION_NEEDED = 'AI is temporarily unavailable. The administrator needs to fix this.'

# Only an admin can fix these, so only admins see them.
_ADMIN_MESSAGES = {
    'billing': 'AI credits are used up. Top up the {provider} billing account to continue.',
    'api_key': 'The AI service rejected the API key. Check the {provider} configuration.',
    'access': 'The AI service denied access. Check the {provider} key and its permissions.',
    'model': 'The configured AI model is not available. Check the model name.',
}
_USER_MESSAGES = {
    'rate_limit': 'The AI usage limit was reached. Wait a few minutes and try again.',
    'unavailable': 'The AI service is temporarily unavailable. Try again shortly.',
    'timeout': 'The AI service took too long to respond. Please try again.',
    'other': 'The AI service could not process this request.',
}
_STATUS_KINDS = {402: 'billing', 401: 'api_key', 403: 'access', 404: 'model', 429: 'rate_limit'}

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

# Causes some providers report under a 400 or 429 instead of 401 or 402.
_API_KEY_MARKERS = ('api_key_invalid', 'api key not valid')  # Gemini 400
_BILLING_MARKERS = (
    'prepayment credits are depleted',  # Gemini
    'credit balance is too low',        # Claude 400
    'insufficient_quota',               # OpenAI 429
)


def failure_message(exc, is_admin=False):
    """The message to show for exc. Errors that didn't come from an AI provider get GENERIC_FAILURE."""
    provider = _provider(exc)
    if provider is None:
        return GENERIC_FAILURE
    kind = _kind(exc)
    if kind in _ADMIN_MESSAGES:
        return _ADMIN_MESSAGES[kind].format(provider=provider) if is_admin else ADMIN_ACTION_NEEDED
    return _USER_MESSAGES[kind]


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
    if any(cls.__name__ in _TIMEOUT_CLASSES for cls in type(exc).__mro__):
        return 'timeout'
    status = _http_status(exc)
    if status in (400, 429):
        text = str(exc).lower()
        if any(marker in text for marker in _API_KEY_MARKERS):
            return 'api_key'
        if any(marker in text for marker in _BILLING_MARKERS):
            return 'billing'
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
