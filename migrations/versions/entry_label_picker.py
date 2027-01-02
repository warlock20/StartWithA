"""add entry_label: user-defined entry types and categories

Revision ID: entry_label_picker
Revises: buy_zone_answered_482
Create Date: 2027-01-01

"""
from alembic import op
import sqlalchemy as sa

revision = 'entry_label_picker'
down_revision = 'buy_zone_answered_482'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'entry_label',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(),
                  sa.ForeignKey('user.id', ondelete='CASCADE'), nullable=False),
        sa.Column('kind', sa.String(length=30), nullable=False),
        sa.Column('value', sa.String(length=100), nullable=False),
        sa.Column('label', sa.String(length=100), nullable=False),
        sa.Column('hidden', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('user_id', 'kind', 'value', name='uq_entry_label_user_kind_value'),
    )


def downgrade():
    op.drop_table('entry_label')
