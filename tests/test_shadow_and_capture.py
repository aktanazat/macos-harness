"""Tests for event-driven AXShadowTree, DisplayStreamRing, and hardware WebP/JPEG encoding."""

from __future__ import annotations

import io
import json
from pathlib import Path

import Quartz

from macos_harness import _ax_changes, capture, mcp


def _solid_image(width: int = 32, height: int = 24) -> object:
    ctx = Quartz.CGBitmapContextCreate(
        None,
        width,
        height,
        8,
        width * 4,
        Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB),
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little,
    )
    Quartz.CGContextSetRGBFillColor(ctx, 0.2, 0.5, 0.8, 1.0)
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, width, height))
    return Quartz.CGBitmapContextCreateImage(ctx)


class _FakeObserver:
    def __init__(self) -> None:
        self.active = True
        self.queued: list[_ax_changes.AXChangeEvent] = []
        self.closed = False

    def follow(self, pid: int | None) -> None:
        self.pid = pid

    def drain_events(self) -> list[_ax_changes.AXChangeEvent]:
        out = list(self.queued)
        self.queued.clear()
        return out

    def close(self) -> None:
        self.closed = True


def test_shadow_tree_hit_leaf_refresh_and_structural_eviction() -> None:
    tree = _ax_changes.AXShadowTree(ttl=30.0)
    fake_obs = _FakeObserver()
    tree._observers[42] = fake_obs  # type: ignore[assignment]

    elem_a = object()
    elem_b = object()
    rev1 = tree.store(
        42,
        "100",
        nodes=[
            {"element_index": 0, "depth": 0, "role": "AXWindow", "title": "Demo"},
            {"element_index": 1, "depth": 1, "role": "AXButton", "title": "Save"},
        ],
        elements={0: elem_a, 1: elem_b},
        complete=True,
        node_cut=False,
        depth_cut=False,
        read_cut=False,
        unread=(),
        read_failure=None,
        now=100.0,
    )
    assert rev1 == 1

    # 0 events -> instant cache hit with 0 refresh calls
    refresh_calls: list[object] = []
    hit = tree.try_get(42, "100", refresh_node=lambda e, n: refresh_calls.append(e) or n, now=105.0)
    assert hit is not None
    assert hit.tree_rev == 1
    assert refresh_calls == []

    # Leaf notification -> refreshes only elem_b and increments tree_rev
    fake_obs.queued.append(_ax_changes.AXChangeEvent(elem_b, "AXTitleChanged", 106.0))
    hit2 = tree.try_get(
        42,
        "100",
        refresh_node=lambda e, n: {**n, "title": "Saved!"} if e is elem_b else n,
        now=106.0,
    )
    assert hit2 is not None
    assert hit2.tree_rev == 2
    assert hit2.nodes[1]["title"] == "Saved!"

    # Invalid element eviction -> returns None (forces full rebuild)
    fake_obs.queued.append(_ax_changes.AXChangeEvent(elem_b, "AXValueChanged", 107.0))
    miss_invalid = tree.try_get(42, "100", refresh_node=lambda _e, _n: None, now=107.0)
    assert miss_invalid is None

    # Restore clean entry, then structural notification -> marks dirty and misses
    tree.store(
        42,
        "100",
        nodes=[{"element_index": 0, "depth": 0, "role": "AXWindow", "title": "Demo"}],
        elements={0: elem_a},
        complete=True,
        node_cut=False,
        depth_cut=False,
        read_cut=False,
        unread=(),
        read_failure=None,
        now=110.0,
    )
    fake_obs.queued.append(_ax_changes.AXChangeEvent(elem_a, "AXLayoutChanged", 111.0))
    assert tree.try_get(42, "100", refresh_node=lambda _e, n: n, now=111.0) is None

    # TTL expiration (>30s) -> forces clean rebuild
    tree.store(
        42,
        "100",
        nodes=[{"element_index": 0, "depth": 0, "role": "AXWindow", "title": "Demo"}],
        elements={0: elem_a},
        complete=True,
        node_cut=False,
        depth_cut=False,
        read_cut=False,
        unread=(),
        read_failure=None,
        now=120.0,
    )
    assert tree.try_get(42, "100", refresh_node=lambda _e, n: n, now=151.0) is None


def test_hardware_lossy_encoding_and_mcp_mime_detection(tmp_path: Path) -> None:
    img = _solid_image(128, 96)
    lossy_path = tmp_path / "shot.jpg"
    png_path = tmp_path / "shot.png"
    mime_lossy = capture.write_image(img, lossy_path, fmt="auto", quality=0.82)
    mime_png = capture.write_image(img, png_path, fmt="png")
    assert mime_lossy in ("image/webp", "image/jpeg")
    assert mime_png == "image/png"
    assert lossy_path.stat().st_size > 0
    assert png_path.stat().st_size > 0

    out = io.StringIO()
    captured_args: dict[str, object] = {}

    def fake_call(verb, app, agent, args, on_open):
        captured_args.update(args)
        return {"ok": True, "result": {"text": "ok", "image": str(lossy_path)}}

    srv = mcp.Server(out=out, call_fn=fake_call)
    srv.call(1, "mac_see", {"app": "Finder"})
    assert captured_args.get("format") == "auto"
    reply = json.loads(out.getvalue())
    image_part = reply["result"]["content"][1]
    assert image_part["mimeType"] == mime_lossy


def test_display_stream_ring_crop_and_dirty_wait() -> None:
    ring = capture.DisplayStreamRing(idle_stop_s=30.0)
    try:
        img = _solid_image(200, 100)
        f1 = ring.record_frame(
            1,
            img,
            width=200,
            height=100,
            display_bounds={"x": 0.0, "y": 0.0, "width": 100.0, "height": 50.0},
            dirty_rects=((10.0, 10.0, 20.0, 20.0),),
        )
        assert f1.seq == 1
        cropped = ring.crop_window(
            1,
            {"x": 10.0, "y": 10.0, "width": 40.0, "height": 20.0},
            max_width=64,
            max_height=64,
        )
        assert cropped is not None
        assert cropped.width == 64
        assert cropped.height == 32

        # Dirty wait returns immediately for newer intersecting dirty rect
        f2 = ring.record_frame(
            1,
            img,
            width=200,
            height=100,
            display_bounds={"x": 0.0, "y": 0.0, "width": 100.0, "height": 50.0},
            dirty_rects=((15.0, 15.0, 10.0, 10.0),),
        )
        woke = ring.wait_dirty(1, after_seq=1, watch_rect=(10.0, 10.0, 20.0, 20.0), timeout=0.1)
        assert woke is not None
        assert woke.seq == f2.seq
    finally:
        ring.stop_all()
