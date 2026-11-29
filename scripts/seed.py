"""Seed demo data into an existing venue for local development.

    uv run python -m scripts.seed --clerk-user-id user_2abc...

Looks up the venue linked to that Clerk account (created by the Clerk webhook on `user.created`)
and adds positions A-1..A-20 and B-1..B-20 plus an open event, so the Venue app has something
to work with once signed in with that account.
Safe to re-run: positions are skipped if the venue already has any, the event if it already has one.
"""

import argparse
import asyncio
import sys
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.config.database import async_session_factory, engine
from app.models import Event, Position, Venue

POSITIONS_PER_ZONE = 20


async def seed(clerk_id: str) -> None:
    async with async_session_factory() as db:
        venue = await db.scalar(select(Venue).where(Venue.clerk_id == clerk_id))
        if venue is None:
            await engine.dispose()
            sys.exit(
                f"No venue is linked to Clerk user {clerk_id}. Create the user in the Clerk dashboard "
                "so the webhook provisions its venue, then run this again."
            )

        has_positions = await db.scalar(select(func.count()).where(Position.venue_id == venue.id)) > 0
        has_event = await db.scalar(select(func.count()).where(Event.venue_id == venue.id)) > 0

        if not has_positions:
            for zone in ("A", "B"):
                for number in range(1, POSITIONS_PER_ZONE + 1):
                    db.add(Position(venue_id=venue.id, zone=zone, number=number))
        if not has_event:
            db.add(
                Event(
                    venue_id=venue.id,
                    name="Demo night",
                    starts_at=datetime.now(timezone.utc),
                    offer_text="Show your claim at the bar for a free shot",
                    status="open",
                    opened_at=func.now(),
                )
            )
        await db.commit()
        venue_name, counter_token = venue.name, venue.counter_token
    await engine.dispose()

    print(f"Seeded {venue_name}\n")
    print(f"Clerk user:     {clerk_id}")
    print(f"Counter token:  {counter_token}")
    if has_positions:
        print("Positions:      already present, skipped")
    else:
        print(f"Positions:      A-1 to A-{POSITIONS_PER_ZONE}, B-1 to B-{POSITIONS_PER_ZONE}")
    print("Event:          already present, skipped" if has_event else "Event:          Demo night (open)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--clerk-user-id", required=True, help="e.g. user_2abc... from Clerk")
    args = parser.parse_args()
    asyncio.run(seed(args.clerk_user_id))
