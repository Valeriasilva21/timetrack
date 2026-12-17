import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select

from app.auth import CurrentUserDep, SessionDep
from app.config import get_settings
from app.errors import Conflict, NotFound
from app.models import Project, ProjectMember
from app.schemas import MemberAdd, MemberOut, Page, ProjectCreate, ProjectOut, ProjectUpdate
from app.services import get_membership, get_project_for

router = APIRouter(prefix="/v1/projects", tags=["projects"])


def _out(project: Project, role: str) -> ProjectOut:
    out = ProjectOut.model_validate(project)
    out.role = role  # type: ignore[assignment]
    return out


@router.get("", response_model=Page[ProjectOut])
async def list_projects(
    user: CurrentUserDep,
    session: SessionDep,
    include_archived: bool = False,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    limit = min(limit, get_settings().max_page_size)
    base = (
        select(Project, ProjectMember.role)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(ProjectMember.user_id == user.id)
    )
    if not include_archived:
        base = base.where(Project.archived.is_(False))
    total = await session.scalar(select(func.count()).select_from(base.subquery()))
    rows = (await session.execute(base.order_by(Project.name, Project.id).limit(limit).offset(offset))).all()
    return Page(items=[_out(p, r) for p, r in rows], total=total or 0, limit=limit, offset=offset)


@router.post("", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
async def create_project(body: ProjectCreate, user: CurrentUserDep, session: SessionDep):
    project = Project(owner_id=user.id, **body.model_dump())
    session.add(project)
    await session.flush()
    # In Postgres a trigger already adds the owner membership; insert it only if missing.
    dialect = session.bind.dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    else:
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    await session.execute(
        dialect_insert(ProjectMember)
        .values(project_id=project.id, user_id=user.id, role="owner", created_at=project.created_at)
        .on_conflict_do_nothing(index_elements=["project_id", "user_id"])
    )
    await session.commit()
    return _out(project, "owner")


@router.get("/{project_id}", response_model=ProjectOut)
async def get_project(project_id: uuid.UUID, user: CurrentUserDep, session: SessionDep):
    project, member = await get_project_for(session, project_id, user)
    return _out(project, member.role)


@router.patch("/{project_id}", response_model=ProjectOut)
async def update_project(
    project_id: uuid.UUID, body: ProjectUpdate, user: CurrentUserDep, session: SessionDep
):
    project, member = await get_project_for(session, project_id, user, owner_only=True)
    for field, value in body.model_dump(exclude_unset=True).items():
        if field == "name" and value is None:
            continue
        setattr(project, field, value)
    await session.commit()
    await session.refresh(project)
    return _out(project, member.role)


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(project_id: uuid.UUID, user: CurrentUserDep, session: SessionDep):
    """Deletes the project and ALL of its time entries. Prefer archiving."""
    project, _ = await get_project_for(session, project_id, user, owner_only=True)
    await session.delete(project)
    await session.commit()


# --------------------------------------------------------------------------- members
@router.get("/{project_id}/members", response_model=list[MemberOut])
async def list_members(project_id: uuid.UUID, user: CurrentUserDep, session: SessionDep):
    await get_project_for(session, project_id, user)
    rows = await session.scalars(
        select(ProjectMember)
        .where(ProjectMember.project_id == project_id)
        .order_by(ProjectMember.created_at)
    )
    return rows.all()


@router.post("/{project_id}/members", response_model=MemberOut, status_code=status.HTTP_201_CREATED)
async def add_member(
    project_id: uuid.UUID, body: MemberAdd, user: CurrentUserDep, session: SessionDep
):
    await get_project_for(session, project_id, user, owner_only=True)
    if await get_membership(session, project_id, body.user_id):
        raise Conflict("User is already a member")
    member = ProjectMember(project_id=project_id, user_id=body.user_id, role=body.role)
    session.add(member)
    await session.commit()
    return member


@router.delete("/{project_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    project_id: uuid.UUID, user_id: uuid.UUID, user: CurrentUserDep, session: SessionDep
):
    """Owners remove members; a member may remove themselves. Their entries are kept."""
    if user_id != user.id:
        await get_project_for(session, project_id, user, owner_only=True)
    member = await get_membership(session, project_id, user_id)
    if member is None:
        raise NotFound("Member not found")
    if member.role == "owner":
        raise Conflict("The owner cannot be removed")
    await session.delete(member)
    await session.commit()
