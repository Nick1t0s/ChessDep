"""cases sold within stock limit

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    bad_rows = conn.execute(
        sa.text(
            "SELECT id, sold_count, stock_limit FROM cases "
            "WHERE stock_limit IS NOT NULL AND sold_count > stock_limit "
            "ORDER BY id"
        )
    ).all()
    if bad_rows:
        details = ", ".join(
            f"id={row.id} (sold_count={row.sold_count}, stock_limit={row.stock_limit})"
            for row in bad_rows
        )
        raise RuntimeError(
            "Миграция 0015 остановлена: найдены кейсы с продажами больше тиража: "
            f"{details}. Требуется ручное согласование данных перед повторным запуском."
        )
    op.create_check_constraint(
        op.f("ck_cases_sold_within_stock"),
        "cases",
        "stock_limit IS NULL OR sold_count <= stock_limit",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_cases_sold_within_stock"), "cases", type_="check")
