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

"""Time spent is no longer part of the research quality score.

The score read project.total_hours_spent, which only counted closed work
sessions. Checklist steps never closed theirs, so a finished project scored
on the minute or so spent submitting the thesis (Time Investment 2%).
"""

import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import db
from app.models import ResearchProject, ResearchTemplate, WorkSession
from app.models.company import Company
from app.models.user import User
from app.services.research_quality import ResearchQualityCalculator
from app.utils.time_utils import now_utc

CHECKLIST_STEP = {'type': 'checklist', 'name': 'Checklist', 'config': {}}
THESIS_STEP = {'type': 'thesis_writing', 'name': 'Investment Thesis'}


def _metrics(minutes):
    return {
        'questions_answered': 10, 'questions_total': 10,
        'answer_lengths': [300] * 10, 'satisfaction_ratings': ['satisfied'] * 10,
        'time_spent_minutes': minutes, 'documents_analyzed': 3,
        'had_financial_analysis': True, 'had_competitive_analysis': True,
        'had_management_review': True, 'had_valuation_model': False,
        'user_id': None,
    }


def test_weights_cover_the_whole_score_without_time():
    weights = ResearchQualityCalculator.WEIGHTS
    assert 'time' not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-9


def test_time_spent_does_not_change_the_score(app_context):
    calc = ResearchQualityCalculator()
    quick = calc.calculate_score(metrics=_metrics(1))
    long = calc.calculate_score(metrics=_metrics(600))

    assert quick.overall_score == long.overall_score
    assert not hasattr(quick, 'time_score')
    assert not any('time' in tip.lower() for tip in quick.improvement_tips)
    # Still reported, just not graded
    assert quick.research_duration_minutes == 1


def _project_with_open_checklist_session(email):
    user = User(email=email)
    db.session.add(user)
    db.session.flush()
    company = Company(name='Roko AB', ticker_symbol='ROKO-B.ST', user_id=user.id)
    db.session.add(company)
    db.session.flush()
    template = ResearchTemplate(user_id=user.id, name='T', workflow_steps=[])
    db.session.add(template)
    db.session.flush()
    project = ResearchProject(
        user_id=user.id, company_id=company.id, template_id=template.id,
        project_name='Deep Dive', workflow_snapshot=[CHECKLIST_STEP, THESIS_STEP])
    db.session.add(project)
    db.session.flush()
    session = WorkSession(
        project_id=project.id, user_id=user.id, step_index=0,
        step_name='Checklist', start_time=now_utc() - timedelta(days=3))
    db.session.add(session)
    db.session.commit()
    return user.id, project.id, session.id


def test_completing_a_checklist_step_closes_its_session_without_credit(_app, app_context):
    user_id, project_id, session_id = _project_with_open_checklist_session('roko@example.com')
    client = _app.test_client()
    with client.session_transaction() as flask_session:
        flask_session['_user_id'] = str(user_id)
        flask_session['_fresh'] = True

    resp = client.get(f'/research/workflow/projects/{project_id}/complete-research-step/0')
    assert resp.status_code == 302

    db.session.expire_all()
    session = db.session.get(WorkSession, session_id)
    project = db.session.get(ResearchProject, project_id)
    assert session.end_time is not None
    # Three days of wall time is not research time
    assert session.duration_minutes is None
    assert not project.total_hours_spent
    # No longer counted as an active session on the project dashboard
    assert project.total_time_including_active == 0.0
