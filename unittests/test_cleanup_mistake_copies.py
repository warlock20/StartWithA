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

"""cleanup_mistake_copies.py: which notes it finds, and that it changes only those asked for."""

import json

import pytest

from app import db
from app.models import LearningNote, MistakeLog
from cleanup_mistake_copies import CleanupError, apply, classify, report

from conftest import _make_user


def _mistake(user, title, **kwargs):
    mistake = MistakeLog(**{
        'user_id': user.id, 'title': title, 'description': 'What happened', 'mistake_type': 'timing',
        'lesson_learned': f'Lesson of {title}', 'severity': 5, 'prevention_steps': ['one', 'two'], **kwargs})
    db.session.add(mistake)
    db.session.commit()
    return mistake


def _copy(mistake, **changes):
    """The note that logging the mistake used to save."""
    steps = mistake.prevention_steps
    return _save(**{
        'user_id': mistake.user_id, 'title': f'Mistake: {mistake.title}', 'lesson': mistake.lesson_learned,
        'category': 'mistake', 'context': mistake.description, 'how_to_apply': '; '.join(steps) if steps else None,
        'company_id': mistake.company_id, 'source_type': 'experience', 'importance': mistake.severity, **changes})


def _save(**fields):
    note = LearningNote(**fields)
    db.session.add(note)
    db.session.commit()
    return note


def _groups():
    return {note.id: group for group, note, _ in classify()}


def test_groups(app_context, capsys):
    user, other = _make_user(), _make_user('other@example.com')
    own = {'user_id': user.id, 'title': 'Own', 'lesson': 'x', 'category': 'mistake'}
    mistake = _mistake(user, 'A')
    expected = {
        _copy(mistake).id: 'exact',
        _copy(_mistake(user, 'B', prevention_steps=[])).id: 'exact',
        _copy(mistake, times_reviewed=3).id: 'exact',  # only opened
        # Opened in the old edit form and saved as it was
        _copy(mistake, knowledge_type='', source_detail='', examples=[]).id: 'exact',
        _copy(mistake, is_favorite=True).id: 'starred',
        _copy(mistake, topic_tags=['moat']).id: 'edited',
        _copy(mistake, context='More detail').id: 'edited',
        _copy(mistake, category='valuation').id: 'edited',
        _copy(mistake, lesson='Another lesson').id: 'unmatched',
        _copy(mistake, user_id=other.id).id: 'unmatched',  # another user's mistake
        _save(**own, knowledge_type='principle').id: 'filed',
        _save(**own, knowledge_type='').id: 'changed',
    }
    _save(**{**own, 'category': 'valuation'})  # not a case for this

    assert _groups() == expected
    report(classify())
    assert 'exact: 4' in capsys.readouterr().out


def test_apply_changes_only_the_given_notes_and_backs_them_up(app_context, tmp_path):
    user = _make_user()
    mistake = _mistake(user, 'A')
    gone, kept = _copy(mistake), _copy(mistake)
    changed = _save(user_id=user.id, title='Own', lesson='x', category='mistake')
    gone_id, backup = gone.id, tmp_path / 'backup.json'

    apply([gone_id], [changed.id], backup)

    db.session.expire_all()
    assert db.session.get(LearningNote, gone_id) is None
    assert kept.category == 'mistake' and changed.category is None
    assert MistakeLog.query.count() == 1
    saved = {row['id']: row for row in json.loads(backup.read_text(encoding='utf-8'))}
    assert set(saved) == {gone_id, changed.id}
    assert set(saved[gone_id]) == {column.name for column in LearningNote.__table__.columns}
    assert saved[changed.id]['category'] == 'mistake'


def test_apply_refuses_notes_of_another_group(app_context, tmp_path):
    user = _make_user()
    mistake = _mistake(user, 'A')
    exact, starred = _copy(mistake), _copy(mistake, is_favorite=True)
    backup = tmp_path / 'backup.json'
    for delete, clear in (([exact.id, starred.id], []), ([], [exact.id]), ([999999], [])):
        with pytest.raises(CleanupError):
            apply(delete, clear, backup)
    assert LearningNote.query.count() == 2 and not backup.exists()

    backup.write_text('an earlier backup')
    with pytest.raises(FileExistsError):
        apply([exact.id], [], backup)
    assert LearningNote.query.count() == 2 and backup.read_text() == 'an earlier backup'
