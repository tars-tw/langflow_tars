"""Langflow accounts as the TARS integration sees them.

Each pwc_tars user who has entered Workflow owns one Langflow account, linked by an
``SSOUserProfile`` row (provider ``tars``, ``sso_user_id`` = pwc_tars ``sys_user.id``).
The system account is ``LANGFLOW_SUPERUSER``: the shared account that existed before
per-user sign-in, which keeps the flows everyone uses and is never linked to a person.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlmodel import col, select

from langflow.services.database.models.auth import SSOUserProfile
from langflow.services.database.models.user.crud import get_user_by_id, get_user_by_username
from langflow.services.database.models.user.model import User
from langflow.services.deps import get_settings_service
from langflow.services.tars.ticket import TARS_PROVIDER

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from sqlmodel.ext.asyncio.session import AsyncSession


@dataclass(frozen=True)
class TarsAccount:
    tars_id: str
    username: str
    last_login_at: datetime | None


async def find_tars_account(db: AsyncSession, tars_id: str) -> User | None:
    """The Langflow account of a pwc_tars user, or None if they never entered Workflow."""
    stmt = select(SSOUserProfile.user_id).where(
        SSOUserProfile.sso_provider == TARS_PROVIDER,
        SSOUserProfile.sso_user_id == tars_id,
    )
    user_id = (await db.exec(stmt)).first()
    return await get_user_by_id(db, user_id) if user_id else None


async def find_tars_id(db: AsyncSession, user_id: UUID) -> str | None:
    """The pwc_tars user a Langflow account is linked to, or None for an unlinked one."""
    stmt = select(SSOUserProfile.sso_user_id).where(
        SSOUserProfile.sso_provider == TARS_PROVIDER,
        SSOUserProfile.user_id == user_id,
    )
    return (await db.exec(stmt)).first()


_DISPLAY_NAME_MAX = 200


async def remember_display_name(db: AsyncSession, tars_id: str, name: str | None) -> None:
    """Keep the pwc_tars display name a sign-in ticket carries, for labels such as a project's owner.

    Langflow's own external sign-in stores only the email, so the name goes in ``first_name``.
    A ticket without a name leaves the stored one alone.
    """
    name = (name or "").strip()[:_DISPLAY_NAME_MAX]
    if not name:
        return
    stmt = select(SSOUserProfile).where(
        SSOUserProfile.sso_provider == TARS_PROVIDER,
        SSOUserProfile.sso_user_id == tars_id,
    )
    profile = (await db.exec(stmt)).first()
    if profile is not None and profile.first_name != name:
        profile.first_name = name
        db.add(profile)
        await db.flush()


async def display_names(db: AsyncSession, user_ids: set[UUID]) -> dict[UUID, str]:
    """Each account's pwc_tars display name, falling back to its Langflow username."""
    if not user_ids:
        return {}
    users = (await db.exec(select(User.id, User.username).where(col(User.id).in_(user_ids)))).all()
    stmt = select(SSOUserProfile.user_id, SSOUserProfile.first_name).where(
        SSOUserProfile.sso_provider == TARS_PROVIDER,
        col(SSOUserProfile.user_id).in_(user_ids),
    )
    named = {user_id: first_name for user_id, first_name in (await db.exec(stmt)).all() if first_name}
    return dict(users) | named


async def find_system_account(db: AsyncSession) -> User | None:
    """``LANGFLOW_SUPERUSER``, provided it is a superuser no pwc_tars user is linked to."""
    username = get_settings_service().auth_settings.SUPERUSER
    user = await get_user_by_username(db, username) if username else None
    if user is None or not user.is_superuser:
        return None
    linked = select(SSOUserProfile.id).where(SSOUserProfile.user_id == user.id)
    if (await db.exec(linked)).first() is not None:
        return None
    return user


async def list_tars_accounts(db: AsyncSession) -> list[TarsAccount]:
    """Every active Langflow account linked to a pwc_tars user, by username."""
    stmt = (
        select(SSOUserProfile.sso_user_id, User.username, User.last_login_at)
        .join(User, User.id == SSOUserProfile.user_id)
        .where(SSOUserProfile.sso_provider == TARS_PROVIDER, User.is_active.is_(True))  # type: ignore[attr-defined]
        .order_by(User.username)
    )
    rows = (await db.exec(stmt)).all()
    return [TarsAccount(tars_id=tars_id, username=username, last_login_at=last) for tars_id, username, last in rows]


async def list_tars_account_users(db: AsyncSession) -> list[tuple[str, User]]:
    """Every active Langflow account linked to a pwc_tars user, with that user's id."""
    stmt = (
        select(SSOUserProfile.sso_user_id, User)
        .join(User, User.id == SSOUserProfile.user_id)
        .where(SSOUserProfile.sso_provider == TARS_PROVIDER, User.is_active.is_(True))  # type: ignore[attr-defined]
        .order_by(User.username)
    )
    return [(tars_id, user) for tars_id, user in (await db.exec(stmt)).all()]
