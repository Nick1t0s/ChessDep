"""cases sold within stock limit

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-19
"""
from alembic import op

# revision identifiers, used by Alembic.
revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        op.f("ck_cases_sold_within_stock"),
        "cases",
        "stock_limit IS NULL OR sold_count <= stock_limit",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_cases_sold_within_stock"), "cases", type_="check")
