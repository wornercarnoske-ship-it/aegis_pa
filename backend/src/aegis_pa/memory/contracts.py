from __future__ import annotations

from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Name = Annotated[str, Field(min_length=1, max_length=160)]
SourceType = Literal["meeting_copilot", "voice_assistant", "translation", "note"]
Kind = Literal["proposal", "risk", "decision", "commitment", "completed", "cancelled", "disputed"]
Step = Literal[
    "daily_brief",
    "meetings",
    "decisions",
    "commitments",
    "risks",
    "preferences",
    "calendar",
    "draft",
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Phrase(Contract):
    utterance_key: str = Field(min_length=1, max_length=128)
    speaker: str = Field(default="", max_length=64)
    text: str = Field(min_length=1, max_length=12000)
    start_ms: int = Field(ge=0, lt=10**14)
    end_ms: int = Field(ge=0, lt=10**14)
    utterance_index: int = Field(default=0, ge=0)
    row_id: int = Field(default=0, ge=0)

    @property
    def position(self):
        return (self.start_ms, self.end_ms, self.utterance_index, self.row_id)


class MeetingCommitment(Contract):
    content: Name
    owner: str = Field(default="unknown", max_length=80)
    acceptance_type: Literal[
        "owner_committed", "owner_confirmed_assignment", "assignment_only", "collective_plan", "none"
    ] = "none"
    acceptance_evidence: str = Field(default="", max_length=500)


class Page(Contract):
    category: SourceType = "meeting_copilot"
    session_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, lt=2**31)
    page: int = Field(default=0, ge=0, lt=10**7)
    title: str = Field(min_length=1, max_length=250)
    project: str = Field(default="", max_length=160)
    started_at: AwareDatetime
    ended_at: AwareDatetime | None = None
    language: str = Field(default="zh-CN", max_length=24)
    summary: str = Field(default="", max_length=2500)
    to_do: str | list[Name] = Field(default="", max_length=2500)
    open_items: str | list[Name] = Field(default="", max_length=2500)
    decisions: list[Name] = Field(default_factory=list, max_length=100)
    commitments: list[MeetingCommitment] = Field(default_factory=list, max_length=100)
    final: bool = True
    items: list[Phrase] = Field(max_length=128)

    @model_validator(mode="after")
    def check_page(self):
        if not self.items and (self.final or self.page):
            raise ValueError("Only an initial catalog page can be empty")
        if self.ended_at and self.ended_at < self.started_at:
            raise ValueError("Invalid meeting interval")
        if len(self.model_dump_json().encode()) > 262144:
            raise ValueError("Page exceeds 256 KiB")
        if any(i.end_ms < i.start_ms for i in self.items):
            raise ValueError("Invalid phrase interval")
        positions = [i.position for i in self.items]
        if positions != sorted(set(positions)) or len(
            set(i.utterance_key for i in self.items)
        ) != len(self.items):
            raise ValueError("Duplicate or unordered ASR page")
        return self


class Filter(Contract):
    project: str = Field(default="", max_length=160)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    category: SourceType | None = None

    @model_validator(mode="after")
    def interval(self):
        if self.start and self.end and self.end <= self.start:
            raise ValueError("Expected start before end")
        return self


class Query(Filter):
    query: str = Field(min_length=1, max_length=2000)
    source_id: str | None = Field(default=None, max_length=64)
    k: int = Field(default=6, ge=1, le=6)
    rerank: bool = True
    changes: bool = False


class Preference(Contract):
    fact_key: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,96}$")
    value: str = Field(min_length=1, max_length=240)
    context: str = Field(default="default", min_length=1, max_length=160)
    valid_to: AwareDatetime | None = None
    evidence_id: str | None = Field(default=None, max_length=64)


class Item(Contract):
    project: str = Field(default="", max_length=160)
    item_key: Name
    kind: Kind
    value: str = Field(min_length=1, max_length=600)
    reason: str = Field(default="", max_length=300)
    actor: str = Field(default="self", min_length=1, max_length=100)
    occurred_at: AwareDatetime | None = None
    valid_from: AwareDatetime | None = None
    due_at: AwareDatetime | None = None
    evidence_id: str | None = Field(default=None, max_length=64)


class Workflow(Contract):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,71}$")
    description: str = Field(min_length=2, max_length=300)
    steps: list[Step] = Field(min_length=1, max_length=7)
    sections: list[Name] = Field(default_factory=list, max_length=8)
    language: str = Field(default="zh-CN", pattern=r"^[a-zA-Z-]{2,20}$")
    days: int = Field(default=7, ge=1, le=90)

    @model_validator(mode="after")
    def check_steps(self):
        if (
            ("daily_brief" in self.steps and len(self.steps) != 1)
            or len(set(self.steps)) != len(self.steps)
            or self.steps == ["draft"]
            or "draft" in self.steps[:-1]
        ):
            raise ValueError("Steps must be distinct, with any draft last")
        return self


class ItemQuery(Filter):
    item_key: str | None = Field(default=None, max_length=160)
    mode: Literal[
        "decisions", "open", "candidates", "history", "risks", "disputed", "completed", "all"
    ] = "all"
    as_of: AwareDatetime | None = None
    known_at: AwareDatetime | None = None
    due_before: AwareDatetime | None = None
    mine: bool = False
    offset: int = Field(0, ge=0)
    limit: int = Field(25, ge=1, le=100)


class Schedule(Contract):
    next_at: AwareDatetime | None = None
    interval_minutes: int = Field(default=0, ge=0, le=525600)
    project: str = Field(default="", max_length=160)

    @model_validator(mode="after")
    def check_schedule(self):
        if self.interval_minutes and (self.interval_minutes < 5 or not self.next_at):
            raise ValueError("周期任务至少间隔 5 分钟并指定下次时间")
        return self


class SkillRun(Contract):
    project: str = Field(default="", max_length=160)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None


class PersonalRequest(Contract):
    reference_time: AwareDatetime | None = None
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=80)

    @model_validator(mode="after")
    def valid_zone(self):
        try:
            ZoneInfo(self.timezone)
        except (ValueError, KeyError) as exc:
            raise ValueError("无效时区") from exc
        return self

    query: str = Field(min_length=1, max_length=2000)
    language: str = Field(default="zh-CN", pattern=r"^[a-zA-Z-]{2,20}$")
    context: str = Field(default="default", min_length=1, max_length=160)
    project: str = Field(default="", max_length=160)
    mode: Literal[
        "auto",
        "team",
        "dialog",
        "history",
        "open",
        "decisions",
        "preferences",
        "calendar",
        "email",
        "skill",
        "statistics",
        "voice",
    ] = "auto"
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    as_of: AwareDatetime | None = None
    item_key: str | None = Field(default=None, max_length=160)
    offset: int = Field(default=0, ge=0)
    skill_name: str | None = Field(default=None, max_length=72)


class ImportPage(Contract):
    owner: str = Field(min_length=1, max_length=64)
    page: Page
