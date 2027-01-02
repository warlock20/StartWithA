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

"""Files attached to journal entries: saving, finding and deleting them.

Files live in UPLOAD_FOLDER/journal/<user id>/ under a random name, so they are on
the persistent volume and are only served by the routes that check the owner.
JournalAttachment.filename is the name the user gave the file.
"""

import logging
import os
import uuid

from flask import current_app

from app import db
from app.models import JournalAttachment

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = ('png', 'jpg', 'jpeg', 'gif', 'pdf', 'xlsx', 'xls', 'doc', 'docx')
_MAX_NAME_LENGTH = 255  # JournalAttachment.filename

# file_path of files saved before they moved to UPLOAD_FOLDER, relative to app/static
_OLD_PREFIX = 'uploads/'


def _extension(name):
    return os.path.splitext(name)[1].lstrip('.').lower()


def _display_name(filename):
    """The uploaded file's own name, without any folders the browser sent."""
    name = filename.replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(c for c in name if c.isprintable()).strip()
    stem, ext = os.path.splitext(name)
    return stem[:_MAX_NAME_LENGTH - len(ext)] + ext


def add_attachments(entry, files):
    """Save the files of an upload field and attach them to the entry.

    Returns (paths, rejected): the files written, to pass to delete_files() if the
    commit fails, and the names of the files whose type isn't allowed.
    """
    paths, rejected = [], []
    try:
        for file in files:
            if not file or not file.filename:
                continue  # an empty file input still posts one nameless file
            name = _display_name(file.filename)
            extension = _extension(name)
            if extension not in ALLOWED_EXTENSIONS:
                rejected.append(name or file.filename)
                continue
            relative = f'journal/{entry.author.id}/{uuid.uuid4().hex}.{extension}'
            path = os.path.join(current_app.config['UPLOAD_FOLDER'], relative)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            paths.append(path)
            file.save(path)
            db.session.add(JournalAttachment(
                entry=entry, filename=name, file_type=extension,
                file_path=relative, file_size=os.path.getsize(path)))
    except Exception:
        delete_files(paths)
        raise
    return paths, rejected


def rejected_message(rejected):
    return f"Not attached: {', '.join(rejected)}. Allowed types: {', '.join(ALLOWED_EXTENSIONS)}."


def attachment_path(attachment):
    """Where the attachment's file is on disk, or None if it is gone.

    Older files are looked up in UPLOAD_FOLDER first, so they can be moved there
    from app/static/uploads without touching the database.
    """
    stored = attachment.file_path or f'{_OLD_PREFIX}journal/{attachment.entry.user_id}/{attachment.filename}'
    candidates = [os.path.join(current_app.config['UPLOAD_FOLDER'], stored.removeprefix(_OLD_PREFIX))]
    if stored.startswith(_OLD_PREFIX):
        candidates.append(os.path.join(current_app.static_folder, stored))
    return next((os.path.abspath(path) for path in candidates if os.path.isfile(path)), None)


def remove_attachments(*entry_criteria):
    """Delete the attachment rows of the journal entries that match.

    Returns the paths of their files. Pass those to delete_files() after the commit,
    so that a rollback doesn't leave attachments without a file.
    """
    attachments = JournalAttachment.query.join(JournalAttachment.entry).filter(*entry_criteria).all()
    paths = [path for path in map(attachment_path, attachments) if path]
    for attachment in attachments:
        db.session.delete(attachment)
    db.session.flush()
    return paths


def delete_files(paths):
    """Delete files from disk. One that can't be deleted is logged, not raised."""
    for path in paths:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception('Could not delete attachment file %s', path)
