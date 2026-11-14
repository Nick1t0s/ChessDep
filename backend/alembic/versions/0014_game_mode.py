"""game mode

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-14
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "games",
        sa.Column("mode", sa.Text(), server_default="dep", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_games_mode_whitelist"),
        "games",
        "mode IN ('dep', 'classic')",
    )
    op.add_column(
        "invites",
        sa.Column("mode", sa.Text(), server_default="dep", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_invites_mode_whitelist"),
        "invites",
        "mode IN ('dep', 'classic')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_invites_mode_whitelist"), "invites", type_="check")
    op.drop_column("invites", "mode")
    op.drop_constraint(op.f("ck_games_mode_whitelist"), "games", type_="check")
    op.drop_column("games", "mode")
