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

"""Trade intents: decided to trade, not traded yet (sell side first)

Revision ID: trade_intent_480
Revises: merger_carry_over_cost_472
Create Date: 2026-12-17

One row per decision to trade a position that could not be carried out straight
away. One table for both sides, told apart by `side`: 'sell' (decided to sell
but cannot yet: illiquid, halted, delisted, lock-up, tax) is used now; 'buy'
(building a position in tranches) comes later. At most one live intent per
company, whatever the side.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'trade_intent_480'
down_revision = 'merger_carry_over_cost_472'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'trade_intent',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('side', sa.String(length=4), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('decided_on', sa.Date(), nullable=False),
        sa.Column('shares_at_decision', sa.Integer(), nullable=False),
        sa.Column('reason_kind', sa.String(length=20), nullable=False),
        sa.Column('reason_note', sa.Text(), nullable=True),
        sa.Column('blocker', sa.String(length=20), nullable=False),
        sa.Column('blocker_note', sa.Text(), nullable=True),
        sa.Column('decided_price', sa.Numeric(precision=14, scale=4), nullable=True),
        sa.Column('price_currency', sa.String(length=3), nullable=True),
        sa.Column('limit_price', sa.Numeric(precision=14, scale=4), nullable=True),
        sa.Column('review_on', sa.Date(), nullable=False),
        sa.Column('last_reviewed_at', sa.DateTime(), nullable=True),
        sa.Column('status', sa.String(length=12), nullable=False, server_default='open'),
        sa.Column('filled_pct', sa.Float(), nullable=False, server_default='0'),
        sa.Column('supersedes_id', sa.Integer(), nullable=True),
        sa.Column('closed_at', sa.DateTime(), nullable=True),
        sa.Column('close_note', sa.Text(), nullable=True),
        sa.Column('close_entry_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.Column('full_exit', sa.Boolean(), nullable=True),
        sa.Column('target_pct', sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column('exit_rule_trigger_id', sa.Integer(), nullable=True),
        sa.Column('checkpoint_id', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['company_id'], ['company.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['supersedes_id'], ['trade_intent.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['close_entry_id'], ['journal_entry.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['exit_rule_trigger_id'], ['exit_rule_trigger.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['checkpoint_id'], ['destination_checkpoint.id'], ondelete='SET NULL'),
        sa.CheckConstraint("side IN ('buy', 'sell')", name='ck_trade_intent_side'),
        sa.CheckConstraint("side <> 'sell' OR full_exit IS NOT NULL", name='ck_trade_intent_sell_full_exit'),
        sa.CheckConstraint("side <> 'sell' OR full_exit OR (target_pct > 0 AND target_pct < 100)",
                           name='ck_trade_intent_sell_target'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_trade_intent_user_side_status', 'trade_intent', ['user_id', 'side', 'status'])
    op.create_index('uq_trade_intent_live_company', 'trade_intent', ['user_id', 'company_id'], unique=True,
                    postgresql_where=sa.text("status IN ('open', 'partial')"))


def downgrade():
    op.drop_index('uq_trade_intent_live_company', table_name='trade_intent')
    op.drop_index('ix_trade_intent_user_side_status', table_name='trade_intent')
    op.drop_table('trade_intent')
