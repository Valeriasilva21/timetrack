import uuid
from datetime import date, datetime
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    model_validator,
)

T = TypeVar("T")


def _strip_microseconds(v: datetime) -> datetime:
    return v.replace(microsecond=0)


# All timestamps must carry a timezone; they are stored in UTC at second precision.
Timestamp = Annotated[AwareDatetime, AfterValidator(_strip_microseconds)]
Provider = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,49}$")]
RefKind = Literal["task", "ticket", "other"]
WebhookEvent = Literal[
    "time_entry.created",
    "time_entry.updated",
    "time_entry.deleted",
    "timer.started",
    "timer.stopped",
]
WEBHOOK_EVENTS: tuple[str, ...] = WebhookEvent.__args__  # type: ignore[attr-defined]


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    limit: int
    offset: int


# --------------------------------------------------------------------------- projects
class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None
    color: Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")] | None = None


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None
    color: Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")] | None = None
    archived: bool | None = None


class ProjectOut(ORM):
    id: uuid.UUID
    owner_id: uuid.UUID
    name: str
    description: str | None
    color: str | None
    archived: bool
    created_at: datetime
    updated_at: datetime
    role: Literal["owner", "member"] | None = None


class MemberAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: uuid.UUID
    role: Literal["member"] = "member"


class MemberOut(ORM):
    project_id: uuid.UUID
    user_id: uuid.UUID
    role: str
    created_at: datetime


# --------------------------------------------------------------------------- external refs
class ExternalRefIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Provider = Field(description="Sistema externo, p. ej. 'jira', 'linear', 'zendesk', 'internal-tickets'")
    kind: RefKind
    external_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    url: HttpUrl | None = None
    title: Annotated[str, StringConstraints(max_length=500)] | None = None


class ExternalRefOut(ORM):
    id: uuid.UUID
    time_entry_id: uuid.UUID
    provider: str
    kind: str
    external_id: str
    url: str | None
    title: str | None
    created_at: datetime


# --------------------------------------------------------------------------- time entries
class TimeEntryCreate(BaseModel):
    """A completed entry logged manually."""

    model_config = ConfigDict(extra="forbid")
    project_id: uuid.UUID
    started_at: Timestamp
    ended_at: Timestamp
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None
    billable: bool = False
    external_refs: list[ExternalRefIn] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _check_range(self):
        if self.ended_at <= self.started_at:
            raise ValueError("ended_at must be after started_at")
        return self


class TimeEntryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: uuid.UUID | None = None
    started_at: Timestamp | None = None
    ended_at: Timestamp | None = None
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None
    billable: bool | None = None


class TimeEntryOut(ORM):
    id: uuid.UUID
    user_id: uuid.UUID
    project_id: uuid.UUID
    description: str | None
    billable: bool
    started_at: datetime
    ended_at: datetime | None
    duration_seconds: int | None
    is_running: bool
    created_at: datetime
    updated_at: datetime
    external_refs: list[ExternalRefOut]


class TimerStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: uuid.UUID
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None
    billable: bool = False
    started_at: Timestamp | None = Field(default=None, description="Por defecto, ahora")
    external_refs: list[ExternalRefIn] = Field(default_factory=list, max_length=20)


class TimerStop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ended_at: Timestamp | None = Field(default=None, description="Por defecto, ahora")


# --------------------------------------------------------------------------- reports
GroupBy = Literal["project", "day", "user", "external_ref"]


class ReportRow(BaseModel):
    key: str
    label: str | None = None
    total_seconds: int
    billable_seconds: int
    entries: int


class ReportOut(BaseModel):
    from_date: date
    to_date: date
    group_by: GroupBy
    total_seconds: int
    billable_seconds: int
    rows: list[ReportRow]


class ExternalTimeSummary(BaseModel):
    provider: str
    kind: str
    external_id: str
    total_seconds: int
    billable_seconds: int
    entries: int
    running_entries: int
    by_user: list[ReportRow]


# --------------------------------------------------------------------------- api keys
class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class ApiKeyOut(ORM):
    id: uuid.UUID
    name: str
    prefix: str
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class ApiKeyCreated(ApiKeyOut):
    key: str = Field(description="Se muestra una sola vez. Guárdala en un lugar seguro.")


# --------------------------------------------------------------------------- webhooks
class WebhookCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: HttpUrl
    events: list[WebhookEvent] = Field(min_length=1)


class WebhookUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: HttpUrl | None = None
    events: list[WebhookEvent] | None = Field(default=None, min_length=1)
    active: bool | None = None


class WebhookOut(ORM):
    id: uuid.UUID
    url: str
    events: list[str]
    active: bool
    created_at: datetime


class WebhookCreated(WebhookOut):
    secret: str = Field(description="Secreto para verificar la firma. Se muestra una sola vez.")


class WebhookDeliveryOut(ORM):
    id: uuid.UUID
    event_type: str
    status: str
    attempts: int
    next_attempt_at: datetime
    last_error: str | None
    created_at: datetime
    delivered_at: datetime | None


class Me(BaseModel):
    user_id: uuid.UUID
    email: str | None
    auth_method: Literal["jwt", "api_key"]
