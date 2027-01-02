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

"""Provider-agnostic tool-calling types + agentic loop (Tasks 3-5)."""

import inspect
import json
import os
import sys
from types import SimpleNamespace

import httpx
import openai
import pytest
from celery.exceptions import SoftTimeLimitExceeded

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app.services.ai import ai_service
from app.services.ai.providers import claude as claude_module
from app.services.ai.providers import deepseek as deepseek_module
from app.services.ai.providers.base import AIProvider
from app.services.ai.providers.claude import ClaudeProvider
from app.services.ai.providers.deepseek import DeepseekProvider
from app.services.ai.providers.gemini import GeminiProvider
from app.services.ai.providers.time_limit import http_client
from app.services.ai.tool_calling import (
    AnswerCutOff, ToolSpec, ToolCall, ToolResult, TurnResult, ToolLoopResult, run_tool_loop,
)
from app.services.argos.tools import ToolExecutor


# --------------------------------------------------------------------------
# Task 3 — types
# --------------------------------------------------------------------------

def test_toolspec_roundtrips():
    spec = ToolSpec(name="ping", description="d", parameters={"type": "object", "properties": {}})
    assert spec.name == "ping"
    call = ToolCall(id="1", name="ping", arguments={})
    res = ToolResult(id="1", content="pong")
    assert res.id == call.id


# --------------------------------------------------------------------------
# Task 4 — the agentic loop (fake provider, no network)
# --------------------------------------------------------------------------

def _fake_provider(script):
    """A provider whose generate_turn returns scripted TurnResults in order.

    Its signature matches the provider contract (`AIProvider.generate_turn`), and it
    records the google_search flag each turn was asked for in `.google_search_seen`.
    """
    state = {'i': 0}

    class FakeProvider:
        google_search_seen = []

        def supports_tools(self):
            return True

        def generate_turn(self, messages, tools, system=None, max_tokens=1024,
                          temperature=0.3, google_search=False):
            self.google_search_seen.append(google_search)
            step = script[state['i']]
            state['i'] += 1
            return TurnResult(text=step.get('text'), tool_calls=step.get('tool_calls', []))

    return FakeProvider()


def test_loop_executes_tool_then_answers():
    provider = _fake_provider([
        {'tool_calls': [ToolCall(id='a', name='get', arguments={'x': 1})]},
        {'text': 'final answer'},
    ])
    seen = []

    def executor(call):
        seen.append(call.name)
        return ToolResult(id=call.id, content='DATA')

    result = run_tool_loop(provider, [{'role': 'user', 'content': 'q'}],
                           [ToolSpec('get', 'd', {'type': 'object', 'properties': {}})],
                           executor, max_hops=5)
    assert result.text == 'final answer'
    assert result.hops == 1
    assert seen == ['get']


def test_loop_stops_at_hop_cap():
    script = [{'tool_calls': [ToolCall(id=str(i), name='get', arguments={})]} for i in range(10)]
    script.append({'text': 'forced'})
    provider = _fake_provider(script)

    def executor(call):
        return ToolResult(id=call.id, content='D')

    result = run_tool_loop(provider, [{'role': 'user', 'content': 'q'}],
                           [ToolSpec('get', 'd', {'type': 'object', 'properties': {}})],
                           executor, max_hops=3)
    assert result.hops == 3  # capped


def test_loop_passes_google_search_to_every_turn():
    provider = _fake_provider([
        {'tool_calls': [ToolCall(id='a', name='get', arguments={})]},
        {'text': 'done'},
    ])
    run_tool_loop(provider, [{'role': 'user', 'content': 'q'}],
                  [ToolSpec('get', 'd', {'type': 'object', 'properties': {}})],
                  lambda c: ToolResult(id=c.id, content='D'), google_search=True)
    assert provider.google_search_seen == [True, True]


# --------------------------------------------------------------------------
# Provider contract — every tool-capable provider takes the loop's arguments
# --------------------------------------------------------------------------

@pytest.mark.parametrize('provider_cls', [AIProvider, ClaudeProvider, DeepseekProvider, GeminiProvider])
def test_generate_turn_accepts_google_search(provider_cls):
    """run_tool_loop always passes google_search, so every provider must accept it."""
    assert 'google_search' in inspect.signature(provider_cls.generate_turn).parameters


class _FakeClaudeClient:
    """Stands in for anthropic.Anthropic: one scripted response per messages.create."""

    def __init__(self, responses):
        self.calls = []
        self._responses = list(responses)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **params):
        self.calls.append(params)
        return SimpleNamespace(content=self._responses.pop(0))


def _claude_provider(monkeypatch, responses):
    monkeypatch.setattr(claude_module, '_anthropic_available', True)
    provider = ClaudeProvider()
    provider._client = _FakeClaudeClient(responses)
    return provider


@pytest.mark.usefixtures('app_context')
def test_loop_runs_on_claude(monkeypatch):
    """The companion routed to Claude used to crash: generate_turn rejected google_search."""
    provider = _claude_provider(monkeypatch, [
        [SimpleNamespace(type='tool_use', id='t1', name='get', input={'x': 1})],
        [SimpleNamespace(type='text', text='final answer')],
    ])
    result = run_tool_loop(provider, [{'role': 'user', 'content': 'q'}],
                           [ToolSpec('get', 'd', {'type': 'object', 'properties': {}})],
                           lambda c: ToolResult(id=c.id, content='DATA'))
    assert result.text == 'final answer'
    assert result.hops == 1
    assert len(provider._client.calls) == 2


@pytest.mark.usefixtures('app_context')
def test_claude_refuses_google_search(monkeypatch):
    """Claude has no Google Search grounding; asking for it must fail, not answer ungrounded."""
    provider = _claude_provider(monkeypatch, [[SimpleNamespace(type='text', text='x')]])
    with pytest.raises(NotImplementedError, match='Google Search'):
        provider.generate_turn([{'role': 'user', 'content': 'q'}], [], google_search=True)
    assert provider._client.calls == []


def _claude_provider_over_http(monkeypatch, handle):
    """A ClaudeProvider on the real anthropic SDK, with HTTP answered by `handle`."""
    monkeypatch.setattr(claude_module, 'http_client',
                        lambda sdk: http_client(sdk, transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(claude_module.get_ai_config(), 'claude_api_key', 'test')
    monkeypatch.setattr(claude_module, '_anthropic_available', True)
    return ClaudeProvider()


@pytest.mark.usefixtures('app_context')
@pytest.mark.parametrize('ask', [
    lambda p: p.generate_turn([{'role': 'user', 'content': 'q'}], []),
    lambda p: p.generate_text('q'),
    lambda p: p.create_message({'model': 'm', 'max_tokens': 9,
                                'messages': [{'role': 'user', 'content': 'q'}]}),
], ids=['generate_turn', 'generate_text', 'create_message'])
def test_time_limit_stops_a_claude_request(monkeypatch, ask):
    """The SDK takes the exception for a lost connection and would send the request again."""
    requests = []

    def handle(request):
        requests.append(request)
        raise SoftTimeLimitExceeded()

    provider = _claude_provider_over_http(monkeypatch, handle)
    with pytest.raises(SoftTimeLimitExceeded):
        ask(provider)
    assert len(requests) == 1


@pytest.mark.usefixtures('app_context')
def test_claude_still_retries_a_lost_connection(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ConnectError('lost')
        return httpx.Response(200, json={
            'id': 'm', 'type': 'message', 'role': 'assistant', 'model': 'm',
            'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
            'stop_sequence': None, 'usage': {'input_tokens': 1, 'output_tokens': 1}})

    provider = _claude_provider_over_http(monkeypatch, handle)
    assert provider.generate_turn([{'role': 'user', 'content': 'q'}], []).text == 'ok'
    assert len(requests) == 2


class _OutOfTimeTransport:
    """Hits the time limit on the first request. Works with httpx and httpx2, which
    the openai SDK uses depending on its version."""

    def __init__(self):
        self.requests = 0

    def handle_request(self, request):
        self.requests += 1
        raise SoftTimeLimitExceeded()

    def close(self):
        pass


@pytest.mark.usefixtures('app_context')
@pytest.mark.parametrize('ask', [
    lambda p: p.generate_turn([{'role': 'user', 'content': 'q'}], []),
    lambda p: p.generate_text('q'),
    lambda p: p.generate_json('q'),
], ids=['generate_turn', 'generate_text', 'generate_json'])
def test_time_limit_stops_a_deepseek_request(monkeypatch, ask):
    """Some openai versions send the request again, as the anthropic SDK does."""
    transport = _OutOfTimeTransport()
    monkeypatch.setattr(deepseek_module, 'http_client', lambda sdk: http_client(sdk, transport=transport))
    monkeypatch.setattr(deepseek_module.get_ai_config(), 'deepseek_api_key', 'test')
    provider = DeepseekProvider()
    with pytest.raises(SoftTimeLimitExceeded):
        ask(provider)
    assert transport.requests == 1


def test_time_limit_during_a_tool_ends_the_answer(monkeypatch):
    """It must not reach the model as one more failed tool, or the loop keeps going."""
    def out_of_time(self, args):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(ToolExecutor, '_get_agenda', out_of_time)
    with pytest.raises(SoftTimeLimitExceeded):
        ToolExecutor(1)(ToolCall(id='1', name='get_agenda', arguments={}))


def _deepseek_provider(replies):
    """A DeepseekProvider on the real OpenAI SDK, with HTTP answered from `replies`.

    Returns (provider, requests); `requests` collects the JSON bodies sent.
    """
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        message, finish_reason = replies[len(requests) - 1]
        return httpx.Response(200, json={
            'id': 'r', 'object': 'chat.completion', 'created': 0, 'model': 'm',
            'choices': [{'index': 0, 'finish_reason': finish_reason,
                         'message': {'role': 'assistant', **message}}]})

    provider = DeepseekProvider()
    provider._client = openai.OpenAI(
        api_key='test', base_url='https://deepseek.test',
        http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    return provider, requests


def _deepseek_call(arguments, call_id='c1'):
    return {'id': call_id, 'type': 'function',
            'function': {'name': 'ping', 'arguments': arguments}}


_PING = ToolSpec('ping', 'd', {'type': 'object', 'properties': {}})


@pytest.mark.usefixtures('app_context')
def test_loop_runs_on_deepseek():
    """Parallel calls run, and the turn is replayed with its reasoning."""
    calls = [_deepseek_call('{"q": "x"}'), _deepseek_call('{}', 'c2')]
    provider, requests = _deepseek_provider([
        ({'content': None, 'reasoning_content': 'need data', 'tool_calls': calls}, 'tool_calls'),
        ({'content': 'final answer', 'reasoning_content': 'done'}, 'stop'),
    ])
    assert provider.supports_tools()
    result = run_tool_loop(provider, [{'role': 'user', 'content': 'q'}], [_PING],
                           lambda c: ToolResult(id=c.id, content=f'DATA {c.id}'),
                           system='sys')

    assert result.text == 'final answer'
    assert [c.arguments for c in result.calls] == [{'q': 'x'}, {}]
    assert requests[0]['tools'] == [{'type': 'function', 'function': {
        'name': 'ping', 'description': 'd', 'parameters': _PING.parameters}}]
    assert requests[1]['messages'] == [
        {'role': 'system', 'content': 'sys'},
        {'role': 'user', 'content': 'q'},
        {'role': 'assistant', 'content': '', 'reasoning_content': 'need data',
         'tool_calls': calls},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'DATA c1'},
        {'role': 'tool', 'tool_call_id': 'c2', 'content': 'DATA c2'},
    ]


@pytest.mark.usefixtures('app_context')
def test_deepseek_history_carries_reasoning_content():
    """Saved chat history has no reasoning; DeepSeek rejects the request if the field is absent."""
    provider, requests = _deepseek_provider([({'content': 'ok'}, 'stop')])
    provider.generate_turn([
        {'role': 'user', 'content': 'q1'},
        {'role': 'assistant', 'content': 'a1'},
        {'role': 'user', 'content': 'q2'},
    ], [_PING])
    assert requests[0]['messages'][1] == {
        'role': 'assistant', 'content': 'a1', 'reasoning_content': ''}


@pytest.mark.usefixtures('app_context')
def test_deepseek_final_turn_sends_no_tools():
    """At the hop cap the loop passes no tools, and an empty list must not be sent."""
    provider, requests = _deepseek_provider([
        ({'content': None, 'tool_calls': [_deepseek_call('{}')]}, 'tool_calls'),
        ({'content': None, 'tool_calls': [_deepseek_call('{}')]}, 'tool_calls'),
        ({'content': 'prose'}, 'stop'),
    ])
    result = run_tool_loop(provider, [{'role': 'user', 'content': 'q'}], [_PING],
                           lambda c: ToolResult(id=c.id, content='x'), max_hops=1)
    assert result.text == 'prose'
    assert 'tools' not in requests[2]


@pytest.mark.usefixtures('app_context')
@pytest.mark.parametrize('arguments', ['{"q": ', '[1]'])
def test_deepseek_unusable_arguments_are_reported_to_the_model(arguments):
    """The tool doesn't run on defaults, and the broken JSON isn't sent back to the API."""
    provider, requests = _deepseek_provider([
        ({'content': None, 'tool_calls': [_deepseek_call(arguments)]}, 'tool_calls'),
        ({'content': 'done'}, 'stop'),
    ])
    executed = []
    result = run_tool_loop(provider, [{'role': 'user', 'content': 'q'}], [_PING], executed.append)
    assert result.text == 'done'
    assert executed == []
    assistant, tool = requests[1]['messages'][-2:]
    assert assistant['tool_calls'] == [_deepseek_call('{}')]
    assert tool['tool_call_id'] == 'c1'
    assert 'ping was not run' in json.loads(tool['content'])['error']


@pytest.mark.usefixtures('app_context')
def test_deepseek_empty_arguments_mean_no_arguments():
    provider, _ = _deepseek_provider([
        ({'content': None, 'tool_calls': [_deepseek_call('')]}, 'tool_calls')])
    turn = provider.generate_turn([{'role': 'user', 'content': 'q'}], [_PING])
    assert turn.tool_calls == [ToolCall(id='c1', name='ping', arguments={})]
    assert turn.raw['tool_calls'] == [_deepseek_call('{}')]


@pytest.mark.usefixtures('app_context')
@pytest.mark.parametrize('asked, sent', [(4096, 32_768), (50_000, 50_000)])
def test_deepseek_leaves_room_for_reasoning(asked, sent):
    """Reasoning counts towards max_tokens, so a small answer budget is raised."""
    provider, requests = _deepseek_provider([({'content': 'ok'}, 'stop')])
    provider.generate_turn([{'role': 'user', 'content': 'q'}], [_PING], max_tokens=asked)
    assert requests[0]['max_tokens'] == sent


@pytest.mark.usefixtures('app_context')
def test_deepseek_waits_for_data_but_not_for_a_connection():
    timeouts = []

    def handle(request):
        timeouts.append(request.extensions['timeout'])
        return httpx.Response(400, json={'error': {'message': 'x'}})

    provider, _ = _deepseek_provider([])
    provider._client = openai.OpenAI(
        api_key='test', http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    with pytest.raises(openai.BadRequestError):
        provider.generate_turn([{'role': 'user', 'content': 'q'}], [])
    assert (timeouts[0]['connect'], timeouts[0]['read']) == (5, 120)


@pytest.mark.usefixtures('app_context')
@pytest.mark.parametrize('reason', ['length', 'content_filter', 'insufficient_system_resource'])
def test_deepseek_cut_off_answer_says_so(reason):
    provider, _ = _deepseek_provider([({'content': 'half an ans'}, reason)])
    text = run_tool_loop(provider, [{'role': 'user', 'content': 'q'}], [], None).text
    assert text.startswith('half an ans\n')
    assert 'cut off' in text


@pytest.mark.usefixtures('app_context')
def test_deepseek_cut_off_before_any_answer_is_an_error():
    provider, _ = _deepseek_provider([({'content': None, 'reasoning_content': 'hm'}, 'length')])
    with pytest.raises(AnswerCutOff):
        run_tool_loop(provider, [{'role': 'user', 'content': 'q'}], [], None)


@pytest.mark.usefixtures('app_context')
def test_deepseek_refuses_google_search():
    provider, requests = _deepseek_provider([])
    with pytest.raises(NotImplementedError, match='Google Search'):
        provider.generate_turn([{'role': 'user', 'content': 'q'}], [], google_search=True)
    assert requests == []


# --------------------------------------------------------------------------
# Task 5 — ai_service.generate_with_tools routing
# --------------------------------------------------------------------------

def test_ai_service_generate_with_tools_routes(monkeypatch):
    fake = _fake_provider([{'text': 'ok'}])
    monkeypatch.setattr(ai_service, '_get_provider', lambda *a, **k: fake)
    out = ai_service.generate_with_tools(
        [{'role': 'user', 'content': 'hi'}],
        [ToolSpec('t', 'd', {'type': 'object', 'properties': {}})],
        lambda c: ToolResult(id=c.id, content='x'))
    assert out.text == 'ok'


def test_ai_service_rejects_provider_without_tools(monkeypatch):

    class NoTools:
        def supports_tools(self):
            return False
        model_name = 'no-tools'

    monkeypatch.setattr(ai_service, '_get_provider', lambda *a, **k: NoTools())
    try:
        ai_service.generate_with_tools([{'role': 'user', 'content': 'hi'}], [],
                                       lambda c: ToolResult(id=c.id, content='x'))
        assert False, "expected RuntimeError"
    except RuntimeError as e:
        assert 'tool' in str(e).lower()


if __name__ == '__main__':
    test_toolspec_roundtrips()
    test_loop_executes_tool_then_answers()
    test_loop_stops_at_hop_cap()
    print("PASS (loop tests; pytest for monkeypatch tests)")
