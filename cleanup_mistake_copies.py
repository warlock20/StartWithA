#!/usr/bin/env python3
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
Clean up the copies of mistakes in Wisdom.

Logging a mistake used to also save a LearningNote titled "Mistake: <title>". Those
copies still show in Wisdom, so each mistake counts twice. Separately, an old edit
form changed the category of other notes to 'mistake'.

Without --apply this only lists the notes, in these groups:

    exact      a copy nobody changed, not starred           -> may be deleted
    starred    a copy nobody changed, but starred           -> kept
    edited     a copy that was changed since                -> kept
    unmatched  titled like a copy, but no such mistake      -> kept
    filed      filed under Mistake when it was created      -> kept
    changed    probably changed to 'mistake' by the old form -> category may be cleared

Usage:
    python cleanup_mistake_copies.py
    python cleanup_mistake_copies.py --apply --delete 12,15 --clear-category 20 --backup FILE

--apply changes only the note ids given, and refuses to change anything if one of them
is not (or no longer) in the 'exact' or 'changed' group. The notes are first written to
the backup file in full. On Railway, put that file on the volume or it is lost.
"""

import argparse
import json
import sys
from collections import defaultdict

from app import create_app, db
from app.models import LearningNote, MistakeLog
from app.utils.response_utils import serialize_model_to_dict

PREFIX = 'Mistake: '
EXACT, STARRED, EDITED = 'exact', 'starred', 'edited'
UNMATCHED, FILED, CHANGED = 'unmatched', 'filed', 'changed'
GROUPS = (EXACT, STARRED, EDITED, UNMATCHED, FILED, CHANGED)

# Knowledge types that only the old create form offered. The old edit form had no such
# options and blanked them, so a note that still has one never went through it.
_CREATE_ONLY_TYPES = ('principle', 'heuristic', 'fact', 'technique')


class CleanupError(ValueError):
    """The requested change is not safe to make."""


def _is_unchanged(note, mistake):
    """Does the copy still hold only what was copied from the mistake?

    Not judged by updated_at: opening a note changes it.
    """
    return (
        note.category == 'mistake'
        and note.source_type == 'experience'
        and note.context == mistake.description
        and (note.how_to_apply or '') == '; '.join(mistake.prevention_steps or [])
        and note.importance == mistake.severity
        and note.company_id == mistake.company_id
        and not any((note.knowledge_type, note.source_detail, note.source_url, note.source_author,
                     note.source_date, note.topic_tags, note.investor_tags, note.tags, note.examples,
                     note.decision_id))
    )


def classify():
    """[(group, note, matching mistake or None)] for every note this is about."""
    mistakes = defaultdict(list)
    for mistake in MistakeLog.query.all():
        mistakes[mistake.user_id, PREFIX + mistake.title, mistake.lesson_learned].append(mistake)

    notes = LearningNote.query.filter(db.or_(
        LearningNote.category == 'mistake', LearningNote.title.startswith(PREFIX, autoescape=True),
    )).order_by(LearningNote.user_id, LearningNote.id).all()

    result = []
    for note in notes:
        matches = mistakes[note.user_id, note.title, note.lesson]
        unchanged = next((m for m in matches if _is_unchanged(note, m)), None)
        if unchanged:
            result.append((STARRED if note.is_favorite else EXACT, note, unchanged))
        elif matches:
            result.append((EDITED, note, matches[0]))
        elif note.title.startswith(PREFIX):
            result.append((UNMATCHED, note, None))
        elif note.knowledge_type in _CREATE_ONLY_TYPES:
            result.append((FILED, note, None))
        else:
            result.append((CHANGED, note, None))
    return result


def report(rows):
    for group in GROUPS:
        members = [(note, mistake) for g, note, mistake in rows if g == group]
        print(f'\n{group}: {len(members)}')
        for note, mistake in members:
            matched = f' = mistake {mistake.id}' if mistake else ''
            print(f'  note {note.id} (user {note.user_id}, {note.created_at:%Y-%m-%d}){matched}: {note.title}')
        if members and group in (EXACT, CHANGED):
            option = '--delete' if group == EXACT else '--clear-category'
            print(f"  {option} {','.join(str(note.id) for note, _ in members)}")


def apply(delete_ids, clear_ids, backup_path):
    """Delete copies and clear categories, after writing the notes to backup_path."""
    found = {note.id: (group, note) for group, note, _ in classify()}
    for ids, group in ((delete_ids, EXACT), (clear_ids, CHANGED)):
        wrong = [i for i in ids if i not in found or found[i][0] != group]
        if wrong:
            raise CleanupError(f"Not in the '{group}' group: {', '.join(map(str, wrong))}. Nothing was changed.")

    notes = [found[i][1] for i in (*delete_ids, *clear_ids)]
    with open(backup_path, 'x', encoding='utf-8') as file:  # never overwrites an earlier backup
        json.dump([serialize_model_to_dict(note) for note in notes], file, indent=2, default=str, ensure_ascii=False)

    for note_id in delete_ids:
        db.session.delete(found[note_id][1])
    for note_id in clear_ids:
        found[note_id][1].category = None
    db.session.commit()


def _ids(text):
    return list(dict.fromkeys(int(part) for part in text.split(',') if part.strip()))


def main():
    parser = argparse.ArgumentParser(description='Clean up the copies of mistakes in Wisdom.')
    parser.add_argument('--apply', action='store_true', help='make the changes; without it, only list')
    parser.add_argument('--delete', type=_ids, default=[], metavar='IDS', help="notes of the 'exact' group")
    parser.add_argument('--clear-category', type=_ids, default=[], metavar='IDS', help="notes of the 'changed' group")
    parser.add_argument('--backup', metavar='FILE', help='new file for the backup; required with --apply')
    args = parser.parse_args()
    if args.apply and not (args.backup and (args.delete or args.clear_category)):
        parser.error('--apply needs --backup and at least one of --delete and --clear-category')

    with create_app().app_context():
        if not args.apply:
            report(classify())
            print('\nNothing was changed.')
            return
        try:
            apply(args.delete, args.clear_category, args.backup)
        except (CleanupError, OSError) as e:
            sys.exit(str(e))
        print(f'Deleted {len(args.delete)}, cleared the category of {len(args.clear_category)}. Backup: {args.backup}')


if __name__ == '__main__':
    main()
