"""`macos-harness photos`: what the Photos library's own database says was
taken when and of whom, and copies of it as files, with no Photos window.

Photos has no way to ask for "December 29 to 30 with Dad" from a script, and an
AppleScript that walks 15,000 items takes minutes; its database answers at once.
Reading never changes the library.
"""

from __future__ import annotations

import plistlib
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from .data import AppData
from .errors import ErrorCode, MacOSError

LIBRARY = Path("~/Pictures/Photos Library.photoslibrary")
# Core Data counts seconds from 2001.
_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)
_LISTED = """
select a.ZUUID uuid, a.ZDIRECTORY folder, a.ZFILENAME file, a.ZDATECREATED taken, a.ZKIND kind,
  coalesce(a.ZADJUSTMENTSSTATE, 0) edited, x.ZORIGINALFILENAME name,
  (select count(*) from ZDETECTEDFACE f where f.ZASSETFORFACE = a.Z_PK) faces,
  (select group_concat(distinct coalesce(nullif(p.ZFULLNAME, ''), p.ZDISPLAYNAME)) from ZDETECTEDFACE f
     join ZPERSON p on p.Z_PK = f.ZPERSONFORFACE where f.ZASSETFORFACE = a.Z_PK) people
from ZASSET a left join ZADDITIONALASSETATTRIBUTES x on x.ZASSET = a.Z_PK
where a.ZTRASHEDSTATE = 0 and a.ZHIDDEN = 0 and a.ZVISIBILITYSTATE = 0
  and a.ZDATECREATED >= ? and a.ZDATECREATED < ?
order by a.ZDATECREATED, x.ZORIGINALFILENAME
"""


@dataclass(frozen=True, slots=True)
class Photo:
    """One picture or video. ``original`` is its file in the library, None
    while iCloud alone holds it; ``preview`` is the small picture every one has.
    ``people`` are the faces Photos knows by name, of ``faces`` it found: none
    found can also mean Photos has not looked yet."""

    name: str
    uuid: str
    taken: datetime
    video: bool
    edited: bool
    people: tuple[str, ...]
    faces: int
    original: Path | None
    preview: Path | None

    def __str__(self) -> str:
        known = f", {', '.join(self.people)}" if self.people else ""
        return (
            f"{self.name}  {self.taken:%Y-%m-%d %H:%M:%S}  {'video' if self.video else 'photo'}"
            f"{', edited' if self.edited else ''}{'' if self.original else ', in iCloud only'}"
            f", {self.faces} face{'' if self.faces == 1 else 's'}{known}"
        )


def _moment(day: str, *, end: bool) -> float:
    """``day``, a local date or time in ISO form, as the library counts it; a
    bare date is its start, or with ``end`` the start of the next one."""
    try:
        when = (
            datetime.combine(date.fromisoformat(day) + timedelta(days=end), time())
            if len(day) == len("2026-12-31") else datetime.fromisoformat(day)
        )
    except ValueError:
        raise MacOSError(
            f"{day!r} is not a date such as 2026-12-31 or 2026-12-31T14:30", code=ErrorCode.BAD_REQUEST
        ) from None
    return (when.astimezone() - _EPOCH).total_seconds()


class Photos:
    """The Photos library at ``library``."""

    def __init__(self, library: str | Path = LIBRARY) -> None:
        self.library = Path(library).expanduser()

    def last_sync(self) -> datetime | None:
        """When this Mac last took changes from iCloud; what was shot since is not here yet."""
        try:
            with (self.library / "resources/cpl/cloudsync.noindex/syncstatus.plist").open("rb") as handle:
                synced = plistlib.load(handle).get("lastSyncDate")
        except FileNotFoundError:
            return None
        return synced.replace(tzinfo=UTC).astimezone() if isinstance(synced, datetime) else None

    def find(
        self, *, since: str | None = None, until: str | None = None, person: str | None = None,
        names: Sequence[str] = (),
    ) -> list[Photo]:
        """What was taken from ``since`` through ``until``, oldest first,
        without what is hidden or in Recently Deleted. ``person`` keeps those
        with a face Photos knows by that name, and ``names`` those named so,
        with or without the extension."""
        rows = AppData().query_sqlite(
            self.library / "database/Photos.sqlite", _LISTED,
            (_moment(since, end=False) if since else -1e12, _moment(until, end=True) if until else 1e12),
        )
        found = [self._photo(row) for row in rows]
        if person is not None:
            found = [photo for photo in found if person.casefold() in (name.casefold() for name in photo.people)]
        if names:
            wanted = {name.casefold() for name in names}
            found = [
                photo for photo in found if {photo.name.casefold(), Path(photo.name).stem.casefold()} & wanted
            ]
            held = {part for photo in found for part in (photo.name.casefold(), Path(photo.name).stem.casefold())}
            if missing := sorted(wanted - held):
                raise MacOSError(
                    f"No photo of those dates is named {', '.join(missing)}", code=ErrorCode.BAD_REQUEST
                )
        return found

    def _photo(self, row: dict[str, object]) -> Photo:
        uuid, folder, file = str(row["uuid"]), str(row["folder"]), str(row["file"])
        original = self.library / "originals" / folder / file
        preview = self.library / "resources/derivatives/masters" / uuid[0] / f"{uuid}_4_5005_c.jpeg"
        return Photo(
            name=str(row["name"] or file), uuid=uuid,
            taken=(_EPOCH + timedelta(seconds=float(str(row["taken"])))).astimezone(),
            video=row["kind"] == 1, edited=row["edited"] != 0,
            people=tuple(str(row["people"]).split(",")) if row["people"] else (), faces=int(str(row["faces"])),
            original=original if original.is_file() else None, preview=preview if preview.is_file() else None,
        )

    def export(self, photos: Sequence[Photo], to: str | Path, *, jpeg: bool = False) -> list[Path]:
        """Copy ``photos`` into the folder ``to``, in their order, and return
        the files. One that iCloud alone holds, or that was edited, comes
        through Photos, which downloads it or draws the edit. ``jpeg`` turns
        HEIC into JPEG, which every app shows."""
        folder = Path(to).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        out: list[Path] = []
        for photo in photos:
            with tempfile.TemporaryDirectory(prefix="macos-harness-photo-") as work:
                file = self._drawn(photo, Path(work)) if photo.edited or photo.original is None else photo.original
                suffix = ".jpg" if jpeg and file.suffix.lower() in (".heic", ".heif") else file.suffix.lower()
                target = folder / f"{Path(photo.name).stem}{suffix}"
                if target in out:
                    # Two cameras can both have named one IMG_0001.
                    target = target.with_stem(f"{target.stem}-{photo.uuid[:8]}")
                if suffix == file.suffix.lower():
                    shutil.copyfile(file, target)
                else:
                    subprocess.run(
                        ["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "92", str(file), "--out", str(target)],
                        check=True, capture_output=True,
                    )
            out.append(target)
        return out

    @staticmethod
    def _drawn(photo: Photo, work: Path) -> Path:
        """``photo`` as Photos exports it into ``work``: an edited one with its edits."""
        ran = subprocess.run(
            ["/usr/bin/osascript", "-e", (
                "with timeout of 600 seconds\n"
                f'tell application "Photos" to export {{media item id "{photo.uuid}/L0/001"}} '
                f'to (POSIX file "{work}" as alias) {"with" if not photo.edited else "without"} using originals\n'
                "end timeout"
            )],
            capture_output=True, text=True, check=False,
        )
        files = [file for file in work.iterdir() if photo.video or file.suffix.lower() != ".mov"]
        if ran.returncode or not files:
            raise MacOSError(
                f"Photos did not export {photo.name}: {ran.stderr.strip() or 'it wrote no file'}",
                details={"uuid": photo.uuid},
            )
        return files[0]


def sheets(photos: Sequence[Photo], to: Path) -> list[Path]:
    """Pictures of ``photos``' previews, eight to a sheet and each with its
    name, as ``to`` and numbered files beside it: what tells who is in them."""
    from .tour import grid

    pictures = [(photo.name, photo.preview) for photo in photos if photo.preview is not None]
    return [
        grid(pictures[start:start + 8], to if not start else to.with_stem(f"{to.stem}-{start // 8 + 1}"), columns=4)
        for start in range(0, len(pictures), 8)
    ]
