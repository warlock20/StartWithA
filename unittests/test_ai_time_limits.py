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
from app.celery_tasks.tasks_companion import companion_ask_task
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
