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
Make a provider SDK's requests end when the Celery task's soft time limit hits.

The anthropic SDK, and the openai SDK in some versions, treat any Exception raised
while sending as a lost connection and send the request again, so a task would run
on past its time limit. Build the SDK's client with `http_client(sdk)` and wrap each
request in `stop_at_time_limit()`. Lost connections are still retried.
"""

from contextlib import contextmanager

from celery.exceptions import SoftTimeLimitExceeded


class _TimeLimitReached(BaseException):
    """Carries SoftTimeLimitExceeded out of the SDK, which lets a BaseException through.

    Never leaves the provider: see stop_at_time_limit.
    """


class _TimeLimitMixin:
    def send(self, *args, **kwargs):
        try:
            return super().send(*args, **kwargs)
        except SoftTimeLimitExceeded as e:
            raise _TimeLimitReached from e


def http_client(sdk, **kwargs):
    """The default HTTP client of `sdk` (the anthropic or openai module), made to stop at the limit."""
    return type('TimeLimitHttpxClient', (_TimeLimitMixin, sdk.DefaultHttpxClient), {})(**kwargs)


@contextmanager
def stop_at_time_limit():
    """Wrap every SDK request in this, so that callers see SoftTimeLimitExceeded."""
    try:
        yield
    except _TimeLimitReached as e:
        raise e.__cause__
