
"""add amount paid to installments

Revision ID: d8061d46d664
Revises:
Create Date: 2026-11-30
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d8061d46d664"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add the column with a temporary default for existing records
    op.add_column(
        "installments",
        sa.Column(
            "amount_paid",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    # Remove the database default after existing rows are populated
    op.alter_column(
        "installments",
        "amount_paid",
        server_default=None,
    )


def downgrade() -> None:
    op.drop_column("installments", "amount_paid")
