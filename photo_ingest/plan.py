"""Pure decisions of an import: what a file is, its date, whether it is a duplicate, and its name."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import chain, count
from zoneinfo import ZoneInfo

from .models import DateSource, MediaInfo, Status
from .store import StoreError, safe_name

RAW_EXTENSIONS = frozenset({".arw", ".nef", ".cr2", ".cr3", ".dng", ".orf", ".rw2", ".raf"})
STILL_EXTENSIONS = RAW_EXTENSIONS | {".jpg", ".jpeg", ".heic"}
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mts", ".avi"})

# Everything dropped without a word. When unsure a file does not belong here: ignored files
# do not block "safe to format".
IGNORED_PREFIX = "._"
IGNORED_FOLDERS = frozenset({"system volume information"})  # dot-folders are ignored too
IGNORED_NAMES = frozenset({".ds_store", "thumbs.db", "mediapro.xml", "status.bin"})
IGNORED_ENDINGS = (".thm", ".ctg", ".bdm", ".mpl", ".cpi", ".ind", ".bnp", ".inp", ".int", ".sony.txt")
CAMERA_DATA_ENDINGS = (".dat", ".bin")
CAMERA_DATA_FOLDERS = frozenset({"private", "avf_info"})

CLIP_THUMBNAIL_FOLDER = "thmbnl"
_CLIP_THUMBNAIL = re.compile(r".+T\d\d\.JPG", re.IGNORECASE | re.DOTALL)

CARD_FOLDERS = frozenset({"dcim", "private", "m4root"})
QUICK_MTIME_MS = 2000
FIRST_DAY = date(2000, 1, 1)

_CLIP_XML = re.compile(r"(.+?)(M\d\d\.XML)", re.IGNORECASE | re.DOTALL)
_SUFFIX = re.compile(r"-(?:[2-9]|[1-9]\d+)$")


def extension(name: str) -> str:
    dot = name.rfind(".")
    return name[dot:].lower() if dot > 0 else ""


def split_path(path: str) -> tuple[str, str]:
    folder, _, name = path.rpartition("/")
    return folder, name


def _ignored(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1].casefold()
    # the chosen folder itself may be called anything
    inner = [p.casefold() for p in parts[1:-1]]
    if name.startswith(IGNORED_PREFIX) or name in IGNORED_NAMES or name.endswith(IGNORED_ENDINGS):
        return True
    if any(p.startswith(".") or p in IGNORED_FOLDERS for p in inner):
        return True
    if inner and inner[-1] == CLIP_THUMBNAIL_FOLDER and _CLIP_THUMBNAIL.fullmatch(name):
        return True
    return name.endswith(CAMERA_DATA_ENDINGS) and any(p.casefold() in CAMERA_DATA_FOLDERS for p in parts[:-1])


def classify(path: str, size: int) -> tuple[Status, str | None] | None:
    """None for a file to ignore, else PENDING or UNSUPPORTED with its reason."""
    if _ignored(path):
        return None
    name = split_path(path)[1]
    ext = extension(name)
    if not (ext in STILL_EXTENSIONS or ext in VIDEO_EXTENSIONS or _CLIP_XML.fullmatch(name)):
        return Status.UNSUPPORTED, "this type of file is not imported"
    try:
        safe_name(name)
    except StoreError:
        return Status.UNSUPPORTED, "the file name is not allowed"
    if size == 0:
        return Status.UNSUPPORTED, "the file is empty"
    return Status.PENDING, None


def is_card(paths: Iterable[str]) -> bool:
    """True when the chosen folder holds a card folder and is not one itself, as PRIVATE/M4ROOT would be."""
    return any(len(parts) > 2 and parts[1].casefold() in CARD_FOLDERS and parts[0].casefold() not in CARD_FOLDERS
               for parts in (p.split("/") for p in paths))


def split_name(name: str) -> tuple[str, str]:
    """The stem that partners share and the rest: C0005M01.XML is ("C0005", "M01.XML")."""
    clip = _CLIP_XML.fullmatch(name)
    if clip:
        return clip.group(1), clip.group(2)
    dot = name.rfind(".")
    return (name[:dot], name[dot:]) if dot > 0 else (name, "")


def stem_key(name: str) -> str:
    return split_name(name)[0].casefold()


def suffixed(name: str, number: int) -> str:
    stem, tail = split_name(name)
    return f"{stem}-{number}{tail}" if number > 1 else name


def suffix_of(name: str, stored: str) -> int | None:
    """The conflict number under which `name` was stored as `stored`, 1 for none."""
    stem, tail = (re.escape(part) for part in split_name(name))
    match = re.fullmatch(rf"{stem}(?:-([2-9]|[1-9]\d+))?{tail}", stored, re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1) or 1)


def lookup_keys(library_name: str) -> set[str]:
    """The card names a library file may be a copy of: its own, and the one before a -2 suffix."""
    stem, tail = split_name(library_name)
    return {library_name.casefold(), (_SUFFIX.sub("", stem) + tail).casefold()}


def is_day_folder(folder: str, day: str) -> bool:
    return folder.startswith(day) and not folder[len(day):len(day) + 1].isdigit()


def mtime_date(mtime_ms: int, tz: str) -> str:
    local = datetime.fromtimestamp(mtime_ms // 1000, ZoneInfo(tz))
    return local.replace(tzinfo=None).isoformat()


def today_in(tz: str) -> date:
    return datetime.now(ZoneInfo(tz)).date()


def believable(day: date, today: date) -> bool:
    return FIRST_DAY <= day <= today + timedelta(days=1)


@dataclass(frozen=True)
class Facts:
    id: int
    folder: str
    name: str
    mtime_ms: int
    info: MediaInfo | None = None  # a date without a source is the one the ledger recorded
    manual: str | None = None      # "YYYY-MM-DD"


@dataclass(frozen=True)
class Dated:
    captured_at: str
    source: DateSource | None
    held: bool = False

    @property
    def day(self) -> str:
        return self.captured_at[:10]


def _own(f: Facts) -> str | None:
    return f.info.captured_at if f.info else None


def resolve_dates(files: Iterable[Facts], tz: str, today: date) -> dict[int, Dated]:
    files = list(files)
    stills, videos, sidecars = {}, {}, {}
    for f in files:
        key = f.folder, stem_key(f.name)
        ext = extension(f.name)
        if ext in STILL_EXTENSIONS:
            stills.setdefault(key, []).append(f)
        elif ext in VIDEO_EXTENSIONS:
            # a sidecar follows the MP4 when there are several videos of one name
            if key not in videos or ext == ".mp4":
                videos[key] = f
        elif ext == ".xml":
            sidecars[key] = f

    def dated(captured_at: str, source: DateSource | None) -> Dated:
        return Dated(captured_at, source, not believable(date.fromisoformat(captured_at[:10]), today))

    def resolve(f: Facts) -> Dated:
        if f.manual:
            return Dated(f"{f.manual}T00:00:00", DateSource.MANUAL)
        key = f.folder, stem_key(f.name)
        ext = extension(f.name)
        own = _own(f)
        recorded = own is not None and f.info.date_source is None
        if ext in VIDEO_EXTENSIONS and not recorded:
            sidecar = sidecars.get(key)
            if sidecar and _own(sidecar):
                return dated(_own(sidecar), DateSource.SIDECAR)
        if own:
            return dated(own, f.info.date_source)
        if ext in STILL_EXTENSIONS:
            for partner in stills[key]:
                if _own(partner):
                    return dated(_own(partner), partner.info.date_source)
        return dated(mtime_date(f.mtime_ms, tz), DateSource.MTIME)

    result = {f.id: resolve(f) for f in files}
    for key, sidecar in sidecars.items():
        if key in videos:
            result[sidecar.id] = result[videos[key].id]
    return result


def quick_match(mtime_ms: int, row_mtime_ms: int) -> bool:
    return abs(mtime_ms - row_mtime_ms) <= QUICK_MTIME_MS


def match_ledger[Row](rows: Iterable[Row], on_nas: Callable[[Row], bool]) -> tuple[Status, Row] | None:
    """`rows` are the ledger rows of this file, oldest first. A copy that is still there wins."""
    row = None
    for row in rows:
        if on_nas(row):
            return Status.ALREADY, row
    return None if row is None else (Status.REMOVED, row)


def choose_suffix(names: Iterable[str], taken: set[str], preferred: Iterable[int] = ()) -> int:
    """The first number that is free for all of `names`; `taken` holds casefolded names."""
    names = list(names)
    for number in chain(preferred, count(1)):
        if all(suffixed(name, number).casefold() not in taken for name in names):
            return number


@dataclass(frozen=True)
class Wanted:
    id: int
    folder: str
    name: str
    day: str


def assign_names(files: Iterable[Wanted], taken: Callable[[str], set[str]],
                 preferred: dict[tuple[str, str, str], int]) -> dict[int, str]:
    """A name for each file. Partners (same card folder, day and stem) get the same suffix.

    Earlier files get the earlier names. `preferred` is keyed (folder, day, stem_key) and holds
    the suffix of a partner that is already in the library.
    """
    groups, seen = {}, {}
    for f in files:
        same = f.folder, f.day, f.name.casefold()
        seen[same] = seen.get(same, 0) + 1
        groups.setdefault((f.folder, f.day, stem_key(f.name), seen[same]), []).append(f)

    used: dict[str, set[str]] = {}
    names = {}
    for (folder, day, stem, _), members in groups.items():
        if day not in used:
            used[day] = set(taken(day))
        wanted = preferred.get((folder, day, stem))
        number = choose_suffix([f.name for f in members], used[day], [wanted] if wanted else [])
        for f in members:
            names[f.id] = suffixed(f.name, number)
            used[day].add(names[f.id].casefold())
    return names


def profile_warnings(counts: dict[str, int]) -> list[str]:
    return [f"{n} of these files {'was' if n == 1 else 'were'} already imported for {name}."
            for name, n in sorted(counts.items())]
