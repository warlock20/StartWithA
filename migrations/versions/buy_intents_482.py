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

"""Buy intents: plans to build a position in tranches

Revision ID: buy_intents_482
Revises: intent_blocker_optional_481
Create Date: 2026-12-18

Adds the buy side of trade_intent (target amount, its currency, the limit
metric and the research project behind it), the tranches of a plan, the
history of tranche edits, and buy-zone episodes from the nightly price check.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'buy_intents_482'
down_revision = 'intent_blocker_optional_481'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('trade_intent', sa.Column('target_amount_base', sa.Numeric(14, 2), nullable=True))
    op.add_column('trade_intent', sa.Column('amount_currency', sa.String(length=3), nullable=True))
    op.add_column('trade_intent', sa.Column('limit_metric', sa.String(length=20), nullable=True))
    op.add_column('trade_intent', sa.Column('research_project_id', sa.Integer(), nullable=True))
    op.add_column('trade_intent', sa.Column('last_value', sa.Numeric(24, 4), nullable=True))
    op.add_column('trade_intent', sa.Column('last_checked_at', sa.DateTime(), nullable=True))
    op.create_foreign_key('fk_trade_intent_research_project', 'trade_intent', 'research_project',
                          ['research_project_id'], ['id'], ondelete='SET NULL')
    op.create_check_constraint(
        'ck_trade_intent_buy_target', 'trade_intent',
        "side <> 'buy' OR (target_amount_base > 0 AND amount_currency IS NOT NULL AND limit_metric IS NOT NULL)")
    op.create_check_constraint('ck_trade_intent_buy_no_exit', 'trade_intent', "side <> 'buy' OR full_exit IS NULL")

    op.create_table(
        'intent_tranche',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('intent_id', sa.Integer(), sa.ForeignKey('trade_intent.id', ondelete='CASCADE'), nullable=False),
        sa.Column('seq', sa.SmallInteger(), nullable=False),
        sa.Column('amount_base', sa.Numeric(14, 2), nullable=False),
        sa.Column('limit_value', sa.Numeric(24, 4), nullable=True),
        sa.Column('filled_base', sa.Numeric(14, 2), nullable=False, server_default='0'),
        sa.Column('within_plan_base', sa.Numeric(14, 2), nullable=False, server_default='0'),
        sa.Column('status', sa.String(length=12), nullable=False, server_default='waiting'),
        sa.Column('filled_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('intent_id', 'seq', name='uq_intent_tranche_seq'),
        sa.CheckConstraint('amount_base > 0', name='ck_intent_tranche_amount'),
    )

    op.create_table(
        'intent_tranche_change',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('intent_id', sa.Integer(), sa.ForeignKey('trade_intent.id', ondelete='CASCADE'), nullable=False),
        sa.Column('tranche_id', sa.Integer(), sa.ForeignKey('intent_tranche.id', ondelete='CASCADE'),
                  nullable=False),
        sa.Column('changed_at', sa.DateTime(), nullable=False),
        sa.Column('field', sa.String(length=10), nullable=False),
        sa.Column('old_value', sa.Numeric(24, 4), nullable=True),
        sa.Column('new_value', sa.Numeric(24, 4), nullable=True),
        sa.Column('note', sa.Text(), nullable=True),
    )
    op.create_index('ix_intent_tranche_change_intent', 'intent_tranche_change', ['intent_id', 'changed_at'])

    op.create_table(
        'buy_zone_episode',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('user.id', ondelete='CASCADE'), nullable=False),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('company.id', ondelete='CASCADE'), nullable=False),
        sa.Column('intent_id', sa.Integer(), sa.ForeignKey('trade_intent.id', ondelete='CASCADE'), nullable=False),
        sa.Column('tranche_id', sa.Integer(), sa.ForeignKey('intent_tranche.id', ondelete='CASCADE'),
                  nullable=False),
        sa.Column('opened_at', sa.DateTime(), nullable=False),
        sa.Column('limit_value', sa.Numeric(24, 4), nullable=False),
        sa.Column('value_at_open', sa.Numeric(24, 4), nullable=False),
        sa.Column('best_value', sa.Numeric(24, 4), nullable=False),
        sa.Column('last_value', sa.Numeric(24, 4), nullable=True),
        sa.Column('response', sa.String(length=10), nullable=False, server_default='pending'),
        sa.Column('responded_at', sa.DateTime(), nullable=True),
        sa.Column('not_now_value', sa.Numeric(24, 4), nullable=True),
        sa.Column('not_now_entry_id', sa.Integer(), sa.ForeignKey('journal_entry.id', ondelete='SET NULL'),
                  nullable=True),
        sa.Column('closed_at', sa.DateTime(), nullable=True),
        sa.Column('close_reason', sa.String(length=20), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
    )
    op.create_index('uq_buy_zone_episode_open_tranche', 'buy_zone_episode', ['tranche_id'], unique=True,
                    postgresql_where=sa.text('closed_at IS NULL'))
    op.create_index('ix_buy_zone_episode_user_closed', 'buy_zone_episode', ['user_id', 'closed_at'])


def downgrade():
    op.drop_index('ix_buy_zone_episode_user_closed', table_name='buy_zone_episode')
    op.drop_index('uq_buy_zone_episode_open_tranche', table_name='buy_zone_episode')
    op.drop_table('buy_zone_episode')
    op.drop_index('ix_intent_tranche_change_intent', table_name='intent_tranche_change')
    op.drop_table('intent_tranche_change')
    op.drop_table('intent_tranche')
    op.execute("DELETE FROM trade_intent WHERE side = 'buy'")
    op.drop_constraint('ck_trade_intent_buy_no_exit', 'trade_intent', type_='check')
    op.drop_constraint('ck_trade_intent_buy_target', 'trade_intent', type_='check')
    op.drop_constraint('fk_trade_intent_research_project', 'trade_intent', type_='foreignkey')
    op.drop_column('trade_intent', 'last_checked_at')
    op.drop_column('trade_intent', 'last_value')
    op.drop_column('trade_intent', 'research_project_id')
    op.drop_column('trade_intent', 'limit_metric')
    op.drop_column('trade_intent', 'amount_currency')
    op.drop_column('trade_intent', 'target_amount_base')
