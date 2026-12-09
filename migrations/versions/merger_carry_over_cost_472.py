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

"""corporate_action.carry_over_cost: merger shares keep the old shares' cost

Revision ID: merger_carry_over_cost_472
Revises: research_effectiveness_440
Create Date: 2026-12-09

Existing mergers were booked at market value, so they keep False.
"""
from alembic import op
import sqlalchemy as sa


revision = 'merger_carry_over_cost_472'
down_revision = 'research_effectiveness_440'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('corporate_action', sa.Column('carry_over_cost', sa.Boolean(), nullable=False,
                                                server_default=sa.false()))


def downgrade():
    op.drop_column('corporate_action', 'carry_over_cost')
