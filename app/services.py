"""Domain logic shared by the routers."""

import uuid
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import CurrentUser
from app.errors import Conflict, Forbidden, NotFound, Unprocessable
from app.models import ExternalRef, Project, ProjectMember, TimeEntry
from app.schemas import ExternalRefIn



async def get_membership(
    session: AsyncSession, project_id: uuid.UUID, user_id: uuid.UUID
) -> ProjectMember | None:
    return await session.get(ProjectMember, (project_id, user_id))


async def get_project_for(
    session: AsyncSession,
    project_id: uuid.UUID,
    user: CurrentUser,
    *,
    owner_only: bool = False,
) -> tuple[Project, ProjectMember]:
    """Load a project the user belongs to. Non-members get 404, not 403, to avoid leaking ids."""
    member = await get_membership(session, project_id, user.id)
    project = await session.get(Project, project_id) if member else None
    if project is None or member is None:
        raise NotFound("Project not found")
    if owner_only and member.role != "owner":
        raise Forbidden("Only the project owner can do this")
    return project, member


async def ensure_can_log_time(session: AsyncSession, project_id: uuid.UUID, user: CurrentUser) -> Project:
    project, _ = await get_project_for(session, project_id, user)
    if project.archived:
        raise Conflict("Project is archived", code="project_archived")
    return project


async def ensure_no_overlap(
    session: AsyncSession,
    user_id: uuid.UUID,
    started_at: datetime,
    ended_at: datetime | None,
    *,
    exclude_id: uuid.UUID | None = None,
) -> None:
    """Application-level overlap check. The Postgres exclusion constraint is the real guard."""
    conditions = [
        TimeEntry.user_id == user_id,
        or_(TimeEntry.ended_at.is_(None), TimeEntry.ended_at > started_at),
    ]
    if ended_at is not None:
        conditions.append(TimeEntry.started_at < ended_at)
    if exclude_id is not None:
        conditions.append(TimeEntry.id != exclude_id)
    clash = await session.scalar(select(TimeEntry.id).where(and_(*conditions)).limit(1))
    if clash is not None:
        raise Conflict(
            "This time range overlaps another entry",
            code="time_overlap",
            details={"conflicting_entry_id": str(clash)},
        )


async def get_running_entry(session: AsyncSession, user_id: uuid.UUID) -> TimeEntry | None:
    return await session.scalar(
        select(TimeEntry).where(TimeEntry.user_id == user_id, TimeEntry.ended_at.is_(None))
    )


async def get_entry_for(
    session: AsyncSession, entry_id: uuid.UUID, user: CurrentUser, *, write: bool = False
) -> TimeEntry:
    """Owners of an entry can read and write it; project owners can read it."""
    entry = await session.get(TimeEntry, entry_id)
    if entry is None:
        raise NotFound("Time entry not found")
    if entry.user_id == user.id:
        return entry
    member = await get_membership(session, entry.project_id, user.id)
    if member is not None and member.role == "owner":
        if write:
            raise Forbidden("Only the author can modify this entry")
        return entry
    raise NotFound("Time entry not found")


def close_entry(entry: TimeEntry, ended_at: datetime) -> None:
    if ended_at <= entry.started_at:
        raise Unprocessable("ended_at must be after started_at")
    entry.ended_at = ended_at
    entry.duration_seconds = int((ended_at - entry.started_at).total_seconds())


def build_refs(refs: list[ExternalRefIn]) -> list[ExternalRef]:
    seen: set[tuple[str, str, str]] = set()
    out: list[ExternalRef] = []
    for ref in refs:
        key = (ref.provider, ref.kind, ref.external_id)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            ExternalRef(
                provider=ref.provider,
                kind=ref.kind,
                external_id=ref.external_id,
                url=str(ref.url) if ref.url else None,
                title=ref.title,
            )
        )
    return out
