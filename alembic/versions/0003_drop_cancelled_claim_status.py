"""drop the cancelled claim status

Claims can't be cancelled any more: closing an event deletes its pending claims, and leftover pending
claims will be deleted by a background task. Existing cancelled claims are deleted.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DELETE FROM claims WHERE status = 'cancelled'")
    # Postgres can't drop an enum value: build the type again. The partial index and check constraint
    # compare status to literals of the old type, so they are dropped and re-created around the swap.
    op.execute("DROP INDEX claims_one_per_position")
    op.execute("ALTER TABLE claims DROP CONSTRAINT claims_check")
    op.execute("ALTER TABLE claims ALTER COLUMN status DROP DEFAULT")
    op.execute("ALTER TYPE claim_status RENAME TO claim_status_old")
    op.execute("CREATE TYPE claim_status AS ENUM ('pending', 'stored', 'collected', 'unclaimed')")
    op.execute("ALTER TABLE claims ALTER COLUMN status TYPE claim_status USING status::text::claim_status")
    op.execute("ALTER TABLE claims ALTER COLUMN status SET DEFAULT 'pending'")
    op.execute("DROP TYPE claim_status_old")
    op.execute("ALTER TABLE claims ADD CONSTRAINT claims_check CHECK (status <> 'stored' OR position_id IS NOT NULL)")
    op.execute("CREATE UNIQUE INDEX claims_one_per_position ON claims (event_id, position_id) WHERE status = 'stored'")


def downgrade() -> None:
    # Appended last, where 0001 had it. The deleted cancelled claims don't come back.
    op.execute("ALTER TYPE claim_status ADD VALUE IF NOT EXISTS 'cancelled' AFTER 'unclaimed'")
