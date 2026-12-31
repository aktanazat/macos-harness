from __future__ import annotations

import plistlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
import Quartz

from macos_harness.capture import write_png
from macos_harness.errors import MacOSError
from macos_harness.photos import Photos, sheets

_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """A Photos library as macOS 27 lays it out: Ann is a face it knows by
    name, IMG_2 is hidden, IMG_3 deleted, and iCloud alone holds IMG_5."""
    root = tmp_path / "Photos Library.photoslibrary"
    for folder in ("database", "originals/A", "resources/derivatives/masters/A", "resources/cpl/cloudsync.noindex"):
        (root / folder).mkdir(parents=True)
    with (root / "resources/cpl/cloudsync.noindex/syncstatus.plist").open("wb") as handle:
        plistlib.dump({"lastSyncDate": datetime(2026, 12, 30, 21, 58, 45)}, handle)  # noqa: DTZ001
    store = sqlite3.connect(root / "database/Photos.sqlite")
    store.executescript("""
        create table ZASSET(Z_PK integer primary key, ZUUID, ZDIRECTORY, ZFILENAME, ZDATECREATED, ZKIND,
          ZADJUSTMENTSSTATE, ZTRASHEDSTATE, ZHIDDEN, ZVISIBILITYSTATE);
        create table ZADDITIONALASSETATTRIBUTES(ZASSET, ZORIGINALFILENAME);
        create table ZPERSON(Z_PK integer primary key, ZFULLNAME, ZDISPLAYNAME);
        create table ZDETECTEDFACE(ZASSETFORFACE, ZPERSONFORFACE);
        insert into ZPERSON values (1, 'Ann', 'Ann');
        insert into ZDETECTEDFACE values (4, 1), (4, null);
    """)
    taken = ["2026-12-28T23:59:59", "2026-12-29T00:00:00", "2026-12-29T09:00:00", "2026-12-29T23:59:59", "2026-12-30T08:00:00"]
    for number, when in enumerate(taken, start=1):
        seconds = (datetime.fromisoformat(when).astimezone() - _EPOCH).total_seconds()
        store.execute(
            "insert into ZASSET values (?, ?, 'A', ?, ?, 0, 0, ?, ?, 0)",
            (number, f"A-{number}", f"A-{number}.png", seconds, int(number == 3), int(number == 2)),
        )
        store.execute("insert into ZADDITIONALASSETATTRIBUTES values (?, ?)", (number, f"IMG_{number}.PNG"))
        if number != 5:
            _draw(root / f"originals/A/A-{number}.png")
        _draw(root / f"resources/derivatives/masters/A/A-{number}_4_5005_c.jpeg")
    store.commit()
    store.close()
    return root


def _draw(path: Path) -> None:
    context = Quartz.CGBitmapContextCreate(
        None, 30, 40, 8, 120, Quartz.CGColorSpaceCreateDeviceRGB(), Quartz.kCGImageAlphaPremultipliedLast,
    )
    write_png(Quartz.CGBitmapContextCreateImage(context), path)


@pytest.mark.parametrize(("asked", "names"), [
    pytest.param({"since": "2026-12-29", "until": "2026-12-29"}, ["IMG_4.PNG"], id="a whole local day, not hidden or deleted"),
    pytest.param({"until": "2026-12-28"}, ["IMG_1.PNG"], id="through its last second"),
    pytest.param({"since": "2026-12-29T23:59:59"}, ["IMG_4.PNG", "IMG_5.PNG"], id="from a time"),
    pytest.param({"person": "ann"}, ["IMG_4.PNG"], id="with a person"),
    pytest.param({"names": ["img_1", "IMG_5.PNG"]}, ["IMG_1.PNG", "IMG_5.PNG"], id="by name, with or without the extension"),
])
def test_photos_are_found_by_when_who_and_name(library: Path, asked: dict, names: list[str]) -> None:
    assert [photo.name for photo in Photos(library).find(**asked)] == names


def test_a_photo_says_who_is_in_it_and_whether_this_mac_holds_it(library: Path) -> None:
    ann, cloud = Photos(library).find(since="2026-12-29")

    assert (ann.people, ann.faces, ann.original is not None) == (("Ann",), 2, True)
    assert str(cloud) == "IMG_5.PNG  2026-12-30 08:00:00  photo, in iCloud only, 0 faces"
    assert Photos(library).last_sync() == datetime(2026, 12, 30, 21, 58, 45, tzinfo=UTC)


def test_a_name_no_photo_of_those_dates_has_is_an_error(library: Path) -> None:
    """Sending a set with one silently missing would look complete."""
    with pytest.raises(MacOSError, match="img_9"):
        Photos(library).find(names=["IMG_1", "IMG_9"])


def test_an_export_copies_the_originals_in_order_and_keeps_two_of_one_name_apart(library: Path, tmp_path: Path) -> None:
    one, four = Photos(library).find(until="2026-12-29")

    files = Photos(library).export([four, one, four], tmp_path / "out")

    assert [file.name for file in files] == ["IMG_4.png", "IMG_1.png", "IMG_4-A-4.png"]
    assert all(file.read_bytes() == one.original.read_bytes() for file in files)


def test_sheets_show_eight_photos_each(library: Path, tmp_path: Path) -> None:
    photo = Photos(library).find(until="2026-12-28")[0]

    drawn = sheets([photo] * 9, tmp_path / "sheet.png")

    assert [path.name for path in drawn] == ["sheet.png", "sheet-2.png"]
    assert all(path.stat().st_size for path in drawn)
