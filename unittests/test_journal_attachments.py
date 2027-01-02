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

"""Files attached to journal notes: upload on create and edit, access, deletion."""

import io
import os
from datetime import datetime

import pytest
from flask import current_app, g

from app import db
from app.models import Company, IdeaPipeline, JournalAttachment, JournalEntry, User
from app.services.journal_attachments import attachment_path

from conftest import _make_company, _make_user

NEW = '/journal/entry/new'


@pytest.fixture
def upload_folder(app_context, tmp_path, monkeypatch):
    monkeypatch.setitem(current_app.config, 'UPLOAD_FOLDER', str(tmp_path / 'uploads'))
    return tmp_path / 'uploads'


@pytest.fixture
def user(upload_folder):
    return _make_user()


def _switch_user():
    """Flask-Login caches the user on g, which the app_context fixture shares between requests."""
    g.pop('_login_user', None)


def _client_for(app, user):
    _switch_user()
    user.username = user.username or user.email
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


@pytest.fixture
def client(_app, user):
    return _client_for(_app, user)


def _post(client, url, *names, **fields):
    files = [(io.BytesIO(f'{i} {name}'.encode()), name) for i, name in enumerate(names)]
    return client.post(url, content_type='multipart/form-data', data={
        'title': 'Note', 'content': 'Text', 'entry_type': 'observation', 'attachments': files, **fields})


def _flashes(client):
    with client.session_transaction() as sess:
        return dict(sess.pop('_flashes', []))


def _entry(user, **kwargs):
    entry = JournalEntry(user_id=user.id, title='Note', content='Text', entry_type='observation', **kwargs)
    db.session.add(entry)
    db.session.commit()
    return entry


def _names():
    return sorted(a.filename for a in JournalAttachment.query.all())


def _files(folder):
    return [path for path in folder.rglob('*') if path.is_file()]


def _submit(client, user, page, *names, **fields):
    """Post the new-entry form, or the edit form of an existing note."""
    url = NEW if page == 'new' else f'/journal/entry/{_entry(user).id}/edit'
    return _post(client, url, *names, **fields)


@pytest.mark.parametrize('page', ['new', 'edit'])
def test_files_are_saved(client, user, upload_folder, page):
    _submit(client, user, page, 'report.pdf', 'chart.PNG')

    assert _names() == ['chart.PNG', 'report.pdf']
    assert {a.entry.user_id for a in JournalAttachment.query.all()} == {user.id}
    assert len(_files(upload_folder / 'journal' / str(user.id))) == 2
    assert 'warning' not in _flashes(client)


def test_editing_keeps_the_earlier_files(client, user):
    _post(client, NEW, 'first.pdf')
    entry = JournalEntry.query.one()
    _post(client, f'/journal/entry/{entry.id}/edit', 'second.pdf')
    _post(client, f'/journal/entry/{entry.id}/edit')  # no file chosen
    assert _names() == ['first.pdf', 'second.pdf']


@pytest.mark.parametrize('page', ['new', 'edit'])
def test_a_file_type_that_is_not_allowed_is_named(client, user, upload_folder, page):
    _submit(client, user, page, 'report.pdf', 'run.exe', 'noextension', content='Saved anyway')

    assert _names() == ['report.pdf']
    assert len(_files(upload_folder)) == 1
    assert JournalEntry.query.one().content == 'Saved anyway'
    flashes = _flashes(client)
    assert 'success' in flashes
    assert 'run.exe, noextension' in flashes['warning'] and 'docx' in flashes['warning']


def test_unusual_and_repeated_names(client, user, upload_folder):
    long_name = 'x' * 300 + '.pdf'
    _post(client, NEW, '日本.pdf', 'same.pdf', 'same.pdf', '../../evil.pdf', long_name)

    assert _names() == sorted(['日本.pdf', 'same.pdf', 'same.pdf', 'evil.pdf', 'x' * 251 + '.pdf'])
    assert len(_files(upload_folder / 'journal' / str(user.id))) == 5
    assert len({a.file_path for a in JournalAttachment.query.all()}) == 5


@pytest.mark.parametrize('page', ['new', 'edit'])
def test_a_failed_check_saves_no_files(client, user, upload_folder, page):
    # A must-exit rule needs a company
    response = _submit(client, user, page, 'report.pdf', entry_type='must_exit')

    assert 'choose them again' in response.get_data(as_text=True)
    assert _names() == [] and _files(upload_folder) == []


@pytest.mark.parametrize('page', ['new', 'edit'])
def test_a_failed_save_removes_the_files(client, user, upload_folder, monkeypatch, page):
    url = NEW if page == 'new' else f'/journal/entry/{_entry(user).id}/edit'

    def fail():
        assert len(_files(upload_folder)) == 1  # written before the commit
        raise RuntimeError('database gone')
    monkeypatch.setattr(db.session, 'commit', fail)
    response = _post(client, url, 'report.pdf', content='Typed text')
    monkeypatch.undo()
    db.session.rollback()

    assert 'choose them again' in response.get_data(as_text=True)
    assert _files(upload_folder) == [] and _names() == []
    if page == 'new':
        assert 'Typed text' in response.get_data(as_text=True)


def test_only_the_owner_can_open_a_file(_app, client, user):
    _post(client, NEW, '日本.pdf')
    attachment = JournalAttachment.query.one()
    url = f'/journal/attachment/{attachment.id}'

    assert client.get(url).data == '0 日本.pdf'.encode()
    assert client.get(f'{url}/download').headers['Content-Disposition'].startswith('attachment')
    assert _client_for(_app, _make_user('other@example.com')).get(url).status_code == 403
    _switch_user()
    assert _app.test_client().get(url).status_code in (302, 401)
    assert _app.test_client().get(f'/static/{attachment.file_path}').status_code == 404


def test_older_files_open_before_and_after_they_are_moved(client, user, upload_folder, tmp_path, monkeypatch):
    monkeypatch.setattr(current_app._get_current_object(), 'static_folder', str(tmp_path / 'static'))
    name = f'{datetime(2026, 1, 1):%Y%m%d_%H%M%S}_old.pdf'
    relative = f'uploads/journal/{user.id}/{name}'
    old = tmp_path / 'static' / relative
    old.parent.mkdir(parents=True)
    old.write_bytes(b'old')
    attachment = JournalAttachment(entry=_entry(user), filename=name, file_path=relative, file_size=3)
    db.session.add(attachment)
    db.session.commit()
    url = f'/journal/attachment/{attachment.id}'
    assert client.get(url).data == b'old'

    moved = upload_folder / 'journal' / str(user.id) / name
    moved.parent.mkdir(parents=True)
    os.rename(old, moved)
    assert client.get(url).data == b'old'

    moved.unlink()
    assert attachment_path(attachment) is None
    assert client.get(url).status_code == 404


def _delete_note(client, entry):
    return client.post(f'/journal/entry/{entry.id}/delete')


def _delete_company(client, entry):
    return client.post(f'/companies/{entry.company_id}/delete')


def _delete_idea(client, entry):
    return client.post(f'/ideas/{entry.idea_id}/delete')


def _delete_finding(client, entry):
    entry.entry_type = 'red_flag'
    db.session.commit()
    return client.delete(f'/companies/api/{entry.company_id}/findings/{entry.id}')


@pytest.mark.parametrize('delete', [_delete_note, _delete_company, _delete_idea, _delete_finding])
def test_deleting_removes_the_files_too(client, user, upload_folder, delete):
    company = _make_company(user.id)
    idea = IdeaPipeline(user_id=user.id, name='Idea')
    db.session.add(idea)
    db.session.commit()
    _post(client, NEW, 'kept.pdf')
    _post(client, NEW, 'gone.pdf', company_id=str(company.id))
    entry = JournalEntry.query.filter_by(company_id=company.id).one()
    entry.idea_id = idea.id
    db.session.commit()
    company_id, idea_id, entry_id = company.id, idea.id, entry.id

    assert delete(client, entry).status_code in (200, 302)

    db.session.expire_all()
    assert db.session.get(JournalEntry, entry_id) is None
    assert (db.session.get(Company, company_id) is None) == (delete is _delete_company)
    assert (db.session.get(IdeaPipeline, idea_id) is None) == (delete is _delete_idea)
    assert _names() == ['kept.pdf'] and len(_files(upload_folder)) == 1


def test_deleting_the_account_removes_the_users_files(_app, client, user, upload_folder):
    _post(client, NEW, 'mine.pdf')
    _post(_client_for(_app, _make_user('other@example.com')), NEW, 'theirs.pdf')
    user_id = user.id

    _switch_user()
    client.post('/auth/account/delete', data={'confirm_delete': 'DELETE'})

    db.session.expire_all()
    assert db.session.get(User, user_id) is None
    assert _names() == ['theirs.pdf'] and len(_files(upload_folder)) == 1
