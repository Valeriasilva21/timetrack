import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth import CurrentUserDep, SessionDep
from app.config import get_settings
from app.errors import Conflict, NotFound, Unprocessable
from app.models import ExternalRef, Project, TimeEntry, utcnow
from app.schemas import (
    AwareDatetime,
    ExternalRefIn,
    ExternalRefOut,
    Page,
    TimeEntryCreate,
    TimeEntryOut,
    TimeEntryUpdate,
    TimerStart,
    TimerStop,
)
from app.services import (
    build_refs,
    close_entry,
    ensure_can_log_time,
    ensure_no_overlap,
    get_entry_for,
    get_project_for,
    get_running_entry,
)
from app.webhooks import enqueue_event

router = APIRouter(tags=["time entries"])


async def _reload(session: AsyncSession, entry_id: uuid.UUID) -> TimeEntry:
    entry = await session.scalar(
        select(TimeEntry)
        .where(TimeEntry.id == entry_id)
        .options(selectinload(TimeEntry.external_refs))
        .execution_options(populate_existing=True)
    )
    if entry is None:
        raise NotFound("Time entry not found")
    return entry


async def _emit(session: AsyncSession, entry: TimeEntry, event: str, payload: dict | None = None):
    project = await session.get(Project, entry.project_id)
    recipients = {entry.user_id}
    if project is not None:
        recipients.add(project.owner_id)
    data = payload if payload is not None else TimeEntryOut.model_validate(entry).model_dump(mode="json")
    await enqueue_event(session, recipients, event, data)


# --------------------------------------------------------------------------- time entries
@router.get("/v1/time-entries", response_model=Page[TimeEntryOut])
async def list_time_entries(
    user: CurrentUserDep,
    session: SessionDep,
    from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    to: AwareDatetime | None = None,
    project_id: uuid.UUID | None = None,
    user_id: Annotated[
        uuid.UUID | None,
        Query(description="Solo para dueños del proyecto: filtra por otro usuario. Requiere project_id."),
    ] = None,
    all_users: Annotated[
        bool, Query(description="Solo para dueños del proyecto: incluye entradas de todo el equipo.")
    ] = False,
    provider: str | None = None,
    external_id: str | None = None,
    billable: bool | None = None,
    running: bool | None = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    limit = min(limit, get_settings().max_page_size)
    q = select(TimeEntry)

    if user_id is not None or all_users:
        if project_id is None:
            raise Unprocessable("project_id is required to see other users' entries")
        await get_project_for(session, project_id, user, owner_only=True)
        if user_id is not None:
            q = q.where(TimeEntry.user_id == user_id)
    else:
        q = q.where(TimeEntry.user_id == user.id)

    if project_id is not None:
        q = q.where(TimeEntry.project_id == project_id)
    if from_ is not None:
        q = q.where(TimeEntry.started_at >= from_)
    if to is not None:
        q = q.where(TimeEntry.started_at < to)
    if billable is not None:
        q = q.where(TimeEntry.billable.is_(billable))
    if running is not None:
        q = q.where(TimeEntry.ended_at.is_(None) if running else TimeEntry.ended_at.is_not(None))
    if provider or external_id:
        sub = select(ExternalRef.time_entry_id)
        if provider:
            sub = sub.where(ExternalRef.provider == provider)
        if external_id:
            sub = sub.where(ExternalRef.external_id == external_id)
        q = q.where(TimeEntry.id.in_(sub))

    total = await session.scalar(select(func.count()).select_from(q.subquery()))
    rows = await session.scalars(
        q.options(selectinload(TimeEntry.external_refs))
        .order_by(TimeEntry.started_at.desc(), TimeEntry.id)
        .limit(limit)
        .offset(offset)
    )
    return Page(items=rows.all(), total=total or 0, limit=limit, offset=offset)


@router.post("/v1/time-entries", response_model=TimeEntryOut, status_code=status.HTTP_201_CREATED)
async def create_time_entry(body: TimeEntryCreate, user: CurrentUserDep, session: SessionDep):
    if body.ended_at > utcnow():
        raise Unprocessable("ended_at cannot be in the future; use the timer instead")
    await ensure_can_log_time(session, body.project_id, user)
    await ensure_no_overlap(session, user.id, body.started_at, body.ended_at)
    entry = TimeEntry(
        user_id=user.id,
        project_id=body.project_id,
        description=body.description,
        billable=body.billable,
        started_at=body.started_at,
    )
    close_entry(entry, body.ended_at)
    entry.external_refs = build_refs(body.external_refs)
    session.add(entry)
    await session.flush()
    entry = await _reload(session, entry.id)
    await _emit(session, entry, "time_entry.created")
    await session.commit()
    return entry


@router.get("/v1/time-entries/{entry_id}", response_model=TimeEntryOut)
async def get_time_entry(entry_id: uuid.UUID, user: CurrentUserDep, session: SessionDep):
    await get_entry_for(session, entry_id, user)
    return await _reload(session, entry_id)


@router.patch("/v1/time-entries/{entry_id}", response_model=TimeEntryOut)
async def update_time_entry(
    entry_id: uuid.UUID, body: TimeEntryUpdate, user: CurrentUserDep, session: SessionDep
):
    entry = await get_entry_for(session, entry_id, user, write=True)
    changes = body.model_dump(exclude_unset=True)
    if "ended_at" in changes and changes["ended_at"] is None:
        raise Unprocessable("ended_at cannot be cleared; start a new timer instead")
    if changes.get("project_id") and changes["project_id"] != entry.project_id:
        await ensure_can_log_time(session, changes["project_id"], user)

    started_at: datetime = changes.get("started_at") or entry.started_at
    ended_at: datetime | None = changes.get("ended_at") or entry.ended_at
    now = utcnow()
    if ended_at is not None and ended_at > now:
        raise Unprocessable("ended_at cannot be in the future")
    if ended_at is None and started_at > now:
        raise Unprocessable("A running timer cannot start in the future")
    if ended_at is not None and ended_at <= started_at:
        raise Unprocessable("ended_at must be after started_at")
    await ensure_no_overlap(session, entry.user_id, started_at, ended_at, exclude_id=entry.id)

    was_running = entry.is_running
    for field in ("project_id", "description", "billable"):
        if field in changes:
            setattr(entry, field, changes[field])
    entry.started_at = started_at
    if ended_at is not None:
        close_entry(entry, ended_at)
    entry.updated_at = now
    await session.flush()
    entry = await _reload(session, entry.id)
    await _emit(session, entry, "time_entry.updated")
    if was_running and not entry.is_running:
        await _emit(session, entry, "timer.stopped")
    await session.commit()
    return entry


@router.delete("/v1/time-entries/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_time_entry(entry_id: uuid.UUID, user: CurrentUserDep, session: SessionDep):
    entry = await get_entry_for(session, entry_id, user, write=True)
    payload = {"id": str(entry.id), "user_id": str(entry.user_id), "project_id": str(entry.project_id)}
    await _emit(session, entry, "time_entry.deleted", payload)
    await session.delete(entry)
    await session.commit()


# --------------------------------------------------------------------------- external refs
@router.post(
    "/v1/time-entries/{entry_id}/external-refs",
    response_model=ExternalRefOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_external_ref(
    entry_id: uuid.UUID, body: ExternalRefIn, user: CurrentUserDep, session: SessionDep
):
    entry = await get_entry_for(session, entry_id, user, write=True)
    exists = await session.scalar(
        select(ExternalRef.id).where(
            ExternalRef.time_entry_id == entry.id,
            ExternalRef.provider == body.provider,
            ExternalRef.kind == body.kind,
            ExternalRef.external_id == body.external_id,
        )
    )
    if exists:
        raise Conflict("This reference is already linked", details={"id": str(exists)})
    (ref,) = build_refs([body])
    ref.time_entry_id = entry.id
    session.add(ref)
    await session.flush()
    await _emit(session, await _reload(session, entry.id), "time_entry.updated")
    await session.commit()
    return ref


@router.delete(
    "/v1/time-entries/{entry_id}/external-refs/{ref_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def remove_external_ref(
    entry_id: uuid.UUID, ref_id: uuid.UUID, user: CurrentUserDep, session: SessionDep
):
    entry = await get_entry_for(session, entry_id, user, write=True)
    ref = await session.get(ExternalRef, ref_id)
    if ref is None or ref.time_entry_id != entry.id:
        raise NotFound("External reference not found")
    await session.delete(ref)
    await session.flush()
    await _emit(session, await _reload(session, entry.id), "time_entry.updated")
    await session.commit()


# --------------------------------------------------------------------------- timer
@router.get("/v1/timer", response_model=TimeEntryOut | None, tags=["timer"])
async def current_timer(user: CurrentUserDep, session: SessionDep):
    """The running entry, or null."""
    entry = await get_running_entry(session, user.id)
    return await _reload(session, entry.id) if entry else None


@router.post("/v1/timer/start", response_model=TimeEntryOut, status_code=status.HTTP_201_CREATED, tags=["timer"])
async def start_timer(body: TimerStart, user: CurrentUserDep, session: SessionDep):
    if await get_running_entry(session, user.id):
        raise Conflict("A timer is already running; stop it first", code="timer_running")
    now = utcnow().replace(microsecond=0)
    started_at = body.started_at or now
    if started_at > now:
        raise Unprocessable("started_at cannot be in the future")
    await ensure_can_log_time(session, body.project_id, user)
    await ensure_no_overlap(session, user.id, started_at, None)
    entry = TimeEntry(
        user_id=user.id,
        project_id=body.project_id,
        description=body.description,
        billable=body.billable,
        started_at=started_at,
    )
    entry.external_refs = build_refs(body.external_refs)
    session.add(entry)
    await session.flush()
    entry = await _reload(session, entry.id)
    await _emit(session, entry, "timer.started")
    await session.commit()
    return entry


@router.post("/v1/timer/stop", response_model=TimeEntryOut, tags=["timer"])
async def stop_timer(user: CurrentUserDep, session: SessionDep, body: TimerStop | None = None):
    entry = await get_running_entry(session, user.id)
    if entry is None:
        raise NotFound("No timer is running", code="no_timer")
    explicit = body.ended_at if body else None
    if explicit is not None and explicit > utcnow():
        raise Unprocessable("ended_at cannot be in the future")
    ended_at = explicit or utcnow().replace(microsecond=0)
    if explicit is None and ended_at <= entry.started_at:
        # Stopped within the same second it started: count it as one second.
        ended_at = entry.started_at + timedelta(seconds=1)
    close_entry(entry, ended_at)
    entry.updated_at = utcnow()
    await session.flush()
    entry = await _reload(session, entry.id)
    await _emit(session, entry, "timer.stopped")
    await session.commit()
    return entry

