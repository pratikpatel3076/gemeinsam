"""Widen payroll_components.component_type to hold "Employer Contribution"

Revision ID: 20261226_035
Revises: 20260513_034
Create Date: 2026-12-26
"""

from alembic import op
import sqlalchemy as sa


revision = "20261226_035"
down_revision = "20260513_034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("payroll_components") as batch_op:
        batch_op.alter_column(
            "component_type",
            existing_type=sa.String(length=20),
            type_=sa.String(length=50),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("payroll_components") as batch_op:
        batch_op.alter_column(
            "component_type",
            existing_type=sa.String(length=50),
            type_=sa.String(length=20),
            existing_nullable=True,
        )
