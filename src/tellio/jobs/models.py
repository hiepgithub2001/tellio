"""One durable task represents one video and its exact chapters."""

import json
from dataclasses import dataclass
from enum import StrEnum


class Status(StrEnum):
    PENDING = "PENDING"
    RENDERING = "RENDERING"
    RENDER_FAILED = "RENDER_FAILED"
    RENDERED = "RENDERED"
    UPLOADING = "UPLOADING"
    UPLOAD_FAILED = "UPLOAD_FAILED"
    VIDEO_UPLOADED = "VIDEO_UPLOADED"
    UPLOADING_METADATA = "UPLOADING_METADATA"
    METADATA_FAILED = "METADATA_FAILED"
    UPLOADED = "UPLOADED"
    UPLOAD_REVIEW = "UPLOAD_REVIEW"


@dataclass(frozen=True)
class Task:
    id: int
    story: str
    chapters: tuple[int, ...]
    status: Status
    priority: int
    retry_count: int
    next_retry_at: int | None
    youtube_id: str | None
    duration_seconds: float | None
    last_error: str | None
    created_at: int
    updated_at: int
    upload_uri: str | None
    upload_size: int | None
    upload_mtime_ns: int | None

    @classmethod
    def from_row(cls, row):
        data = dict(row)
        data["chapters"] = tuple(json.loads(data["chapters"]))
        data["status"] = Status(data["status"])
        return cls(**data)

    @property
    def label(self):
        first, last = self.chapters[0], self.chapters[-1]
        return f"{self.story} {first}-{last}" if first != last else f"{self.story} {first}"


@dataclass(frozen=True)
class PlannedTask:
    story: str
    chapters: tuple[int, ...]
    status: Status
    priority: int = 0
    youtube_id: str | None = None
