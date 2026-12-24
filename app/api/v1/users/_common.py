from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.schemas.user import canonical_email


async def _user_by_email(db: AsyncSession, email: str):
    """The account for this email, in whatever case it was typed or stored.
    lower(email) on the column, not just the normalised input: rows stored
    before emails were normalised keep the spelling their owner typed. The
    comparison is what the unique index on lower(email) covers."""
    result = await db.execute(
        select(User).where(func.lower(User.email) == canonical_email(email)).limit(1)
    )
    return result.scalars().first()
