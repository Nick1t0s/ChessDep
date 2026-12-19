"""active games clock running

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE games SET clock_running = TRUE WHERE status = 'active' AND clock_running = FALSE"
    )
    op.alter_column("games", "clock_running", server_default=sa.text("true"))


def downgrade() -> None:
    op.alter_column("games", "clock_running", server_default=sa.text("false"))
