"""rename venues.counter_token to venue_token

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-01 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("venues", "counter_token", new_column_name="venue_token")
    op.execute("ALTER TABLE venues RENAME CONSTRAINT venues_counter_token_key TO venues_venue_token_key")


def downgrade() -> None:
    op.execute("ALTER TABLE venues RENAME CONSTRAINT venues_venue_token_key TO venues_counter_token_key")
    op.alter_column("venues", "venue_token", new_column_name="counter_token")
