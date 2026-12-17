"""Reports. Running timers count up to "now"; days are UTC calendar days."""

import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.auth import CurrentUserDep, SessionDep
from app.errors import Unprocessable
from app.models import ExternalRef, Project, ProjectMember, TimeEntry, utcnow
from app.schemas import ExternalTimeSummary, GroupBy, Provider, RefKind, ReportOut, ReportRow
from app.services import get_project_for

router = APIRouter(tags=["reports"])

MAX_RANGE_DAYS = 366


def _seconds(entry: TimeEntry, now: datetime) -> int:
    if entry.duration_seconds is not None:
        return entry.duration_seconds
    return max(0, int((now - entry.started_at).total_seconds()))


class _Acc:
    __slots__ = ("total", "billable", "entries", "label")

    def __init__(self) -> None:
        self.total = 0
        self.billable = 0
        self.entries = 0
        self.label: str | None = None

    def add(self, seconds: int, billable: bool) -> None:
        self.total += seconds
        self.billable += seconds if billable else 0
        self.entries += 1

    def row(self, key: str) -> ReportRow:
        return ReportRow(
            key=key, label=self.label, total_seconds=self.total,
            billable_seconds=self.billable, entries=self.entries,
        )


@router.get("/v1/reports/summary", response_model=ReportOut)
async def summary(
    user: CurrentUserDep,
    session: SessionDep,
    from_: Annotated[date, Query(alias="from", description="Fecha inicial (UTC, inclusive)")],
    to: Annotated[date, Query(description="Fecha final (UTC, inclusive)")],
    group_by: GroupBy = "project",
    project_id: uuid.UUID | None = None,
    all_users: Annotated[
        bool, Query(description="Incluye a todo el equipo en los proyectos donde eres dueño")
    ] = False,
):
    if to < from_:
        raise Unprocessable("'to' must be on or after 'from'")
    if (to - from_).days >= MAX_RANGE_DAYS:
        raise Unprocessable(f"Range cannot exceed {MAX_RANGE_DAYS} days")

    start = datetime.combine(from_, time.min, tzinfo=UTC)
    end = datetime.combine(to + timedelta(days=1), time.min, tzinfo=UTC)

    q = select(TimeEntry).where(TimeEntry.started_at >= start, TimeEntry.started_at < end)
    if all_users:
        if project_id is not None:
            await get_project_for(session, project_id, user, owner_only=True)
            q = q.where(TimeEntry.project_id == project_id)
        else:
            owned = select(ProjectMember.project_id).where(
                ProjectMember.user_id == user.id, ProjectMember.role == "owner"
            )
            q = q.where(TimeEntry.project_id.in_(owned))
    else:
        q = q.where(TimeEntry.user_id == user.id)
        if project_id is not None:
            q = q.where(TimeEntry.project_id == project_id)

    entries = (await session.scalars(q)).all()
    now = utcnow()
    groups: dict[str, _Acc] = defaultdict(_Acc)
    grand = _Acc()

    refs_by_entry: dict[uuid.UUID, list[ExternalRef]] = defaultdict(list)
    if group_by == "external_ref" and entries:
        refs = await session.scalars(
            select(ExternalRef).where(ExternalRef.time_entry_id.in_([e.id for e in entries]))
        )
        for r in refs:
            refs_by_entry[r.time_entry_id].append(r)

    for e in entries:
        secs = _seconds(e, now)
        grand.add(secs, e.billable)
        if group_by == "project":
            keys = [(str(e.project_id), None)]
        elif group_by == "day":
            keys = [(e.started_at.astimezone(UTC).date().isoformat(), None)]
        elif group_by == "user":
            keys = [(str(e.user_id), None)]
        else:
            # An entry linked to several items counts toward each of them.
            keys = [
                (f"{r.provider}:{r.kind}:{r.external_id}", r.title) for r in refs_by_entry[e.id]
            ] or [("unlinked", None)]
        for key, label in keys:
            groups[key].add(secs, e.billable)
            if label and not groups[key].label:
                groups[key].label = label

    if group_by == "project" and groups:
        names = await session.execute(
            select(Project.id, Project.name).where(Project.id.in_([uuid.UUID(k) for k in groups]))
        )
        for pid, name in names:
            groups[str(pid)].label = name

    rows = [acc.row(k) for k, acc in groups.items()]
    rows.sort(key=lambda r: r.key if group_by == "day" else -r.total_seconds)
    return ReportOut(
        from_date=from_, to_date=to, group_by=group_by,
        total_seconds=grand.total, billable_seconds=grand.billable, rows=rows,
    )


@router.get(
    "/v1/external/{provider}/{kind}/{external_id}/time",
    response_model=ExternalTimeSummary,
    tags=["integrations"],
)
async def external_item_time(
    provider: Provider,
    kind: RefKind,
    external_id: str,
    user: CurrentUserDep,
    session: SessionDep,
):
    """Total time logged against a task or ticket from an external system.

    Visible scope: your own entries plus every entry in projects you own. This is
    what a ticketing system calls to show "time spent" on a ticket.
    """
    owned = select(ProjectMember.project_id).where(
        ProjectMember.user_id == user.id, ProjectMember.role == "owner"
    )
    entries = (
        await session.scalars(
            select(TimeEntry)
            .join(ExternalRef, ExternalRef.time_entry_id == TimeEntry.id)
            .where(
                ExternalRef.provider == provider,
                ExternalRef.kind == kind,
                ExternalRef.external_id == external_id,
                (TimeEntry.user_id == user.id) | TimeEntry.project_id.in_(owned),
            )
            .distinct()
        )
    ).all()
    now = utcnow()
    grand = _Acc()
    by_user: dict[str, _Acc] = defaultdict(_Acc)
    running = 0
    for e in entries:
        secs = _seconds(e, now)
        grand.add(secs, e.billable)
        by_user[str(e.user_id)].add(secs, e.billable)
        running += e.is_running
    return ExternalTimeSummary(
        provider=provider, kind=kind, external_id=external_id,
        total_seconds=grand.total, billable_seconds=grand.billable, entries=grand.entries,
        running_entries=running,
        by_user=sorted((a.row(k) for k, a in by_user.items()), key=lambda r: -r.total_seconds),
    )
