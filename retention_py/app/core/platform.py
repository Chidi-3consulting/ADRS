"""Who may use the platform (3Consulting) pages.

A platform role alone is not enough: the person must also use an address at the platform's
own domain and sign in with two-factor, so a customer account that somehow gains the flag,
or a stolen password, does not open every customer's data."""

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.auth import get_session
from app.config import PLATFORM_EMAIL_DOMAIN
from app.database import get_db

PLATFORM_ROLES = ("platform_owner", "super_admin", "support")
WRITE_ROLES = ("platform_owner", "super_admin")


def is_platform_email(email: str | None) -> bool:
    domain = (email or "").strip().lower().rpartition("@")[2].rstrip(".")
    return bool(domain) and (domain == PLATFORM_EMAIL_DOMAIN or domain.endswith("." + PLATFORM_EMAIL_DOMAIN))


def is_platform_staff(user) -> bool:
    """Holds a platform role at the platform's domain (two-factor is checked at the door)."""
    return bool(user is not None and user.platform_role in PLATFORM_ROLES and is_platform_email(user.email))


def require_platform(write: bool = False):
    def dependency(request: Request, db: Session = Depends(get_db)) -> dict:
        from app.models import User

        session = get_session(request)
        if not session or "user_id" not in session:
            raise HTTPException(status_code=303, detail="Sign in required", headers={"Location": "/login"})
        user = db.get(User, session["user_id"])
        if not is_platform_staff(user):
            raise HTTPException(status_code=403, detail="Platform staff only.")
        if not user.twofa_enabled:
            raise HTTPException(status_code=403, detail="Turn on two-factor sign-in to use the platform pages.")
        if write and user.platform_role not in WRITE_ROLES:
            raise HTTPException(status_code=403, detail="Support staff can view but not change.")
        return session

    return dependency
