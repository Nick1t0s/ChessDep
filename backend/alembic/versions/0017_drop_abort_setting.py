"""drop obsolete abort_first_move_s setting

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-19
"""
from alembic import op

# revision identifiers, used by Alembic.
revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM settings WHERE key = 'abort_first_move_s'")


def downgrade() -> None:
    op.execute(
        "INSERT INTO settings (key, value) VALUES ('abort_first_move_s', '30'::jsonb) "
        "ON CONFLICT (key) DO NOTHING"
    )
