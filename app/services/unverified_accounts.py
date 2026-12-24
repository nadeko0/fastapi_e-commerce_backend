"""Deletes the accounts whose email address was never confirmed."""

import logging
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.clock import utc_now
from app.models.address import Address
from app.models.user import User

logger = logging.getLogger(__name__)

# Told in the registration mail (app/templates/email/welcome.html).
UNVERIFIED_ACCOUNT_DAYS = 30


def delete_unverified_accounts(db: Session, batch_size: int = 100) -> int:
    """Anyone can register an address that is not theirs, with a password of
    their choosing. The account must not wait for the owner of the address to
    open an old link, nor keep the address taken.

    Counted from the registration, not from the last activity: whoever chose
    the password can log in as often as they like. Accounts with an order,
    administrators and deactivated accounts (an erasure request, which has its
    own purge) stay. Deleted, not anonymised: without an order there is no
    record to keep. Commits per batch; returns the number deleted.
    """
    abandoned = select(User.id).where(
        User.is_email_verified.is_(False),
        User.is_active.is_(True),
        User.role != "admin",
        User.created_at < utc_now() - timedelta(days=UNVERIFIED_ACCOUNT_DAYS),
        ~User.orders.any(),
    ).order_by(User.id).limit(batch_size).with_for_update()
    deleted = 0
    while ids := db.scalars(abandoned).all():
        db.execute(delete(Address).where(Address.user_id.in_(ids)))
        db.execute(delete(User).where(User.id.in_(ids)))
        db.commit()
        deleted += len(ids)
    logger.info("Deleted %d account(s) with an unconfirmed email address", deleted)
    return deleted
