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

"""Buy-zone episodes: the close and time a purchase elsewhere was confirmed as the answer

Revision ID: buy_zone_answered_482
Revises: buy_intents_482
Create Date: 2026-12-19

A purchase for a plan that lands in another tranche no longer answers a buy-zone
alert by itself: the alert asks, and a yes is kept here so the zone is asked about
again 5% lower and only purchases after the yes are asked about.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'buy_zone_answered_482'
down_revision = 'buy_intents_482'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('buy_zone_episode', sa.Column('answered_value', sa.Numeric(24, 4), nullable=True))
    op.add_column('buy_zone_episode', sa.Column('answered_at', sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column('buy_zone_episode', 'answered_at')
    op.drop_column('buy_zone_episode', 'answered_value')
