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


"""Slow models: the companion page waits for the task, and AI checks can have their own worker."""

import os
import tomllib
from datetime import timedelta

import pytest

from app import db
from app.celery_tasks import tasks_ai_check
from app.celery_tasks.tasks_companion import companion_ask_task
from app.celery_tasks.tasks_kill_criteria import suggest_kill_criterion_task
from app.models import BackgroundTask
from app.utils.time_utils import now_utc
from celery_app import AI_CHECK_QUEUE, ai_check_routes, celery
from config import Config
from unittests.companion_js import companion_js

ROOT = os.path.join(os.path.dirname(__file__), '..')


def _read(path):
    with open(os.path.join(ROOT, path), encoding='utf-8') as handle:
        return handle.read()


def test_the_page_outwaits_the_companion_task():
    assert companion_ask_task.soft_time_limit == Config.COMPANION_SOFT_TIME_LIMIT
    assert companion_ask_task.soft_time_limit < companion_ask_task.time_limit < Config.COMPANION_WAIT_SECONDS


def test_the_page_takes_its_wait_from_config():
    assert 'data-wait-seconds="{{ config.COMPANION_WAIT_SECONDS }}"' in _read(
        'app/templates/main/_companion_widget.html')
    source = companion_js()
    assert 'root.dataset.waitSeconds' in source
    assert 'timeoutMs = this.waitMs' in source


@pytest.mark.parametrize('age_offset, status', [(-60, 'running'), (60, 'failed')])
def test_a_dead_companion_task_is_reported_as_failed(client_logged_in, age_offset, status):
    client, user_id = client_logged_in
    created = now_utc().replace(tzinfo=None) - timedelta(seconds=Config.COMPANION_HARD_TIME_LIMIT + age_offset)
    db.session.add(BackgroundTask(id='t-old', user_id=user_id, task_type='companion_ask',
                                  status='running', created_at=created))
    db.session.commit()
    response = client.get('/companion/ask/status/t-old')
    assert response.get_json()['data']['status'] == status


def test_ai_checks_stay_on_the_default_queue_unless_switched_on():
    assert ai_check_routes(False) == {}


def test_every_ai_check_stage_goes_to_its_own_queue_when_switched_on():
    routes = ai_check_routes(True)
    stages = {name for name in celery.tasks
              if name.startswith('app.celery_tasks.tasks_ai_check.') and not name.endswith('reap_task')}
    assert set(routes) == stages
    assert all(route == {'queue': AI_CHECK_QUEUE} for route in routes.values())


def test_the_ai_check_worker_serves_that_queue():
    command = tomllib.loads(_read('railway.ai-check-worker.toml'))['deploy']['startCommand']
    assert f'--queues={AI_CHECK_QUEUE} ' in command


def test_the_page_outwaits_the_kill_criterion_task():
    task = suggest_kill_criterion_task
    assert task.soft_time_limit == Config.KILL_CRITERION_SOFT_TIME_LIMIT
    assert (task.soft_time_limit < task.time_limit < Config.KILL_CRITERION_STALL_SECONDS
            < Config.KILL_CRITERION_WAIT_SECONDS)
    assert 'data-wait-seconds="{{ config.KILL_CRITERION_WAIT_SECONDS }}"' in _read(
        'app/journal_enhanced/templates/knowledge_hub/_mistakes_tab.html')
    assert "getAttribute('data-wait-seconds')" in _read('app/static/js/mistake-criterion.js')


@pytest.fixture
def gather_calls(app_context, _app, monkeypatch):
    """Runs the Gather task in the test app, recording the run ids that reach the stage."""
    calls = []
    monkeypatch.setattr(tasks_ai_check, 'create_app', lambda: _app)
    monkeypatch.setattr(tasks_ai_check, '_gather', lambda run_id, gaps, final_attempt: calls.append(run_id))
    return calls


def test_gather_sweeps_downloads_on_its_own_worker(gather_calls, _app, monkeypatch, tmp_path):
    monkeypatch.setitem(_app.config, 'UPLOAD_FOLDER', str(tmp_path))
    old = tmp_path / 'ai_check' / '999999'  # no such run
    old.mkdir(parents=True)
    (old / '1.html').write_text('downloaded page')
    tasks_ai_check.ai_check_gather_task.run(7)
    assert not old.exists()
    assert gather_calls == [7]


def test_a_failed_sweep_does_not_stop_gather(gather_calls, monkeypatch):
    def broken():
        raise OSError('disk')
    monkeypatch.setattr(tasks_ai_check, 'sweep_stale_run_files', broken)
    tasks_ai_check.ai_check_gather_task.run(7)
    assert gather_calls == [7]
