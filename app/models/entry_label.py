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

"""The user's own lists of entry types and categories for journal entries."""

from app import db
from app.utils.time_utils import now_utc


class EntryLabel(db.Model):
    """One option in a label picker, e.g. the wisdom category 'Banking'.

    Entries store the value itself, not a foreign key, so a label can only be
    removed while nothing uses it (see app.services.entry_labels).
    """
    __tablename__ = 'entry_label'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    kind = db.Column(db.String(30), nullable=False)  # a key of entry_labels.KINDS
    value = db.Column(db.String(100), nullable=False)  # what the entry stores
    label = db.Column(db.String(100), nullable=False)  # what the user sees
    # Removed from the list. The row stays, so the starters are added only once.
    hidden = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=now_utc)

    __table_args__ = (
        db.UniqueConstraint('user_id', 'kind', 'value', name='uq_entry_label_user_kind_value'),
    )

    def __repr__(self):
        return f'<EntryLabel {self.kind}:{self.value}>'
