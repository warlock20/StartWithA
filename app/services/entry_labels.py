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

"""User-defined labels for journal entries: entry types, wisdom categories and
mistake types. One service behind the reusable label picker."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app import db
from app.models import EntryLabel, JournalEntry, LearningNote, MistakeLog
from app.models.journal import LOG_ENTRY_TYPES

# JournalEntry.entry_type is the shortest column a label is stored in.
MAX_LABEL_LENGTH = 50


@dataclass(frozen=True)
class LabelKind:
    model: Any
    column: Any
    starters: tuple  # (value, label) pairs a user begins with
    reserved: tuple = ()  # values with a meaning of their own; never offered


KINDS = {
    'entry_type': LabelKind(
        JournalEntry, JournalEntry.entry_type,
        (('observation', 'Observation'), ('question', 'Question'),
         ('earnings_reaction', 'Earnings Reaction'), ('meeting_notes', 'Meeting Notes'),
         ('news_analysis', 'News Analysis'), ('industry_analysis', 'Industry Analysis')),
        # Findings and thesis updates are written by their own flows
        LOG_ENTRY_TYPES + ('thesis_update',)),
    'wisdom_category': LabelKind(
        LearningNote, LearningNote.category,
        (('valuation', 'Valuation'), ('business_quality', 'Business Quality'),
         ('management', 'Management'), ('psychology', 'Psychology'), ('macro', 'Macro'),
         ('accounting', 'Accounting'), ('portfolio', 'Portfolio Management')),
        # A mistake is an entry of its own, not a kind of wisdom
        ('mistake',)),
    'mistake_type': LabelKind(
        MistakeLog, MistakeLog.mistake_type,
        (('analysis_error', 'Analysis Error'), ('emotional_decision', 'Emotional Decision'),
         ('process_failure', 'Process Failure'), ('information_gap', 'Information Gap'),
         ('timing', 'Timing'), ('position_sizing', 'Position Sizing'),
         ('thesis_drift', 'Thesis Drift'))),
}


class LabelError(ValueError):
    """The label can't be added or removed. The message may be shown to the user."""


# One-word keys from earlier forms that are no longer starters
_OLD_KEYS = ('insight', 'mistake', 'success', 'process', 'custom')


def label_text(value, kind):
    """A stored value as text. The app's own keys are written out ('thesis_drift'
    -> 'Thesis Drift'); a name the user typed is returned as it is."""
    text = str(value or '')
    starter = dict(KINDS[kind].starters).get(text)
    if starter:
        return starter
    if text in _OLD_KEYS or re.fullmatch(r'[a-z]+(_[a-z]+)+', text):
        return text.replace('_', ' ').title()
    return text


def _key(text):
    """Comparison key, so 'Red Flag', 'red flag' and 'red_flag' are the same."""
    return re.sub(r'[\s_]+', ' ', unicodedata.normalize('NFKC', text)).strip().casefold()


def _clean(name):
    """A typed name with single spaces and without invisible characters, which
    would make two names look the same. Joiners stay: emoji and some scripts
    need them."""
    if not isinstance(name, str):
        return ''
    text = ' '.join(name.split())
    return ''.join(c for c in text
                   if c in '\u200c\u200d' or unicodedata.category(c) not in ('Cc', 'Cf')).strip()


def _usage(user_id, kind):
    """{value: number of the user's entries that use it}"""
    spec = KINDS[kind]
    return dict(db.session.query(spec.column, func.count()).filter(
        spec.model.user_id == user_id, spec.column.isnot(None), spec.column != '',
    ).group_by(spec.column).all())


def _insert(user_id, kind, pairs):
    """Insert labels; one that a parallel request just added is left alone."""
    if pairs:
        db.session.execute(insert(EntryLabel).values([
            {'user_id': user_id, 'kind': kind, 'value': value, 'label': label}
            for value, label in pairs
        ]).on_conflict_do_nothing(constraint='uq_entry_label_user_kind_value'))


def _rows(user_id, kind):
    return EntryLabel.query.filter_by(user_id=user_id, kind=kind).all()


def list_labels(user_id, kind):
    """The user's labels of one kind, sorted by name, with how often each is used.

    A user without any rows, removed ones included, gets the kind's starters. A
    value already on an entry is always included, so older entries keep their label.
    """
    usage = _usage(user_id, kind)
    rows = _rows(user_id, kind)
    pairs = list(KINDS[kind].starters) if not rows else []
    known = {row.value for row in rows} | {value for value, _ in pairs}
    reserved = {_key(value) for value in KINDS[kind].reserved}
    pairs += [(value, label_text(value, kind)) for value in usage
              if value not in known and _key(value) not in reserved]
    used_again = [row for row in rows if row.hidden and row.value in usage]
    for row in used_again:
        row.hidden = False
    if pairs or used_again:
        _insert(user_id, kind, pairs)
        db.session.commit()
        rows = _rows(user_id, kind)
    return [{'id': row.id, 'value': row.value, 'label': row.label, 'count': usage.get(row.value, 0)}
            for row in sorted(rows, key=lambda row: row.label.casefold()) if not row.hidden]


def add_label(user_id, kind, name):
    """Add a label, or return the existing one with the same name."""
    name = _clean(name)
    if not any(c.isalnum() for c in name):
        raise LabelError('Enter a name with at least one letter or number.')
    if len(name) > MAX_LABEL_LENGTH:
        raise LabelError(f'Use {MAX_LABEL_LENGTH} characters or fewer.')
    key = _key(name)
    if key in {_key(value) for value in KINDS[kind].reserved}:
        raise LabelError(f'"{name}" is used by the app. Choose another name.')

    list_labels(user_id, kind)  # the starters count as existing names
    # One add at a time per user: the unique constraint compares exact values, so
    # it can't stop 'Banks' and 'banks' sent together. Released by the commit.
    db.session.execute(select(func.pg_advisory_xact_lock(func.hashtext('entry_label'), user_id)))
    same = [row for row in _rows(user_id, kind) if key in (_key(row.label), _key(row.value))]
    # Older entries can have left both 'Banks' and 'banks': take one still on the
    # list, else the one spelled as typed
    row = min(same, key=lambda row: (row.hidden, row.value != name), default=None)
    if row is None:
        row = EntryLabel(user_id=user_id, kind=kind, value=name, label=name)
        db.session.add(row)
    elif row.hidden:
        row.hidden = False
        if row.value not in dict(KINDS[kind].starters):
            # Nothing uses it, so take the new spelling. No other row has it: that
            # one would have been picked above.
            row.value = row.label = name
    db.session.commit()
    return {'id': row.id, 'value': row.value, 'label': row.label,
            'count': _usage(user_id, kind).get(row.value, 0)}


def delete_label(label):
    """Take a label that no entry uses off the user's list."""
    count = _usage(label.user_id, label.kind).get(label.value, 0)
    if count:
        raise LabelError(f'"{label.label}" is used by {count} {"entry" if count == 1 else "entries"}.')
    label.hidden = True
    db.session.commit()
