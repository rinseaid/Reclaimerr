"""Add the Leaving Soon season collection title."""

import sqlalchemy as sa
from alembic import op

revision = "b8d6f2c4e913"
down_revision = "b864cf247a13"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "general_settings",
        sa.Column(
            "leaving_soon_seasons_collection_title",
            sa.String(255),
            nullable=False,
            server_default="Leaving Soon [Seasons]",
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("general_settings") as batch_op:
        batch_op.drop_column("leaving_soon_seasons_collection_title")
