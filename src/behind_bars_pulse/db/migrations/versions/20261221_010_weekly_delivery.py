# ABOUTME: Persist the SMTP delivery state on the unique weekly digest row.
# ABOUTME: Existing rows have unknown delivery history and must not be replayed.

from alembic import op

revision = "010"
down_revision = "009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The web lifespan can create the table from current metadata on fresh installs.
    op.execute(
        "ALTER TABLE weekly_digests ADD COLUMN IF NOT EXISTS "
        "delivery_status VARCHAR(20) NOT NULL DEFAULT 'legacy'"
    )


def downgrade() -> None:
    raise RuntimeError("Preserve delivery history. Roll back the application only.")
