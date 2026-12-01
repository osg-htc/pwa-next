"""Meshes: an optional dashboard name, published as reference.display-task-group."""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("meshes", sa.Column("dashboard", sa.String(255)))


def downgrade():
    op.drop_column("meshes", "dashboard")
