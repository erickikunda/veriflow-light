"""Rename API caller storage to principal names; no credential was ever stored in it."""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    # SQLite rewrites the foreign key and unique constraint that refer to the renamed objects.
    op.execute("ALTER TABLE api_tokens RENAME TO api_principals")
    op.execute("ALTER TABLE api_principals RENAME COLUMN token_sha256 TO lookup_sha256")
    op.execute("ALTER TABLE pr_scan_requests RENAME COLUMN token_id TO principal_id")


def downgrade():
    op.execute("ALTER TABLE pr_scan_requests RENAME COLUMN principal_id TO token_id")
    op.execute("ALTER TABLE api_principals RENAME COLUMN lookup_sha256 TO token_sha256")
    op.execute("ALTER TABLE api_principals RENAME TO api_tokens")
