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

"""Entry labels (the reusable picker) and the slimmer journal forms."""

import os
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import db
from app.models import EntryLabel, JournalEntry, LearningNote, MistakeLog
from app.services.entry_labels import (LabelError, add_label, delete_label, label_text,
                                       list_labels)

from conftest import _make_company, _make_user

LABELS = '/journal/api/labels'


def _client_for(app, user):
    user.username = user.username or 'tester'
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


def _note(user, **kwargs):
    note = LearningNote(user_id=user.id, title='CET1', lesson='Capital over RWA', **kwargs)
    db.session.add(note)
    db.session.commit()
    return note


def _values(user, kind):
    return [item['value'] for item in list_labels(user.id, kind)]


@pytest.mark.parametrize('kind, value, text', [
    ('mistake_type', 'thesis_drift', 'Thesis Drift'),
    ('mistake_type', "buyer's remorse", "buyer's remorse"),
    ('mistake_type', 'portfolio', 'portfolio'),  # a key of another kind
    ('wisdom_category', 'portfolio', 'Portfolio Management'),
    ('wisdom_category', 'market_wisdom', 'Market Wisdom'),  # from an earlier form
    ('wisdom_category', 'CET1 ratio', 'CET1 ratio'),
    ('entry_type', 'insight', 'Insight'), ('entry_type', '', ''), ('entry_type', None, '')])
def test_label_text(kind, value, text):
    assert label_text(value, kind) == text


def test_mistake_is_not_a_wisdom_category(app_context):
    user = _make_user()
    _note(user, category='mistake')  # left over from the old form

    assert 'mistake' not in _values(user, 'wisdom_category')
    with pytest.raises(LabelError):
        add_label(user.id, 'wisdom_category', 'Mistake')


def test_values_on_older_entries_are_listed(app_context):
    user = _make_user()
    _note(user, category='market_wisdom')

    item = next(i for i in list_labels(user.id, 'wisdom_category') if i['value'] == 'market_wisdom')

    assert (item['label'], item['count']) == ('Market Wisdom', 1)


def test_log_entry_types_are_not_offered(app_context):
    user = _make_user()
    db.session.add(JournalEntry(user_id=user.id, content='x', entry_type='red_flag'))
    db.session.commit()

    assert 'red_flag' not in _values(user, 'entry_type')
    with pytest.raises(LabelError):
        add_label(user.id, 'entry_type', 'Red Flag')


def test_adding_the_same_name_twice_returns_the_first(app_context):
    user = _make_user()
    first = add_label(user.id, 'wisdom_category', '  Banking  sector ')

    assert first['label'] == 'Banking sector'
    assert add_label(user.id, 'wisdom_category', 'banking_SECTOR')['id'] == first['id']
    assert add_label(user.id, 'wisdom_category', 'portfolio management')['value'] == 'portfolio'


@pytest.mark.parametrize('name', ['', '   ', None, 123, ['a'], '__', '\x00', '\u200b', 'x' * 51])
def test_bad_names_are_refused(app_context, name):
    with pytest.raises(LabelError):
        add_label(_make_user().id, 'entry_type', name)


def test_invisible_characters_do_not_make_a_new_name(app_context):
    user = _make_user()
    first = add_label(user.id, 'wisdom_category', 'Banking')

    assert add_label(user.id, 'wisdom_category', 'Ban\u200bking\x00')['id'] == first['id']
    with pytest.raises(LabelError):
        add_label(user.id, 'wisdom_category', '\uff2d\uff49\uff53\uff54\uff41\uff4b\uff45')  # full-width 'Mistake'


def test_parallel_adds_of_near_identical_names_make_one_label(_app, app_context):
    user = _make_user()
    user_id = user.id
    db.session.commit()

    def add(name):
        with _app.app_context():
            return add_label(user_id, 'wisdom_category', name)['id']

    with ThreadPoolExecutor(8) as pool:
        for i in range(5):
            names = [f'Race {i}', f'race {i}', f'RACE {i}', f'race_{i}'] * 2
            assert len(set(pool.map(add, names))) == 1


def test_only_an_unused_label_can_be_deleted(app_context):
    user = _make_user()
    label = db.session.get(EntryLabel, add_label(user.id, 'wisdom_category', 'Banking')['id'])
    note = _note(user, category='Banking')

    with pytest.raises(LabelError, match='used by 1 entry'):
        delete_label(label)
    db.session.delete(note)
    db.session.commit()
    delete_label(label)

    assert 'Banking' not in _values(user, 'wisdom_category')


def test_removed_starters_stay_removed(app_context):
    user = _make_user()
    while labels := list_labels(user.id, 'wisdom_category'):
        delete_label(db.session.get(EntryLabel, labels[0]['id']))

    assert _values(user, 'wisdom_category') == []
    add_label(user.id, 'wisdom_category', 'Banking')
    assert _values(user, 'wisdom_category') == ['Banking']


def test_a_removed_label_returns_when_added_or_used_again(app_context):
    user = _make_user()
    for name in ('banks', 'macro'):
        delete_label(db.session.get(EntryLabel, add_label(user.id, 'wisdom_category', name)['id']))

    assert add_label(user.id, 'wisdom_category', 'Banks')['value'] == 'Banks'
    _note(user, category='macro')  # e.g. from a form that was still open
    assert {'Banks', 'macro'} <= set(_values(user, 'wisdom_category'))


@pytest.mark.parametrize('name', ['Banks', 'banks', 'BANKS'])
def test_adding_back_a_name_that_older_entries_spelled_two_ways(app_context, name):
    user = _make_user()
    notes = [_note(user, category=value) for value in ('Banks', 'banks')]
    _values(user, 'wisdom_category')
    for note in notes:
        db.session.delete(note)
    db.session.commit()
    for label in EntryLabel.query.filter(EntryLabel.user_id == user.id,
                                         EntryLabel.value.in_(('Banks', 'banks'))).all():
        delete_label(label)

    assert add_label(user.id, 'wisdom_category', name)['value'] == name
    assert add_label(user.id, 'wisdom_category', 'bAnKs')['value'] == name  # the one on the list
    assert [v for v in _values(user, 'wisdom_category') if v.lower() == 'banks'] == [name]


def test_a_blank_type_is_never_saved(_app, app_context):
    user = _make_user()
    client = _client_for(_app, user)
    client.post('/journal/entry/new', data={
        'entry_category': 'mistake', 'title': 't', 'description': 'd',
        'lesson_learned': 'l', 'mistake_type': ' '})
    assert MistakeLog.query.filter_by(user_id=user.id).one().mistake_type == 'analysis_error'

    client.post('/journal/entry/new', data={'content': 'c', 'entry_type': 'Sector lesson'})
    entry = JournalEntry.query.filter_by(user_id=user.id).one()
    client.post(f'/journal/entry/{entry.id}/edit', data={'content': 'changed', 'entry_type': ''})
    db.session.refresh(entry)
    assert (entry.content, entry.entry_type) == ('changed', 'Sector lesson')


@pytest.mark.parametrize('sent, stored', [({}, None), ({'severity': ''}, None), ({'severity': 'x'}, None),
                                          ({'severity': '0'}, None), ({'severity': '8'}, 8), ({'severity': '99'}, 10)])
def test_severity_is_only_stored_when_rated(_app, app_context, sent, stored):
    user = _make_user()
    _client_for(_app, user).post('/journal/entry/new', data={
        'entry_category': 'mistake', 'title': 't', 'description': 'd', 'lesson_learned': 'l',
        'contributing_factors': 'rushed', **sent})
    mistake = MistakeLog.query.filter_by(user_id=user.id).one()
    db.session.refresh(mistake)
    assert (mistake.severity, mistake.contributing_factors) == (stored, ['rushed'])


def test_an_unrated_mistake_shows_no_severity(_app, app_context):
    user = _make_user()
    company = _make_company(user.id)
    for title, severity in (('Unrated', None), ('Mild', 2), ('Grave', 8)):
        db.session.add(MistakeLog(user_id=user.id, company_id=company.id, title=title, description='d',
                                  mistake_type='timing', lesson_learned='l', severity=severity,
                                  process_changes='Written before the field was removed'))
    db.session.commit()
    client = _client_for(_app, user)

    page = client.get('/journal/knowledge-hub?type=mistake&sort=severity').get_data(as_text=True)
    assert 'None/10' not in page and 'Severity 8/10' in page
    assert page.index('>Grave<') < page.index('>Mild<') < page.index('>Unrated<')
    assert 'Written before the field was removed' in page

    page = client.get(f'/journal/knowledge-hub?type=all&company_id={company.id}').get_data(as_text=True)
    assert 'data-severity="None"' not in page and 'data-severity="8"' in page
    assert 'avg severity 5.0' in page  # the unrated one doesn't count


def test_label_api(_app, app_context):
    user = _make_user()
    client = _client_for(_app, user)

    added = client.post(f'{LABELS}/entry_type', json={'name': 'Sector lesson'}).get_json()['label']
    assert added in client.get(f'{LABELS}/entry_type').get_json()['labels']
    assert client.post(f'{LABELS}/entry_type', json={'name': ' '}).status_code == 400
    for body in ([1], 'text', {'name': {'a': 1}}):
        assert client.post(f'{LABELS}/entry_type', json=body).status_code == 400
    assert 'mistake' in client.get(f'{LABELS}/wisdom_category').get_json()['reserved']
    assert client.get(f'{LABELS}/nope').status_code == 404
    _note(user, category='macro')
    macro = next(i for i in list_labels(user.id, 'wisdom_category') if i['value'] == 'macro')
    assert client.delete(f"{LABELS}/{macro['id']}").status_code == 409
    assert client.delete(f"{LABELS}/{added['id']}").status_code == 200


def test_labels_are_private_to_their_user(_app, app_context):
    owner, other = _make_user(), _make_user('other@example.com')
    label = add_label(owner.id, 'entry_type', 'Mine')

    assert 'Mine' not in _values(other, 'entry_type')
    assert _client_for(_app, other).delete(f"{LABELS}/{label['id']}").status_code == 404


def test_editing_wisdom_keeps_fields_the_form_does_not_show(_app, app_context):
    user = _make_user()
    company = _make_company(user.id, 'Bank Co', 'BANK')
    note = _note(user, category='accounting', examples=['Vidrala'], context='ctx',
                 how_to_apply='apply', knowledge_type='fact', importance=8, source_author='Marks')
    client = _client_for(_app, user)
    assert client.get(f'/journal/learning-notes/{note.id}/edit').status_code == 200

    client.post(f'/journal/learning-notes/{note.id}/edit', data={
        'title': 'CET1 ratio', 'lesson': 'L', 'category': 'accounting',
        'topic_tags': 'banks', 'company_id': company.id})
    db.session.refresh(note)

    assert (note.title, note.category, note.topic_tags) == ('CET1 ratio', 'accounting', ['banks'])
    assert (note.examples, note.context, note.how_to_apply) == (['Vidrala'], 'ctx', 'apply')
    assert (note.knowledge_type, note.importance, note.source_author) == ('fact', 8, 'Marks')
    assert note.company_id == company.id


def test_wisdom_cannot_be_linked_to_another_users_company(_app, app_context):
    user = _make_user()
    theirs = _make_company(_make_user('other@example.com').id, 'Theirs', 'THEM')
    note = _note(user)

    _client_for(_app, user).post(f'/journal/learning-notes/{note.id}/edit', data={
        'title': 't', 'lesson': 'l', 'company_id': theirs.id})
    db.session.refresh(note)

    assert note.company_id is None


def test_editing_research_keeps_fields_the_form_does_not_show(_app, app_context):
    user = _make_user()
    entry = JournalEntry(user_id=user.id, content='c', entry_type='accounting_note',
                         sentiment='bullish', conviction_level=7, key_insight='k',
                         action_items=['a'], questions_raised=['q'])
    db.session.add(entry)
    db.session.commit()
    client = _client_for(_app, user)
    html = client.get(f'/journal/entry/{entry.id}/edit').get_data(as_text=True)
    assert 'initialValue: "accounting_note"' in html

    client.post(f'/journal/entry/{entry.id}/edit', data={
        'title': 'T', 'entry_type': 'accounting_note', 'content': 'new', 'source': 'FT'})
    db.session.refresh(entry)

    assert (entry.title, entry.content, entry.source) == ('T', 'new', 'FT')
    assert entry.entry_type == 'accounting_note'
    assert (entry.sentiment, entry.conviction_level, entry.key_insight) == ('bullish', 7, 'k')
    assert (entry.action_items, entry.questions_raised) == (['a'], ['q'])


def test_custom_mistake_type_is_saved_and_filters_the_mistakes_tab(_app, app_context):
    user = _make_user()
    client = _client_for(_app, user)
    for title, kind in (('Chased a rally', 'FOMO buying'), ('Sold early', 'timing')):
        client.post('/journal/entry/new', data={
            'entry_category': 'mistake', 'title': title, 'description': 'd',
            'lesson_learned': 'l', 'mistake_type': kind})

    assert MistakeLog.query.filter_by(user_id=user.id).count() == 2
    assert LearningNote.query.filter_by(user_id=user.id).count() == 0  # no copy in wisdom
    html = client.get('/journal/knowledge-hub?type=mistake&mistake_type=FOMO+buying').get_data(as_text=True)
    assert 'FOMO buying mistakes' in html
    assert 'id="mistake-list-title"' in html


@pytest.mark.parametrize('category', ['research', 'wisdom', 'mistake'])
def test_new_entry_form_has_no_removed_fields(_app, app_context, category):
    html = _client_for(_app, _make_user()).get(
        f'/journal/entry/new?category={category}').get_data(as_text=True)

    assert html.count('window.initLabelPicker(') == 3
    for name in ('sentiment', 'conviction', 'key_insight', 'knowledge_type', 'importance', 'examples'):
        assert f'name="{name}"' not in html


def test_entry_page_has_no_dead_review_buttons(_app, app_context):
    user = _make_user()
    entry = JournalEntry(user_id=user.id, content='c', title='T', entry_type='CET1 ratio')
    db.session.add(entry)
    db.session.commit()

    html = _client_for(_app, user).get(f'/journal/entry/{entry.id}').get_data(as_text=True)

    assert 'CET1 ratio' in html
    assert 'Pending Review' not in html and 'openEntryReviewModal' not in html
