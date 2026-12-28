from dataclasses import dataclass
from enum import StrEnum


class Status(StrEnum):
    PENDING = "pending"          # waiting for its header
    NEED_HASH = "need_hash"      # waiting for the browser's content ID
    NEW = "new"                  # will be imported
    ALREADY = "already"          # verified copy is in the library
    REMOVED = "removed"          # imported before, no longer in the library
    HELD = "held"                # no believable date
    UNSUPPORTED = "unsupported"  # not imported
    IMPORTED = "imported"        # imported and verified in this session
    FAILED = "failed"


ON_NAS = frozenset({Status.ALREADY, Status.IMPORTED})


class DateSource(StrEnum):
    EXIF = "exif"
    SIDECAR = "sidecar"
    MP4 = "mp4"
    MTIME = "mtime"
    MANUAL = "manual"


@dataclass(frozen=True)
class MediaInfo:
    captured_at: str | None = None   # "YYYY-MM-DDTHH:MM:SS", camera local time
    date_source: DateSource | None = None
    model: str | None = None
    orientation: int = 1
    preview_offset: int | None = None
    preview_length: int | None = None
