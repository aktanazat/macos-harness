"""End an AX wait's rest the moment its app reports a change.

Between searches an AX wait rests. An observer on the app ends the rest
at the first accessibility notification the app posts: an element made
or destroyed, a value, title, selection or focus that moved, a window,
sheet or menu that opened. Some changes post none (an AppKit view added
to or hidden in its window), so a rest still ends after the wait's
interval.
"""

from __future__ import annotations

import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple, Self

import ApplicationServices as AS
import objc

_NOTIFICATIONS = (
    "AXCreated",
    "AXUIElementDestroyed",
    "AXValueChanged",
    "AXTitleChanged",
    "AXLayoutChanged",
    "AXFocusedUIElementChanged",
    "AXFocusedWindowChanged",
    "AXWindowCreated",
    "AXSheetCreated",
    "AXMenuOpened",
    "AXMenuClosed",
    "AXSelectedChildrenChanged",
    "AXSelectedRowsChanged",
    "AXRowCountChanged",
)
# Leaf notifications alter a single control's attributes without reshaping the tree.
LEAF_NOTIFICATIONS = frozenset({
    "AXValueChanged",
    "AXTitleChanged",
    "AXFocusedUIElementChanged",
    "AXSelectedChildrenChanged",
    "AXSelectedRowsChanged",
})
# Structural notifications create, destroy, or reflow controls under a parent subtree.
STRUCTURAL_NOTIFICATIONS = frozenset({
    "AXCreated",
    "AXUIElementDestroyed",
    "AXLayoutChanged",
    "AXFocusedWindowChanged",
    "AXWindowCreated",
    "AXSheetCreated",
    "AXMenuOpened",
    "AXMenuClosed",
    "AXRowCountChanged",
})
# A run loop mode only the observer's source runs in, so a rest services
# nothing else the calling thread has scheduled.
_MODE = "com.macos-harness.app-changes"
# How long a hung app can hold up adding or removing the observer. A live
# app answers all of them in under a millisecond; a stopped one holds each
# call for the system's messaging timeout, 1.5 s in a macOS 27 VM.
_MESSAGING_TIMEOUT = 0.25
SHADOW_TREE_TTL = 30.0


@dataclass(frozen=True, slots=True)
class AXChangeEvent:
    """One live notification delivered by an AXObserver."""

    element: object
    notification: str
    at: float


_OBSERVER_SINKS: dict[int, weakref.ReferenceType[AppChanges]] = {}
_OBSERVER_SINKS_LOCK = threading.Lock()


def _make_callback():
    """The observer's callback: records (element, notification) into its owning
    AppChanges instance so callers can incrementally refresh changed elements
    instead of discarding the event and re-walking the entire tree."""

    @objc.callbackFor(AS.AXObserverCreate)
    def noted(observer: object, element: object, notification: str, refcon: object) -> None:
        with _OBSERVER_SINKS_LOCK:
            ref = _OBSERVER_SINKS.get(id(observer))
        owner = None if ref is None else ref()
        if owner is not None:
            owner._record(element, str(notification))

    return noted


_NOTED_CALLBACK = _make_callback()


class _Watch(NamedTuple):
    observer: object
    app: object
    names: tuple[str, ...]
    loop: object
    source: object


class AppChanges:
    """The changes one app reports while a wait rests or while maintaining an
    incremental `AXShadowTree`.

    `follow` names the app by pid. Without one, or for a process that
    takes no observer (one gone, one with no accessibility, or a caller
    without Accessibility trust), `rest` just sleeps. ``interval`` is the
    wait's. Use from one thread: the observer runs on that thread's run
    loop.
    """

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._pid: int | None = None
        self._watch: _Watch | None = None
        self._busy = False
        self._mode = f"{_MODE}.{id(self)}"
        self._events: list[AXChangeEvent] = []

    def _record(self, element: object, notification: str) -> None:
        self._events.append(AXChangeEvent(element=element, notification=notification, at=time.monotonic()))

    @property
    def active(self) -> bool:
        """Whether an AXObserver is currently attached to a process."""
        return self._watch is not None

    @property
    def pid(self) -> int | None:
        return self._pid

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def follow(self, pid: int | None) -> None:
        """Watch the app ``pid`` from now on; None keeps the current one."""
        if pid is None or pid == self._pid:
            return
        self.close()
        self._pid = pid
        error, observer = AS.AXObserverCreate(pid, _NOTED_CALLBACK, None)
        if error != AS.kAXErrorSuccess:
            return
        app = AS.AXUIElementCreateApplication(pid)
        if AS.AXUIElementSetMessagingTimeout(app, _MESSAGING_TIMEOUT) != AS.kAXErrorSuccess:
            return
        names: list[str] = []
        for name in _NOTIFICATIONS:
            added = AS.AXObserverAddNotification(observer, app, name, None)
            if added == AS.kAXErrorSuccess:
                names.append(name)
            elif added != AS.kAXErrorNotificationUnsupported:
                # A process that cannot take one notification takes none.
                break
        if not names:
            return
        with _OBSERVER_SINKS_LOCK:
            _OBSERVER_SINKS[id(observer)] = weakref.ref(self)
        loop = AS.CFRunLoopGetCurrent()
        source = AS.AXObserverGetRunLoopSource(observer)
        AS.CFRunLoopAddSource(loop, source, self._mode)
        self._watch = _Watch(observer, app, tuple(names), loop, source)

    def drain_events(self) -> list[AXChangeEvent]:
        """Pump pending AXObserver notifications without blocking and return them."""
        if self._watch is not None:
            while AS.CFRunLoopRunInMode(self._mode, 0, True) == AS.kCFRunLoopRunHandledSource:
                pass
        if not self._events:
            return []
        drained = self._events
        self._events = []
        return drained

    def arm(self) -> None:
        """Drain any stale queued notifications before a new action begins so a
        persistent observer can be reused without tearing down and re-adding
        14 AX notifications on every call."""
        self._busy = False
        self.drain_events()

    def rest(self, seconds: float, *, at_least: float) -> bool:
        """Sleep ``seconds``, or end sooner, though not before ``at_least``,
        once the app has reported a change since the last rest ended; True
        when it reported one, so never without an observer. After
        a rest the app changed in, a rest also lasts half the interval: an
        app that never stops changing is searched at most twice per
        interval."""
        if self._watch is None:
            time.sleep(seconds)
            return False
        began = time.monotonic()
        end = began + seconds
        floor = began + min(max(at_least, self._interval / 2) if self._busy else at_least, seconds)
        changed = False
        while (now := time.monotonic()) < floor:
            if AS.CFRunLoopRunInMode(self._mode, floor - now, True) == AS.kCFRunLoopRunHandledSource:
                changed = True
        if not changed and (now := time.monotonic()) < end:
            changed = AS.CFRunLoopRunInMode(self._mode, end - now, True) == AS.kCFRunLoopRunHandledSource
        # One burst of notifications wakes one search.
        woke = changed
        while woke:
            woke = AS.CFRunLoopRunInMode(self._mode, 0, True) == AS.kCFRunLoopRunHandledSource
        self._busy = changed
        return changed

    def close(self) -> None:
        """Stop watching; a later `follow` may watch again."""
        watch, self._watch, self._pid, self._busy = self._watch, None, None, False
        self._events.clear()
        if watch is None:
            return
        with _OBSERVER_SINKS_LOCK:
            _OBSERVER_SINKS.pop(id(watch.observer), None)
        AS.CFRunLoopRemoveSource(watch.loop, watch.source, self._mode)
        for name in watch.names:
            if AS.AXObserverRemoveNotification(watch.observer, watch.app, name) != AS.kAXErrorSuccess:
                break


@dataclass
class _ShadowEntry:
    pid: int
    window_key: str
    nodes: list[dict[str, Any]]
    elements: dict[int, Any]
    element_to_node: dict[Any, int]
    complete: bool
    node_cut: bool
    depth_cut: bool
    read_cut: bool
    unread: tuple[int, ...]
    read_failure: dict[str, Any] | None
    updated_at: float
    tree_rev: int
    dirty_structural: bool = False


class AXShadowTree:
    """Event-driven incremental AX shadow tree per (pid, window_key).

    Backed by a live `AppChanges` AXObserver per watched pid:
    - 0 notifications within TTL -> instant cache hit (0 AX IPCs).
    - Leaf notifications (value/title/focus/selection) -> refresh only the
      changed element(s) via `refresh_node` (1 Mach IPC per element), evicting
      any element that turns invalid.
    - Structural notifications (create/destroy/layout/window/menu/row count)
      -> mark subtree dirty and perform a clean rebuild on next read.
    - 30s TTL automatically expires stale entries even for apps that post no
      AX notifications.
    """

    def __init__(self, *, ttl: float = SHADOW_TREE_TTL) -> None:
        self._ttl = ttl
        self._observers: dict[int, AppChanges] = {}
        self._entries: dict[tuple[int, str], _ShadowEntry] = {}
        self._rev = 0

    def _observer_for(self, pid: int) -> AppChanges:
        obs = self._observers.get(pid)
        if obs is None:
            obs = AppChanges(0.1)
            obs.follow(pid)
            self._observers[pid] = obs
        return obs

    def _drain_into_entries(self, pid: int) -> tuple[set[Any], bool]:
        obs = self._observer_for(pid)
        if not obs.active:
            return set(), True
        events = obs.drain_events()
        if not events:
            return set(), False
        leaf_elements: set[Any] = set()
        structural = False
        for ev in events:
            if ev.notification in LEAF_NOTIFICATIONS and ev.element is not None:
                leaf_elements.add(ev.element)
            else:
                structural = True
        if structural:
            for (entry_pid, _), entry in self._entries.items():
                if entry_pid == pid:
                    entry.dirty_structural = True
        return leaf_elements, structural

    def try_get(
        self,
        pid: int,
        window_key: str,
        *,
        refresh_node: Callable[[Any, dict[str, Any]], dict[str, Any] | None],
        now: float | None = None,
    ) -> _ShadowEntry | None:
        """Return a fresh cached shadow entry, incrementally refreshing any
        leaf-changed elements, or None when a full walk is required."""
        ts = time.monotonic() if now is None else now
        entry = self._entries.get((pid, window_key))
        leaf_elements, structural = self._drain_into_entries(pid)
        if entry is None:
            return None
        if structural or entry.dirty_structural or (ts - entry.updated_at) > self._ttl:
            return None
        if not leaf_elements:
            return entry

        updated_any = False
        for elem in leaf_elements:
            node_idx = entry.element_to_node.get(elem)
            if node_idx is None:
                # Focus notifications often target elements outside this window
                # or newly inserted controls; force a clean walk to stay exact.
                entry.dirty_structural = True
                return None
            refreshed = refresh_node(elem, entry.nodes[node_idx])
            if refreshed is None:
                # Element became invalid (kAXErrorInvalidUIElement): evict & rebuild.
                entry.element_to_node.pop(elem, None)
                entry.dirty_structural = True
                return None
            entry.nodes[node_idx] = refreshed
            updated_any = True
        if updated_any:
            self._rev += 1
            entry.tree_rev = self._rev
            entry.updated_at = ts
        return entry

    def store(
        self,
        pid: int,
        window_key: str,
        *,
        nodes: list[dict[str, Any]],
        elements: dict[int, Any],
        complete: bool,
        node_cut: bool,
        depth_cut: bool,
        read_cut: bool,
        unread: tuple[int, ...],
        read_failure: dict[str, Any] | None,
        now: float | None = None,
    ) -> int:
        """Record a freshly walked tree and attach an observer for future deltas."""
        obs = self._observer_for(pid)
        if obs.active:
            obs.drain_events()
        self._rev += 1
        elem_to_node: dict[Any, int] = {}
        for idx, node in enumerate(nodes):
            el_idx = node.get("element_index")
            if el_idx is not None and el_idx in elements:
                try:
                    elem_to_node[elements[el_idx]] = idx
                except TypeError:
                    pass
        self._entries[pid, window_key] = _ShadowEntry(
            pid=pid,
            window_key=window_key,
            nodes=nodes,
            elements=dict(elements),
            element_to_node=elem_to_node,
            complete=complete,
            node_cut=node_cut,
            depth_cut=depth_cut,
            read_cut=read_cut,
            unread=unread,
            read_failure=read_failure,
            updated_at=time.monotonic() if now is None else now,
            tree_rev=self._rev,
            dirty_structural=False,
        )
        return self._rev

    def invalidate(self, pid: int | None = None, window_key: str | None = None) -> None:
        if pid is None:
            self._entries.clear()
            return
        for key in list(self._entries):
            if key[0] == pid and (window_key is None or key[1] == window_key):
                self._entries.pop(key, None)

    def close(self) -> None:
        for obs in self._observers.values():
            obs.close()
        self._observers.clear()
        self._entries.clear()
