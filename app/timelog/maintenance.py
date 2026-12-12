"""Maintenance mode (Admin > Settings): a banner on every page and read-only access for everyone but administrators.

The lock is enforced in `security.verify_csrf`, which every POST goes through."""
from typing import Optional

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from .app_settings import get_flag, get_setting, ui_font
from .db import get_db
from .models import SETTING_MAINTENANCE_ENABLED, SETTING_MAINTENANCE_MESSAGE, User

MAX_MESSAGE = 500
REFUSED = "Maintenance in progress: Timelog is read-only, so nothing was saved."

# POSTs that enter no data: signing in / out, colour theme, dismissing a notice.
_ALLOWED_PATHS = ("/login", "/logout", "/preferences/theme")


class MaintenanceLocked(Exception):
    pass


def load_maintenance(request: Request, db: Session = Depends(get_db)) -> None:
    """App-wide dependency: makes the banner available to every page, including the sign-in page."""
    request.state.font = ui_font(db)     # interface font, also needed on the sign-in page
    request.state.maintenance = (
        {"message": get_setting(db, SETTING_MAINTENANCE_MESSAGE)}
        if get_flag(db, SETTING_MAINTENANCE_ENABLED) else None)


def is_locked(request: Request, user: Optional[User]) -> bool:
    """True while maintenance is on for anyone but an administrator."""
    return bool(getattr(request.state, "maintenance", None)) and user is not None and not user.is_admin


def refuse_if_locked(request: Request, db: Session) -> None:
    path = request.url.path
    if path in _ALLOWED_PATHS or (path.startswith("/notices/") and path.endswith("/read")):
        return
    uid = request.session.get("uid")
    if is_locked(request, db.get(User, uid) if uid else None):
        raise MaintenanceLocked()
