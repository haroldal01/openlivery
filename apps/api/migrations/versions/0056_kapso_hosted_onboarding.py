"""Track hosted Kapso setup and delivery without touching existing lines."""
from alembic import op
import sqlalchemy as sa

revision = "0056_kapso_hosted_onboarding"
down_revision = "0055_revoked_sessions"
branch_labels = None
depends_on = None


def upgrade():
    for name, type_ in (
        ("kapso_project_id", sa.String(80)),
        ("kapso_customer_id", sa.String(80)),
        ("kapso_setup_expires_at", sa.DateTime(timezone=True)),
        ("kapso_setup_url_encrypted", sa.Text()),
        ("kapso_connection_type", sa.String(20)),
        ("kapso_setup_known_numbers", sa.JSON()),
        ("kapso_issue", sa.String(30)),
        ("kapso_delivery_at", sa.DateTime(timezone=True)),
    ):
        op.add_column("whatsapp_cloud_channels", sa.Column(name, type_, nullable=True))


def downgrade():
    for name in (
        "kapso_project_id", "kapso_customer_id", "kapso_setup_expires_at", "kapso_setup_url_encrypted",
        "kapso_connection_type", "kapso_setup_known_numbers", "kapso_issue", "kapso_delivery_at",
    ):
        op.drop_column("whatsapp_cloud_channels", name)
