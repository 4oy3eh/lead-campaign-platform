"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}
"""

from __future__ import annotations

from alembic import op

revision: str = ${repr(up_revision)}
down_revision: str | None = ${repr(down_revision)}
branch_labels: str | None = ${repr(branch_labels)}
depends_on: str | None = ${repr(depends_on)}


def upgrade() -> None:
    """Apply this revision.

    Hand-written SQL through ``op.execute``, idempotent, never dropping data.
    A per-profile table change loops over the matching ``pg_tables`` rows and
    also updates ``ensure_profile_tables``.
    """
    ${upgrades if upgrades else "op.execute(...)"}


def downgrade() -> None:
    """Not supported.

    Raises:
        NotImplementedError: Always; restore a backup instead.
    """
    raise NotImplementedError("downgrades are not supported; restore a backup")
