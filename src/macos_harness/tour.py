"""A look at many of an app's screens in one call, against the build before.

`Tour.run` goes to each screen (`maps.Guide.go`), pictures it, whole when it
scrolls, and keeps the pictures and the words. Against the newest tour of another
build it then says which screens changed and where, and shows only those, old
beside new. What moves by itself, as a clock does, is left out and named.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import Quartz

from . import capture
from ._paths import config_dir
from .errors import ErrorCode, MacOSError
from .maps import Guide, Look, said
from .receipts import JSONValue
from .routes import _area, _loosened
from .state import DATA_ROLES, AppState

if TYPE_CHECKING:
    from .macos import MacOS

# Two pictures are compared in squares this many pixels a side.
_CELL = 8
# How far, of 255, a color may stray before its pixel differs. Two pictures of
# one still screen are equal to the bit; a shade a person can tell is not under this.
_SHADE = 2
# A screen is still once two pictures this far apart are the same, and what goes
# on moving after the longest wait moves by itself.
_BETWEEN = 0.15
_SETTLES = 3.0
# Pages of a scrolling screen overlap by this much of what shows, so nothing falls between.
_OVERLAP = 0.1
# How wide the edge a scroll bar shows on is.
_BAR = 16.0
# The shortest a scroll bar's knob gets; a shorter change there is something else.
_BAR_LEAST = 24.0
_SHEET_WIDTH = 1500
_SHEET_HEIGHT = 2000

Box = tuple[int, int, int, int]
Cells = frozenset[tuple[int, int]]


@dataclass(frozen=True)
class Picture:
    """A decoded picture: four bytes a pixel, rows from the top."""

    width: int
    height: int
    pixels: bytes

    @classmethod
    def of(cls, image: object) -> Picture:
        """Any picture drawn in one color space, so that two compare."""
        width, height = int(Quartz.CGImageGetWidth(image)), int(Quartz.CGImageGetHeight(image))
        pixels = bytearray(width * height * 4)
        context = Quartz.CGBitmapContextCreate(
            pixels, width, height, 8, width * 4, Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB),
            Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little,
        )
        Quartz.CGContextDrawImage(context, Quartz.CGRectMake(0, 0, width, height), image)
        return cls(width, height, bytes(pixels))


def load(path: Path) -> object:
    source = Quartz.CGImageSourceCreateWithURL(Quartz.CFURLCreateFromFileSystemRepresentation(None, str(path).encode(), len(str(path).encode()), False), None)
    image = None if source is None else Quartz.CGImageSourceCreateImageAtIndex(source, 0, None)
    if image is None:
        raise MacOSError(f"{path} does not open as a picture", code=ErrorCode.UNSUPPORTED_OP)
    return image


def differing(one: Picture, other: Picture) -> Cells:
    """The squares in which two pictures of one size differ by a visible shade."""
    row_bytes, cell_bytes = one.width * 4, _CELL * 4
    found: set[tuple[int, int]] = set()
    for y in range(one.height):
        start = y * row_bytes
        old, new = one.pixels[start:start + row_bytes], other.pixels[start:start + row_bytes]
        if old == new:
            continue
        for x in range(0, row_bytes, cell_bytes):
            square = x // cell_bytes, y // _CELL
            if square in found:
                continue
            was, now = old[x:x + cell_bytes], new[x:x + cell_bytes]
            if was != now and any(abs(a - b) > _SHADE for a, b in zip(was, now, strict=True)):
                found.add(square)
    return frozenset(found)


def boxes(cells: Cells) -> list[Box]:
    """Pixel boxes (left, top, right, bottom) around ``cells``, one for each
    group within three squares of each other, the topmost first."""
    left = set(cells)
    out = []
    while left:
        group, edge = set(), [left.pop()]
        while edge:
            x, y = edge.pop()
            group.add((x, y))
            near = {(x + dx, y + dy) for dx in range(-3, 4) for dy in range(-3, 4)} & left
            left -= near
            edge.extend(near)
        xs, ys = [x for x, _ in group], [y for _, y in group]
        out.append((min(xs) * _CELL, min(ys) * _CELL, (max(xs) + 1) * _CELL, (max(ys) + 1) * _CELL))
    return sorted(out, key=lambda box: (box[1], box[0]))


# How apps write how long ago: "now", "just now", "3m", "12 min".
_AGO = re.compile(r"\b(?:just )?now\b|#\s?(?:[mµ]?s|secs?|mins?|minutes?|m|hrs?|hours?|h|days?|d|weeks?|w)\b(?: ago)?")


def freed(text: str) -> str:
    """``text`` with its numbers, dates and times ago freed."""
    return _AGO.sub("#", _loosened(text))


def words(look: Look) -> list[tuple[int, str]]:
    """What a screen says: each control and text that says something, by its
    place in the walk, scrolled out of view or not."""
    lines = []
    for at, node in enumerate(look.nodes):
        role = str(node.get("role") or "").removeprefix("AX")
        if role in ("ScrollBar", "ValueIndicator") or (at == 0 or node.get("subrole") in (
            "AXIncrementArrow", "AXDecrementArrow", "AXIncrementPage", "AXDecrementPage",
        )):
            continue
        value = node.get("value")
        if isinstance(value, str) and value.startswith("<AXUIElement"):
            value = None
        parts = [str(part) for part in (look.label(at), value if isinstance(value, (str, bool, int)) else "") if part not in ("", None)]
        parts += ["off"] if node.get("enabled") is False else []
        parts += [f"placeholder {node['placeholder']}"] if node.get("placeholder") else []
        if parts:
            lines.append((at, f"{role[:1].lower()}{role[1:]} {' = '.join(dict.fromkeys(parts))}"))
    return lines


def reworded(old: Sequence[str], new: Sequence[str]) -> list[str]:
    was, now = Counter(map(freed, old)), Counter(map(freed, new))
    return [f"- {line}" for line in (was - now).elements()] + [f"+ {line}" for line in (now - was).elements()]


@dataclass
class Shot:
    """One screen in one look, as a tour kept it."""

    name: str
    look: str
    pages: list[str] = field(default_factory=list)
    # Pixels for each point of the window, to say where a change is.
    scale: float = 1.0
    # Per page, the squares that went on changing by themselves.
    moving: list[list[list[int]]] = field(default_factory=list)
    # Per page, what is where: a box in pixels and what it says.
    says: list[list[list[int | str]]] = field(default_factory=list)
    # Whether it ends in rows of data that were left out between its first and last page.
    skipped: bool = False
    # Per page, where a scroll bar fades out after the scroll to it; empty when it was not scrolled.
    bars: list[list[int]] = field(default_factory=list)
    words: list[str] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return said(self.name), self.look

    def called(self) -> str:
        return f"{self.name} ({self.look})" if self.look else self.name


@dataclass
class Change:
    shot: Shot
    # Per page: the old picture, the new one, where they differ, and what is there.
    pages: list[tuple[Path, Path, list[tuple[Box, str]]]]
    reworded: list[str]
    notes: list[str] = field(default_factory=list)
    # Pages the earlier tour has none of.
    added: list[Path] = field(default_factory=list)
    # Where a count or a time is all that differs.
    counts: list[str] = field(default_factory=list)
    # What moved, was resized or changed color, in points.
    measured: list[str] = field(default_factory=list)


def compared(old: Shot, new: Shot, before: Path, after: Path) -> Change | None:
    """What changed in one screen between two tours, None when nothing did."""
    change = Change(new, [], reworded(old.words, new.words))
    if len(old.pages) != len(new.pages):
        change.notes.append(f"{len(old.pages)} pages long before, {len(new.pages)} now")
        change.added = [after / name for name in new.pages[len(old.pages):]]
    for index, (was, now) in enumerate(zip(old.pages, new.pages, strict=False)):
        one, other = Picture.of(load(before / was)), Picture.of(load(after / now))
        if (one.width, one.height) != (other.width, other.height):
            change.notes.append(f"{now}: {one.width}x{one.height} pixels before, {other.width}x{other.height} now, so not compared by pixel")
            change.added.append(after / now)
            continue
        # What moved in the earlier tour and holds still now has changed.
        still = {(x, y) for x, y in new.moving[index]}
        places = []
        for box in boxes(frozenset(differing(one, other) - still)):
            if any(bar and _covers(bar, box) and box[3] - box[1] >= _BAR_LEAST * new.scale for bar in (old.bars[index], new.bars[index])):
                continue
            was_said, now_said = _said_at(old.says[index], box), _said_at(new.says[index], box)
            small = box[2] - box[0] <= 60 * new.scale and box[3] - box[1] <= 24 * new.scale
            if small and was_said and now_said and was_said != now_said and freed(was_said) == freed(now_said):
                change.counts.append(now_said)
            else:
                places.append((box, now_said or was_said))
        if places:
            change.pages.append((before / was, after / now, places))
            change.measured += [each for each in measured(old, new, index, one, other, [box for box, _ in places]) if each not in change.measured]
    return change if change.pages or change.reworded or change.notes or change.counts else None


def measured(old: Shot, new: Shot, page: int, one: Picture, other: Picture, places: Sequence[Box]) -> list[str]:
    """What the controls and texts of one page say of its changes: which moved
    or were resized, by their frames, and which are drawn in other colors."""
    was: dict[str, list[Sequence[int]]] = {}
    now: dict[str, list[Sequence[int]]] = {}
    for held, says in ((was, old.says[page]), (now, new.says[page])):
        for *box, line in says:
            held.setdefault(freed(str(line)), []).append(box)
    shifts: dict[str, list[str]] = {}
    colors = []
    for line, [new_box, *others] in now.items():
        [old_box, *also] = was.get(line, [()])
        if others or also or not old_box:
            # Two of one name cannot be told apart.
            continue
        moved = [round((b - a) / new.scale, 1) for a, b in zip(old_box, new_box, strict=True)]
        said_of = []
        if moved[0] or moved[1]:
            said_of.append("moved " + " and ".join(
                f"{abs(by):g} {far if by > 0 else near}" for by, far, near in ((moved[0], "right", "left"), (moved[1], "down", "up")) if by
            ))
        for grown, larger, smaller in ((moved[2] - moved[0], "wider", "narrower"), (moved[3] - moved[1], "taller", "shorter")):
            if round(grown, 1):
                said_of.append(f"{abs(grown):g} {larger if grown > 0 else smaller}")
        if said_of:
            shifts.setdefault(", ".join(said_of), []).append(line)
        if any(box[0] < new_box[2] and new_box[0] < box[2] and box[1] < new_box[3] and new_box[1] < box[3] for box in places):
            drawn = [
                f"{part} {a} to {b}" for part, a, b in zip(("background", "text"), _colors(one, old_box), _colors(other, new_box), strict=True) if a != b
            ]
            if drawn:
                colors.append(f"{line}: {', '.join(drawn)}")
    return [f"{shift}: {', '.join(lines)}" for shift, lines in shifts.items()] + colors


def _colors(picture: Picture, box: Sequence[int]) -> tuple[str, str]:
    """The color most of ``box`` has, and the one in it farthest from that."""
    left, top, right, bottom = max(0, box[0]), max(0, box[1]), min(picture.width, box[2]), min(picture.height, box[3])
    seen: Counter[bytes] = Counter()
    for y in range(top, bottom):
        row = picture.pixels[(y * picture.width + left) * 4:(y * picture.width + right) * 4]
        seen.update(row[at:at + 4] for at in range(0, len(row), 4))
    if not seen:
        return "", ""
    ground = seen.most_common(1)[0][0]
    ink = max(seen, key=lambda pixel: sum(abs(a - b) for a, b in zip(pixel[:3], ground[:3], strict=True)))
    # Stored blue first.
    return tuple(f"#{pixel[2]:02X}{pixel[1]:02X}{pixel[0]:02X}" for pixel in (ground, ink))


def _covers(outer: Sequence[int], box: Sequence[int]) -> bool:
    return outer[0] <= box[0] and outer[1] <= box[1] and box[2] <= outer[2] and box[3] <= outer[3]


def _said_at(says: Sequence[Sequence[int | str]], box: Box) -> str:
    """What the smallest control or text around the middle of ``box`` says."""
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    around = [each for each in says if each[0] <= x < each[2] and each[1] <= y < each[3]]
    if not around:
        return ""
    return str(min(around, key=lambda each: (each[2] - each[0]) * (each[3] - each[1]))[4])


def together(changes: Sequence[Change]) -> list[tuple[Change, Path, Path, Box, str, list[str]]]:
    """Take what changed alike in the same place of three screens or more, as in
    a sidebar, out of ``changes``: each such place once, with its screens."""
    same: dict[tuple[str, Box], list[tuple[Change, Path, Path, str]]] = {}
    for change in changes:
        for was, now, places in change.pages:
            for box, says in places:
                same.setdefault((change.shot.look, box), []).append((change, was, now, says))
    out = []
    for (_, box), held in same.items():
        if len({change.shot.key for change, *_ in held}) < 3:
            continue
        first = held[0]
        look = [_cut(first[1], box), _cut(first[2], box)]
        alike = [each for each in held if [_cut(each[1], box), _cut(each[2], box)] == look]
        if len({change.shot.key for change, *_ in alike}) < 3:
            continue
        out.append((first[0], first[1], first[2], box, first[3], list(dict.fromkeys(each[0].shot.called() for each in alike))))
        for change, was, now, _says in alike:
            change.pages = [
                (each_was, each_now, kept_places) for each_was, each_now, places in change.pages
                if (kept_places := [each for each in places if (each_was, each_now, each[0]) != (was, now, box)])
            ]
    return out


def _cut(path: Path, box: Box) -> bytes:
    part = Quartz.CGImageCreateWithImageInRect(load(path), Quartz.CGRectMake(box[0], box[1], box[2] - box[0], box[3] - box[1]))
    return Picture.of(part).pixels


# --- the sheet an agent sees --------------------------------------------


def sheets(tiles: Sequence[tuple[str, Path | None, Path, Sequence[Box]]], folder: Path) -> list[Path]:
    """Pictures of every changed place, the old beside the new, at a size that
    still reads; as many sheets as that takes. A tile is a name, the old and
    new picture, and the places in them; with no old one, the new one whole."""
    cut: list[tuple[str, object, object, Box]] = []
    for name, was, now, places in tiles:
        one, other = None if was is None else load(was), load(now)
        if one is None:
            cut.append((name, None, other, (0, 0, int(Quartz.CGImageGetWidth(other)), int(Quartz.CGImageGetHeight(other)))))
            continue
        width, height = int(Quartz.CGImageGetWidth(other)), int(Quartz.CGImageGetHeight(other))
        for left, top, right, bottom in _gathered(places, width):
            # Room around it, and enough of its line to tell where it is.
            across, down = max(24, (480 - (right - left)) // 2), max(24, (120 - (bottom - top)) // 2)
            box = (max(0, left - across), max(0, top - down), min(width, right + across), min(height, bottom + down))
            cut.append((name, one, other, box))
    out: list[Path] = []
    half = (_SHEET_WIDTH - 30) // 2
    row: list[tuple[str, object, object, Box, float]] = []
    used = 0.0

    def finish() -> None:
        path = folder / f"changes-{len(out) + 1}.png"
        _draw(row, int(used), half, path)
        out.append(path)

    for name, one, other, box in cut:
        scale = min(1.0, half / (box[2] - box[0]), (_SHEET_HEIGHT - 60) / (box[3] - box[1]))
        tall = (box[3] - box[1]) * scale + 40
        if row and used + tall > _SHEET_HEIGHT:
            finish()
            row, used = [], 0.0
        row.append((name, one, other, box, scale))
        used += tall
    if row:
        finish()
    return out


def compare(first: Path, second: Path, folder: Path) -> tuple[list[Box] | None, list[Path]]:
    """Where two pictures differ, as boxes in pixels, and sheets showing each
    place in both; None and both side by side when they are not of one size."""
    one, other = Picture.of(load(first)), Picture.of(load(second))
    if (one.width, one.height) != (other.width, other.height):
        return None, overview([(f"{one.width}x{one.height}", first), (f"{other.width}x{other.height}", second)], folder)
    places = boxes(differing(one, other))
    return places, sheets([("compared", first, second, places)], folder) if places else []


def _gathered(places: Sequence[Box], width: int) -> list[Box]:
    """``places`` joined where showing them apart would repeat most of a picture."""
    out: list[Box] = []
    for box in places:
        for at, held in enumerate(out):
            joined = (min(held[0], box[0]), min(held[1], box[1]), max(held[2], box[2]), max(held[3], box[3]))
            if box[1] <= held[3] + 80 and joined[2] - joined[0] <= max(700, width // 2):
                out[at] = joined
                break
        else:
            out.append(box)
    return out


def _draw(rows: Sequence[tuple[str, object, object, Box, float]], height: int, half: int, path: Path) -> None:
    context = _canvas(height)
    top = float(height)
    for name, one, other, (left, upper, right, lower), scale in rows:
        _write(context, f"{name}: {'before' if one is not None else 'not in the earlier tour'}", 10, top - 22)
        _write(context, "now", half + 20, top - 22)
        wide, tall = (right - left) * scale, (lower - upper) * scale
        for at, image in ((10, one), (half + 20, other)):
            if image is None:
                continue
            part = Quartz.CGImageCreateWithImageInRect(image, Quartz.CGRectMake(left, upper, right - left, lower - upper))
            if part is not None:
                Quartz.CGContextDrawImage(context, Quartz.CGRectMake(at, top - 32 - tall, wide, tall), part)
        top -= tall + 40
    capture.write_png(Quartz.CGBitmapContextCreateImage(context), path)


def _write(context: object, text: str, x: float, y: float) -> None:
    import CoreText

    font = CoreText.CTFontCreateWithName("Helvetica-Bold", 16, None)
    white = Quartz.CGColorCreateGenericRGB(1, 1, 1, 1)
    line = CoreText.CTLineCreateWithAttributedString(Quartz.CFAttributedStringCreate(None, text, {
        CoreText.kCTFontAttributeName: font, CoreText.kCTForegroundColorAttributeName: white,
    }))
    Quartz.CGContextSetTextPosition(context, x, y)
    CoreText.CTLineDraw(line, context)


def overview(pictures: Sequence[tuple[str, Path]], folder: Path) -> list[Path]:
    """Sheets of whole windows, named, two by two so that their words read."""
    return [
        grid(pictures[start:start + 4], folder / f"screens-{start // 4 + 1}.png", columns=2)
        for start in range(0, len(pictures), 4)
    ]


def grid(pictures: Sequence[tuple[str, Path]], path: Path, *, columns: int) -> Path:
    """One sheet of ``pictures`` in rows of ``columns``, each under its name, at ``path``."""
    wide = (_SHEET_WIDTH - 10 * (columns + 1)) // columns
    cells = [(name, load(picture)) for name, picture in pictures]
    rows = [cells[index:index + columns] for index in range(0, len(cells), columns)]
    tall = [max(_height(image, wide) for _, image in row) + 40 for row in rows]
    context = _canvas(sum(tall))
    top = float(sum(tall))
    for row, height in zip(rows, tall, strict=True):
        for at, (name, image) in enumerate(row):
            left = 10 + at * (wide + 10)
            _write(context, name, left, top - 22)
            Quartz.CGContextDrawImage(context, Quartz.CGRectMake(left, top - 32 - _height(image, wide), wide, _height(image, wide)), image)
        top -= height
    capture.write_png(Quartz.CGBitmapContextCreateImage(context), path)
    return path


def _height(image: object, wide: int) -> int:
    return round(Quartz.CGImageGetHeight(image) * wide / Quartz.CGImageGetWidth(image))


def _canvas(height: int) -> object:
    context = Quartz.CGBitmapContextCreate(
        None, _SHEET_WIDTH, height, 8, 0, Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB),
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little,
    )
    Quartz.CGContextSetInterpolationQuality(context, Quartz.kCGInterpolationHigh)
    Quartz.CGContextSetRGBFillColor(context, 0.5, 0.5, 0.5, 1)
    Quartz.CGContextFillRect(context, Quartz.CGRectMake(0, 0, _SHEET_WIDTH, height))
    return context


# --- files ----------------------------------------------------------------


def _parts(mac: MacOS, path: str) -> list[Path]:
    """The files that differ between two builds of the bundle at ``path``: its
    program, and the seal over its resources, or without one the resources."""
    inside = Path(path) / "Contents"
    program = inside / "MacOS" / str(mac._bundle_info(path).get("CFBundleExecutable"))
    seal = inside / "_CodeSignature/CodeResources"
    return [program, seal] if seal.exists() else [program, *sorted(each for each in inside.rglob("*") if each.is_file() and each != program)]


def build_of(mac: MacOS, path: str) -> dict[str, JSONValue]:
    """What tells one build of the bundle at ``path`` from another: test builds
    often keep one version number, so what is in it decides."""
    digest = hashlib.blake2b(digest_size=8)
    for part in _parts(mac, path):
        with part.open("rb") as handle:
            digest.update(str(part.relative_to(path)).encode() + hashlib.file_digest(handle, "blake2b").digest())
    version, build = mac._bundle_version(path)
    return {"version": version, "build": build, "program": digest.hexdigest()}


_SCHEMA = 1


@dataclass(frozen=True)
class Kept:
    """A finished tour on disk."""

    folder: Path
    about: Mapping[str, JSONValue]
    shots: Mapping[tuple[str, str], Shot]

    @property
    def build(self) -> tuple[str, str]:
        """Which copy of the app, and which build of it."""
        return str(self.about["bundle"]), str(self.about["build"]["program"])


def kept(family: str) -> list[Kept]:
    """Every tour of an app that finished and that this harness reads, the newest first."""
    found = []
    for path in (config_dir() / "tours" / family).glob("*/tour.json"):
        try:
            about = json.loads(path.read_text())
            if about["schema"] == _SCHEMA:
                found.append(Kept(path.parent, about, {shot.key: shot for shot in (Shot(**each) for each in about["shots"])}))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda each: float(each.about["stamp"]), reverse=True)


def baseline(family: str, bundle: str, program: str) -> list[Kept]:
    """The tours of the build toured last before this one, the newest first: of
    this very copy's name when there is one, since test copies of other
    branches run beside it under names of their own."""
    others = [each for each in kept(family) if each.build[1] != program]
    last = next((each for each in others if each.build[0] == bundle), others[0] if others else None)
    return [] if last is None else [each for each in others if each.build == last.build]


def tidy(family: str, bundle: str, using: Sequence[Path]) -> None:
    """Drop the tours no later one can be compared with: those of a build whose
    every screen a newer tour of it has, those of ``bundle``'s builds before
    the newest two, and those of test copies whose app is gone."""
    covered: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for each in kept(family):
        seen = covered.setdefault(each.build, set())
        builds = [build for build in covered if build[0] == bundle]
        old = each.shots.keys() <= seen or (
            each.build not in builds[:2] if each.build[0] == bundle else not Path(str(each.about["path"])).exists()
        )
        seen.update(each.shots)
        if old and each.folder not in using:
            shutil.rmtree(each.folder, ignore_errors=True)


@contextlib.contextmanager
def alone(guide: Guide) -> Iterator[None]:
    """Hold the app for one tour: two at once would each scroll and leave the
    screens the other is picturing."""
    root = config_dir() / "tours" / guide.family
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = os.open(root / f".{guide.bundle}.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MacOSError(
                f"Another agent is touring {guide.app_name} now. Nothing was sent; try again when it is done",
                code=ErrorCode.UNSUPPORTED_OP,
            ) from None
        yield
    finally:
        os.close(lock)


# --- the tour -----------------------------------------------------------


@dataclass
class Tour:
    guide: Guide
    folder: Path
    shots: list[Shot] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)

    @classmethod
    def begin(cls, guide: Guide) -> Tour:
        root = config_dir() / "tours" / guide.family
        # `alone` holds this copy of the app, so a folder of its that never finished was cut short.
        for left in root.iterdir():
            if re.fullmatch(re.escape(guide.bundle) + r"-\d{8}-\d{6}-.+", left.name) and not (left / "tour.json").exists():
                shutil.rmtree(left, ignore_errors=True)
        return cls(guide, Path(tempfile.mkdtemp(prefix=f"{guide.bundle}-{time.strftime('%Y%m%d-%H%M%S')}-", dir=root)))

    def go_round(self, wanted: Sequence[str], looks: Sequence[str], arguments: Mapping[str, Sequence[str]]) -> None:
        """Visit ``wanted`` in each of ``looks``, and leave the app as it starts by itself."""
        mac = self.guide.mac
        started = False
        try:
            for look in looks:
                order = list(wanted)
                if look:
                    started = True
                    self.guide = _started(mac, self.guide, arguments[look])
                    # The app fills its first screen while it starts, so that one is gone to now and pictured last.
                    with contextlib.suppress(MacOSError):
                        self.guide.go(order[0])
                    order = [*order[1:], order[0]]
                for name in order:
                    try:
                        self.visit(name, look)
                    except MacOSError as exc:
                        self.missed.append(f"{name}{f' ({look})' if look else ''}: {exc}")
            if started:
                self.guide = _started(mac, self.guide, ())
        except BaseException:
            if started:
                # What stopped the tour is what to tell, whatever else fails.
                with contextlib.suppress(MacOSError):
                    _started(mac, self.guide, ())
            raise

    def visit(self, name: str, look: str) -> None:
        """Go to one screen and keep it, or say why not."""
        arrival = self.guide.go(name)
        if not arrival.ok or arrival.window_id is None:
            self.missed.append(f"{name}{f' ({look})' if look else ''}: {arrival.why or 'no window shows it'}")
            return
        shot = Shot(arrival.name, look)
        self.keep(shot, arrival.window_id)
        self.shots.append(shot)

    def keep(self, shot: Shot, window: int) -> list[str]:
        """Picture the window from the top of what scrolls in it to its end,
        with what each page says; the lines it said, in the order first read."""
        mac = self.guide.mac
        said_here: Counter[str] = Counter()

        def read() -> tuple[AppState, list[tuple[int, str]], Part | None]:
            state = mac.state(self.guide.pid, window_id=window)
            heard = words(Look.of(state))
            # A long list may only make the rows that show, so each page adds its own.
            nonlocal said_here
            said_here |= Counter(line for _, line in heard)
            return state, heard, scrolling(state, stands)

        def stands(area: Mapping[str, JSONValue]) -> float | None:
            return (mac._scroll_position(mac._elements[area["element_index"]]) or {}).get("vertical")

        state, heard, part = read()
        last, above, down = part, 0, 0
        try:
            while part is not None and part.above:
                # Rows near what shows may be the only ones made, so the top can be further than it says.
                before, last = part, part
                shift = self._scroll(window, part, part.above)
                state, heard, part = read()
                if shift is False or (shift is None and part is not None and part.above == before.above):
                    break
                above += before.above
            self._picture(shot, window, state, heard, part, bool(above))
            whole = 0.0 if part is None else float(part.below)
            while part is not None and part.step:
                before, last = part, part
                shot.skipped |= part.rows
                shift = self._scroll(window, part, -part.step)
                state, heard, part = read()
                if shift is False or (shift is None and (part is None or part.above == before.above)):
                    # It did not move: this is its end.
                    break
                down += before.step
                if isinstance(shift, float) and down == before.step and shift > 0:
                    # Rows not made yet are known only to the scroll bar.
                    whole = max(whole, down / shift)
                self._picture(shot, window, state, heard, part, True)
                if down >= whole:
                    # A feed that goes on making rows has no end of its own.
                    break
        finally:
            if last is not None and (above or down):
                # The last page stops at the end, short of a whole step: back to the top, then to where it was.
                self._scroll(window, last, above + down + last.step)
                if above:
                    self._scroll(window, last, -above)
        shot.words = sorted(said_here.elements())
        return list(said_here)

    def _scroll(self, window: int, part: Part, by: int) -> float | bool | None:
        """Scroll ``part`` by ``by`` points, down when negative: False when it
        did not move, else how far down its bar stands, or None with no bar to tell."""
        sent = self.guide.mac.scroll(
            by, app=self.guide.pid, window_id=window, x=part.point[0], y=part.point[1], coordinate_space="screen",
        )
        if not sent["scrolled"]:
            return sent["scrolled"]
        return float((sent.get("scroll_position") or {}).get("vertical", 0.0))

    def _picture(
        self, shot: Shot, window: int, state: AppState, heard: Sequence[tuple[int, str]], part: Part | None, scrolled: bool,
    ) -> None:
        """Keep the window once it holds still, or with what never does."""
        mac = self.guide.mac
        end = time.monotonic() + _SETTLES
        taken = mac._window_image(window, max_width=None, max_height=None)
        last = Picture.of(taken.image)
        moving: set[tuple[int, int]] = set()
        while True:
            time.sleep(_BETWEEN)
            again = mac._window_image(window, max_width=None, max_height=None)
            now = Picture.of(again.image)
            if (now.width, now.height) == (last.width, last.height):
                changed = differing(last, now)
                if not changed:
                    break
                if time.monotonic() > end - _SETTLES / 2:
                    # Drawing is over by now, so this moves by itself.
                    moving |= changed
            taken, last = again, now
            if time.monotonic() > end:
                break
        name = f"{len(self.shots):03}-{len(shot.pages) + 1}.png"
        capture.write_png(taken.image, self.folder / name)
        shot.pages.append(name)
        shot.moving.append(sorted([x, y] for x, y in moving))
        shot.scale = scale = taken.width / max(1.0, float(taken.bounds["width"]))
        left, top = float(taken.bounds["x"]), float(taken.bounds["y"])

        def pixels(frame: Mapping[str, float]) -> list[int]:
            x, y = float(frame["x"]) - left, float(frame["y"]) - top
            return [round(each * scale) for each in (x, y, x + float(frame["width"]), y + float(frame["height"]))]

        shot.says.append([
            [*box, line] for at, line in heard if _area(state.nodes[at].get("frame"))
            and (box := pixels(state.nodes[at]["frame"]))[3] > 0 and box[1] < taken.height
        ])
        shot.bars.append(pixels(part.bar) if part is not None and scrolled else [])

    def save(self, build: Mapping[str, JSONValue]) -> Kept:
        about = {
            "schema": _SCHEMA, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "stamp": time.time(), "bundle": self.guide.bundle, "path": self.guide.path,
            "build": dict(build), "shots": [vars(shot) for shot in self.shots],
        }
        (self.folder / "tour.json").write_text(json.dumps(about, ensure_ascii=False))
        return Kept(self.folder, about, {shot.key: shot for shot in self.shots})


@dataclass(frozen=True)
class Part:
    """The largest part of a window that scrolls: a point in it that no part
    inside it takes, how many points of it lie above and below what shows, and
    how far down its next page is, 0 at the end. ``rows`` when only rows of data
    lie below, more than a page of them: they repeat one design, so its next
    page is its last. ``bar`` is the edge its scroll bar
    fades in and out on."""

    point: tuple[float, float]
    bar: Mapping[str, float]
    above: int
    below: int
    step: int
    rows: bool = False


def scrolling(state: AppState, bar: Callable[[Mapping[str, JSONValue]], float | None] = lambda _area: None) -> Part | None:
    """What of the window's largest scroll area lies out of view. A sidebar or
    a list beside it is not followed: it is much the same on every screen.
    ``bar`` reads how far down a scroll area's bar stands, 0 to 1: a page can
    end in space with no control in it."""
    nodes = state.nodes
    best: tuple[float, Part | None] | None = None
    for at, node in enumerate(nodes):
        frame = node.get("frame")
        if node.get("role") != "AXScrollArea" or not _area(frame):
            continue
        top, shown = float(frame["y"]), float(frame["height"])
        tops, bottoms, inner = [], [], []
        # The depth of a part inside it, which scrolls by itself, while in one.
        inside = None
        # The depth of the row of data being read, and how far down what is in none reaches.
        row, design = None, top
        for index in range(at + 1, len(nodes)):
            depth, each = int(nodes[index]["depth"]), nodes[index].get("frame")
            if depth <= int(node["depth"]):
                break
            if row is not None and depth <= row:
                row = None
            if row is None and nodes[index].get("role") in DATA_ROLES:
                row = depth
            if inside is not None and depth > inside:
                continue
            inside = depth if nodes[index].get("role") == "AXScrollArea" else None
            if nodes[index].get("role") in ("AXScrollBar", "AXValueIndicator") or not _area(each):
                continue
            holds_rows = nodes[index].get("role") in ("AXTable", "AXOutline", "AXList", "AXColumn")
            if row is None and not holds_rows:
                design = max(design, float(each["y"]) + float(each["height"]))
            tops.append(float(each["y"]))
            bottoms.append(float(each["y"]) + float(each["height"]))
            if inside is not None:
                inner.append(each)
        size = shown * float(frame["width"])
        if best is not None and size <= best[0]:
            continue
        above, below = round(top - min(tops, default=top)), round(max(bottoms, default=top) - top - shown)
        # A list often reaches a point or two past what shows without scrolling.
        above, below = above if above > 4 else 0, below if below > 4 else 0
        page = int(shown * (1 - _OVERLAP))
        if not below and (stands := bar(node)) is not None and stands < 0.995:
            below = page
        if not above and not below:
            best = size, None
            continue
        middle = top + shown / 2
        spots = [(float(frame["x"]) + float(frame["width"]) - inset, middle) for inset in (8, 24, float(frame["width"]) / 2)]
        spot = next((spot for spot in spots if not any(_holds(held, spot) for held in inner)), spots[0])
        edge = {"x": float(frame["x"]) + float(frame["width"]) - _BAR, "y": top, "width": _BAR, "height": shown}
        rows = below > page and design <= top + shown
        best = size, Part(spot, edge, above, below, 0 if not below else below if rows else page, rows)
    return None if best is None else best[1]


def _holds(frame: Mapping[str, float], spot: tuple[float, float]) -> bool:
    return frame["x"] <= spot[0] < frame["x"] + frame["width"] and frame["y"] <= spot[1] < frame["y"] + frame["height"]


# --- the whole of it ------------------------------------------------------


def whole(guide: Guide, window: int) -> tuple[list[Path], list[str]]:
    """One window pictured to the end of what scrolls in it, each page once,
    and every line it says on the way: agents scrolled and looked, a turn a page."""
    with alone(guide):
        tour = Tour(guide, Path(tempfile.mkdtemp(prefix="macos-harness-whole-")))
        shot = Shot("window", "")
        said = tour.keep(shot, window)
    pages = [tour.folder / page for page in shot.pages]
    return overview([(f"page {at}", page) for at, page in enumerate(pages, 1)], tour.folder), said


def run(
    guide: Guide, screens: Sequence[str] | None = None, looks: Sequence[str] | None = None, against: str | None = None,
) -> dict[str, JSONValue]:
    """Tour ``screens``, or every known one, in each of ``looks``, or as the
    app looks now, and compare with the tour ``against`` names, or the newest
    of another build; ``none`` compares with nothing."""
    began = time.monotonic()
    mac, path = guide.mac, guide.path
    if not guide.known or path is None:
        raise MacOSError(f"No screens are kept of {guide.app_name}", code=ErrorCode.UNSUPPORTED_OP)
    wanted = list(screens) if screens else guide.tour_names()
    if not wanted:
        if not screens and guide.names():
            raise MacOSError(
                f"No structural navigation screens of {guide.app_name} are known yet "
                f"(heuristic screens {', '.join(guide.names())} require explicit screens=[...])",
                code=ErrorCode.BAD_REQUEST,
            )
        raise MacOSError(
            f"No screens of {guide.app_name} are known yet. Go to each by hand once, or name them in the app's screens.json",
            code=ErrorCode.BAD_REQUEST,
        )
    unknown = [look for look in looks or () if look not in guide.listed.looks]
    if unknown:
        raise MacOSError(
            f"{guide.app_name} lists {', '.join(guide.listed.looks) or 'no looks'} in its screens.json, not {', '.join(unknown)}",
            code=ErrorCode.BAD_REQUEST,
        )
    if against in (None, "none"):
        earlier = None
    else:
        earlier = [each for each in kept(guide.family) if each.folder.name == Path(str(against)).name]
        if not earlier:
            raise MacOSError(f"No finished tour is called {against!r}", code=ErrorCode.BAD_REQUEST)
    if not looks and _rebuilt(mac, guide):
        raise MacOSError(
            f"{guide.app_name} was built again after this copy started, so its pictures would be kept as the new build's. "
            f"Start it again first (macos-harness -c 'mac.relaunch({guide.pid})'), or pass looks, which does",
            code=ErrorCode.UNSUPPORTED_OP,
        )
    with alone(guide):
        build = build_of(mac, path)
        tour = Tour.begin(guide)
        try:
            tour.go_round(wanted, looks or ("",), guide.listed.looks)
            if build_of(mac, path) != build:
                raise MacOSError(f"{guide.app_name} was built again during the tour, so it was not kept", code=ErrorCode.UNSUPPORTED_OP)
            if not tour.shots:
                raise MacOSError("No screen was reached, so nothing was kept:\n" + "\n".join(f"- {each}" for each in tour.missed))
            done = tour.save(build)
        except BaseException:
            shutil.rmtree(tour.folder, ignore_errors=True)
            raise
        if earlier is None:
            earlier = [] if against == "none" else baseline(guide.family, guide.bundle, str(build["program"]))
        before: dict[tuple[str, str], tuple[Path, Shot]] = {}
        for each in earlier:
            for key, shot in each.shots.items():
                before.setdefault(key, (each.folder, shot))
        changes, new = [], []
        for shot in tour.shots if earlier else ():
            if shot.key not in before:
                new.append(shot.called())
            elif change := compared(before[shot.key][1], shot, before[shot.key][0], done.folder):
                changes.append(change)
        shared = together(changes)
        # Beside the pictures `see` takes, which a call into a virtual Mac brings back.
        shown = sheets([
            *((f"{len(names)} screens, first {change.shot.called()}", was, now, [box]) for change, was, now, box, _, names in shared),
            *((f"{change.shot.called()}, {now.name}", was, now, [box for box, _ in places])
              for change in changes for was, now, places in change.pages),
            *((f"{change.shot.called()}, {page.name}", None, page, []) for change in changes for page in change.added),
        ], Path(tempfile.mkdtemp(prefix="macos-harness-tour-")))
        if not earlier:
            shown = overview([
                (shot.called() + (f", page {at + 1}" if at else ""), done.folder / page) for shot in tour.shots for at, page in enumerate(shot.pages)
            ], Path(tempfile.mkdtemp(prefix="macos-harness-tour-")))
        tidy(guide.family, guide.bundle, [done.folder, *(folder for folder, _ in before.values())])
    altered = {
        *(name for *_, names in shared for name in names),
        *(change.shot.called() for change in changes if change.pages or change.reworded or change.notes),
    }
    gone = [shot.called() for key, (_, shot) in before.items() if screens is None and key not in done.shots and (not looks or shot.look in looks)]
    return {
        "folder": str(done.folder), "pages": sum(len(shot.pages) for shot in tour.shots), "screens": len(tour.shots),
        "changed": sorted(altered), "missed": tour.missed, "new": new, "gone": gone, "sheets": [str(each) for each in shown],
        "text": told(tour, earlier, changes, shared, altered, new, gone, shown, time.monotonic() - began),
    }


def _rebuilt(mac: MacOS, guide: Guide) -> bool:
    """Whether the app on disk is newer than the copy running."""
    from .macos import _process_start_time

    found = [each.stat() for each in _parts(mac, str(guide.path))]
    return max(max(each.st_mtime, each.st_birthtime) for each in found) > _process_start_time(guide.pid)


def _started(mac: MacOS, guide: Guide, arguments: Sequence[str]) -> Guide:
    """The same app started again with ``arguments``. When a start before this
    one failed the copy ``guide`` knows has quit, and another may have come up
    all the same: that one is started again, or the app is started."""
    pid: int | None = guide.pid
    if mac._exited(guide.pid):
        copy = mac._running_copy(mac._application_url(str(guide.path)))
        pid = None if copy is None else int(copy.processIdentifier())
    if pid is not None:
        mac._require_agents_app(pid, "starting it again")
    begun = mac.relaunch(str(guide.path) if pid is None else pid, window=False, arguments=arguments)
    return Guide(mac, int(begun["app"]["pid"]))


def told(
    tour: Tour, earlier: Sequence[Kept], changes: Sequence[Change],
    shared: Sequence[tuple[Change, Path, Path, Box, str, list[str]]], altered: set[str], new: Sequence[str], gone: Sequence[str],
    shown: Sequence[Path], seconds: float,
) -> str:
    pages = sum(len(shot.pages) for shot in tour.shots)
    lines = [f"{len(tour.shots)} screens, each to the end of its scrolling, in {pages} pictures, {seconds:.0f}s, kept in {tour.folder}."]
    if not earlier:
        lines.append("There is no tour of another build to compare with; the next build is compared with this one.")
        lines.append(f"Pictures, four on each: {', '.join(map(str, shown))}.")
    else:
        about = earlier[0].about
        version = " ".join(str(about["build"][key]) for key in ("version", "build") if about["build"].get(key))
        lines.append(f"Compared pixel by pixel with {version or 'the build'} toured {about['at']} ({earlier[0].folder.name}):")
        for change, _was, _now, box, says, names in shared:
            lines.append(f"- The same place on {len(names)} screens changed: {_place(box, says, change.shot.scale)}. On {', '.join(names)}.")
        for change in changes:
            if change.pages or change.reworded or change.notes:
                lines.append(f"- {change.shot.called()} changed. {_where(change)}".rstrip())
                lines += [f"    {line}" for line in [*change.reworded, *change.measured]]
        same = len(tour.shots) - len(new) - len(altered)
        lines.append(f"{same} look the same." if altered or new else f"All {same} look the same.")
        counts = [f"{change.shot.called()}: {'; '.join(dict.fromkeys(change.counts))}" for change in changes if change.counts]
        if counts:
            lines += ["Only a count or a time differs in:", *(f"- {each}" for each in counts)]
        if new:
            lines.append(f"Not in the earlier tour: {', '.join(new)}.")
        if gone:
            lines.append(f"In the earlier tour but not in this one: {', '.join(gone)}.")
    moving = [shot.called() for shot in tour.shots if any(shot.moving)]
    if moving:
        lines.append(f"Parts that move by themselves were left out in: {', '.join(moving)}.")
    if tour.missed:
        lines += ["Not reached:", *(f"- {each}" for each in tour.missed)]
    skipped = [shot.called() for shot in tour.shots if shot.skipped]
    if skipped:
        lines.append(f"Long lists, pictured at their start and end: {', '.join(skipped)}.")
    if earlier and len(shown) > 1:
        lines.append(f"The first sheet of changes is attached; the others: {', '.join(map(str, shown[1:]))}.")
    return "\n".join(lines)


def _where(change: Change) -> str:
    return "; ".join([
        *change.notes,
        *(f"{now.name}: {', '.join(_place(box, says, change.shot.scale) for box, says in places)}" for _was, now, places in change.pages),
    ])


def _place(box: Box, says: str, scale: float) -> str:
    left, top, right, bottom = (each / scale for each in box)
    at = f"{right - left:.0f}x{bottom - top:.0f} at {left:.0f},{top:.0f}"
    return f"{says if len(says) <= 80 else says[:79] + '…'} ({at})" if says else at
