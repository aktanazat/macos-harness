from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Concatenate, ParamSpec

import pytest

import macos_harness.macos as macos_module
from macos_harness.errors import ErrorCode
from macos_harness.macos import (
    AccessibilityPermissionError,
    FocusChangedError,
    MacOS,
    MacOSError,
    SearchMatches,
)
from macos_harness.native import NativeQueryResult
from macos_harness.receipts import Acted, Executor, JSONValue, Outcome, gone


class _FakeNativeClient:
    """A minimal stand-in for native.NativeClient's call surface.

    Exercises MacOS's own dispatch/interning logic (macos.py) without a
    Swift toolchain, a running agent, or a socket. Real wire framing and
    protocol errors are covered by test_native_protocol.py; real lifecycle
    is covered by test_native_lifecycle.py.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.connected = True
        self.generation = 3
        self._next_handle = 0
        self.apps: list[dict[str, Any]] = [
            {
                "name": "Finder",
                "bundle_id": "com.apple.finder",
                "pid": 111,
                "path": "/System/Library/CoreServices/Finder.app",
            }
        ]
        self.query_result: list[dict[str, Any]] = [
            {"role": "AXButton", "title": "Not Now"}
        ]
        self.press_result: dict[str, Any] = {"role": "AXButton", "title": "Not Now"}
        # Whether the fake's answer stands for every match in scope; a test
        # that models a search cut short by ``max_nodes`` flips this.
        self.query_complete = True
        # Queue of exceptions `press()` raises (in order) before falling through
        # to `press_result`; empty by default, so every existing test that never
        # sets this keeps seeing a single unconditional success.
        self.press_errors: list[BaseException] = []

    def _mint(self) -> int:
        handle = self._next_handle
        self._next_handle += 1
        return handle

    def list_apps(self) -> list[dict[str, Any]]:
        self.calls.append(("list_apps", None))
        return [dict(app) for app in self.apps]

    def query(self, params: dict[str, JSONValue]) -> NativeQueryResult:
        self.calls.append(("query", params))
        # The agent refuses a limit above 1000 (Handlers.swift, limitCeiling).
        if not isinstance(params["limit"], int) or params["limit"] > 1000:
            raise MacOSError('"limit" must not exceed 1000', code=ErrorCode.BAD_REQUEST)
        matches = [{**match, "handle": self._mint()} for match in self.query_result]
        return NativeQueryResult(matches, self.query_complete, len(matches))

    def press(self, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("press", params))
        if self.press_errors:
            raise self.press_errors.pop(0)
        return {**self.press_result, "handle": self._mint()}

    def get(self, handle: Any, attribute: str) -> Any:
        self.calls.append(("get", {"handle": handle, "attribute": attribute}))
        return f"value:{attribute}"

    def get_attributes(
        self, handle: Any, attributes: tuple[str, ...]
    ) -> dict[str, Any]:
        self.calls.append(
            ("get_attributes", {"handle": handle, "attributes": attributes})
        )
        return {name: f"value:{name}" for name in attributes}

    def set(self, handle: Any, attribute: str, value: Any) -> None:
        self.calls.append(
            ("set", {"handle": handle, "attribute": attribute, "value": value})
        )

    def perform(self, handle: Any, action: str) -> None:
        self.calls.append(("perform", {"handle": handle, "action": action}))


class _StubProcess:
    """A ``Popen``-like stand-in complete enough for ``_close_session``
    to run against without raising ``AttributeError`` in these
    routing-focused tests -- which never exercise cleanup escalation
    itself (that is ``test_native_lifecycle.py``'s job). Reports
    "already exited" immediately, so cleanup never blocks or escalates
    to a signal here.
    """

    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.returncode: int | None = 0

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


class _StubClient:
    """A ``NativeClient``-like stand-in exposing only ``connected`` and
    ``close()`` -- enough for every routing-focused test's own
    (often implicit, finalizer-triggered) cleanup to run without
    raising, with an optional ``on_close`` hook for tests that assert
    close() actually happened.
    """

    def __init__(self, *, expected_pid: int | None = None, on_close=None) -> None:
        self.expected_pid = expected_pid
        self.connected = True
        self.close_calls = 0
        self._on_close = on_close

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False
        if self._on_close is not None:
            self._on_close()


def _native_agent_status() -> dict[str, Any] | None:
    """Launch a throwaway session and return its ping result when the
    toolchain/agent is reachable, else None."""
    try:
        from macos_harness import agent
    except ImportError:
        return None
    try:
        session = agent.launch()
    except agent.AgentUnavailableError:
        return None
    try:
        return session.client.ping()
    finally:
        session.close()


def _require_native_agent() -> bool:
    """Skip unless the native agent runs here; say whether it is trusted."""
    if os.environ.get("MACOS_HARNESS_RUN_NATIVE_SMOKE") != "1":
        pytest.skip("set MACOS_HARNESS_RUN_NATIVE_SMOKE=1 to run native smoke tests")
    status = _native_agent_status()
    if status is None:
        pytest.skip("native agent toolchain/runtime is unavailable")
    return bool(status.get("trusted"))


def _require_trusted_native_agent() -> None:
    if not _require_native_agent():
        pytest.skip("native agent lacks Accessibility trust")


# ---------------------------------------------------------------------------
# CI-safe routing assertions: exercise MacOS's own dispatch logic through a
# fake NativeClient. No Swift toolchain, running agent, or socket required.
# ---------------------------------------------------------------------------


def test_backend_resolves_from_environment(monkeypatch) -> None:
    monkeypatch.delenv("MACOS_HARNESS_BACKEND", raising=False)
    assert MacOS()._backend == "python"

    monkeypatch.setenv("MACOS_HARNESS_BACKEND", "native")
    assert MacOS()._backend == "native"

    monkeypatch.setenv("MACOS_HARNESS_BACKEND", "AUTO")
    assert MacOS()._backend == "auto"

    assert MacOS(backend="python")._backend == "python"  # explicit wins over env

    with pytest.raises(MacOSError, match="Unknown backend"):
        MacOS(backend="bogus")


def test_python_backend_never_acquires_a_native_client(monkeypatch) -> None:
    mac = MacOS(backend="python")
    calls: list[str] = []
    monkeypatch.setattr(mac, "_acquire_native", lambda: calls.append("called"))

    mac.list_apps()

    assert calls == []


def test_native_backend_construction_is_lazy() -> None:
    mac = MacOS(backend="native")

    assert mac._native_client is None
    assert mac._native_error is None


def test_native_acquire_caches_a_successful_client() -> None:
    mac = MacOS(backend="native")
    client = _FakeNativeClient()
    mac._native_client = client

    assert mac._acquire_native() is client
    assert mac._acquire_native() is client


def test_native_acquire_caches_failure_and_never_reprobes() -> None:
    """Caching applies to any error, for any backend that isn't `auto`
    (or that is `auto` with a non-``AgentUnavailableError``) -- it
    always re-raises the exact cached instance. Only a cached
    ``AgentUnavailableError`` under ``auto`` may ever resolve to
    ``None`` instead."""
    from macos_harness import agent as agent_module

    mac = MacOS(backend="native")
    sentinel_error = MacOSError("agent unreachable")
    mac._native_error = sentinel_error

    with pytest.raises(MacOSError, match="agent unreachable"):
        mac._acquire_native()
    with pytest.raises(MacOSError, match="agent unreachable"):
        mac._acquire_native()

    mac_auto = MacOS(backend="auto")
    mac_auto._native_error = agent_module.AgentUnavailableError("agent unreachable")
    assert mac_auto._acquire_native() is None


def test_acquire_native_threads_the_verified_popen_pid_into_the_client(
    monkeypatch,
) -> None:
    """The pid ``agent.launch()`` itself verified via its own handshake is
    the one pid the returned session's client is bound to — macos.py
    never re-derives or re-checks a pid of its own, and never re-launches
    once a session is cached.
    """
    from macos_harness import agent as agent_module

    launch_count = 0

    def _fake_launch(**kwargs: object) -> agent_module.AgentSession:
        nonlocal launch_count
        launch_count += 1
        process = _StubProcess()
        return agent_module.AgentSession(
            process=process, client=_StubClient(expected_pid=process.pid)
        )

    monkeypatch.setattr(agent_module, "launch", _fake_launch)

    mac = MacOS(backend="native")
    client = mac._acquire_native()

    assert client.expected_pid == 4242
    assert client.connected is True
    assert mac._acquire_native() is client
    assert launch_count == 1


def test_acquire_native_auto_falls_back_only_before_a_response_is_received(
    monkeypatch,
) -> None:
    """An ``AgentUnavailableError`` from ``agent.launch()`` — no usable
    executable, a spawn failure, or the freshly spawned child never
    producing a valid handshake response — is the one native failure
    ``backend="auto"`` may treat as "no native agent available". It is
    cached, so a second call never re-launches.
    """
    from macos_harness import agent as agent_module

    launch_count = 0

    def _fake_launch(**kwargs: object) -> agent_module.AgentSession:
        nonlocal launch_count
        launch_count += 1
        raise agent_module.AgentUnavailableError("no toolchain")

    monkeypatch.setattr(agent_module, "launch", _fake_launch)

    mac_native = MacOS(backend="native")
    with pytest.raises(agent_module.AgentUnavailableError):
        mac_native._acquire_native()
    with pytest.raises(agent_module.AgentUnavailableError):
        mac_native._acquire_native()
    assert launch_count == 1

    mac_auto = MacOS(backend="auto")
    assert mac_auto._acquire_native() is None
    assert isinstance(mac_auto._native_error, agent_module.AgentUnavailableError)
    assert mac_auto._acquire_native() is None
    assert launch_count == 2


def test_acquire_native_caches_hard_failures_and_never_respawns(monkeypatch) -> None:
    """A protocol-version or pid mismatch means ``agent.launch()`` itself
    already received a real handshake response — never fallback-eligible
    for either backend. Unlike ``AgentUnavailableError``, it *is* cached:
    a later call must never spawn another child, and ``backend="auto"``
    must keep raising it forever instead of quietly resolving to the
    Python engine.
    """
    from macos_harness import agent as agent_module
    from macos_harness import native as native_module

    launch_count = 0

    def _fake_launch(**kwargs: object) -> agent_module.AgentSession:
        nonlocal launch_count
        launch_count += 1
        raise native_module.NativeProtocolError("reported pid 999, expected 4242")

    monkeypatch.setattr(agent_module, "launch", _fake_launch)

    mac_native = MacOS(backend="native")
    with pytest.raises(native_module.NativeProtocolError, match="expected 4242"):
        mac_native._acquire_native()
    assert mac_native._native_error is not None
    with pytest.raises(native_module.NativeProtocolError, match="expected 4242"):
        mac_native._acquire_native()
    assert launch_count == 1  # cached: never spawns a second child

    mac_auto = MacOS(backend="auto")
    with pytest.raises(native_module.NativeProtocolError, match="expected 4242"):
        mac_auto._acquire_native()
    assert mac_auto._native_error is not None
    with pytest.raises(native_module.NativeProtocolError, match="expected 4242"):
        mac_auto._acquire_native()  # never silently resolves to None either
    assert launch_count == 2


def test_acquire_native_closes_a_session_orphaned_by_baseexception_during_storage(
    monkeypatch,
) -> None:
    """A ``KeyboardInterrupt`` landing after ``agent.launch()`` already
    returned a live session, but before that session is fully stored in
    ``_native_session_box``/``_native_client``, must close that exact
    session (never leaking its child) and leave no partial client or
    session recorded -- exercised here by making ``.client`` access
    itself raise, simulating an interrupt landing mid-assignment."""
    from macos_harness import agent as agent_module

    close_calls = 0

    class _StubProcess:
        pid = 4242

    class _FakeSession:
        process = _StubProcess()

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

        @property
        def client(self) -> object:
            raise KeyboardInterrupt()

    fake_session = _FakeSession()
    monkeypatch.setattr(agent_module, "launch", lambda **kwargs: fake_session)

    mac = MacOS(backend="native")
    with pytest.raises(KeyboardInterrupt):
        mac._acquire_native()

    assert close_calls == 1
    assert mac._native_session_box[0] is None
    assert mac._native_client is None


def test_macos_close_is_idempotent_and_safe_when_never_launched() -> None:
    mac = MacOS(backend="python")
    mac.close()
    mac.close()
    assert mac._native_client is None
    assert mac._native_session_box[0] is None


def test_macos_close_tears_down_the_launched_session(monkeypatch) -> None:
    from macos_harness import agent as agent_module

    closed: list[str] = []

    monkeypatch.setattr(
        agent_module,
        "launch",
        lambda **kwargs: agent_module.AgentSession(
            process=_StubProcess(),
            client=_StubClient(on_close=lambda: closed.append("client")),
        ),
    )

    mac = MacOS(backend="native")
    mac._acquire_native()

    mac.close()

    assert closed == ["client"]
    mac.close()  # idempotent: never double-closes
    assert closed == ["client"]


def test_macos_context_manager_closes_on_normal_and_exceptional_exit(monkeypatch) -> None:
    from macos_harness import agent as agent_module

    closed: list[str] = []

    monkeypatch.setattr(
        agent_module,
        "launch",
        lambda **kwargs: agent_module.AgentSession(
            process=_StubProcess(),
            client=_StubClient(on_close=lambda: closed.append("client")),
        ),
    )

    with MacOS(backend="native") as mac:
        mac._acquire_native()
    assert closed == ["client"]

    closed.clear()
    with pytest.raises(ValueError, match="boom"), MacOS(backend="native") as mac:
        mac._acquire_native()
        raise ValueError("boom")
    assert closed == ["client"]


def test_macos_post_close_native_call_raises_explicitly_without_relaunching(
    monkeypatch,
) -> None:
    from macos_harness import agent as agent_module

    launch_count = 0



    def _fake_launch(**kwargs: object) -> agent_module.AgentSession:
        nonlocal launch_count
        launch_count += 1
        return agent_module.AgentSession(process=_StubProcess(), client=_StubClient())

    monkeypatch.setattr(agent_module, "launch", _fake_launch)

    mac = MacOS(backend="native")
    mac._acquire_native()
    assert launch_count == 1
    mac.close()

    with pytest.raises(MacOSError, match=r"close\(\) already tore down"):
        mac._acquire_native()
    assert launch_count == 1  # never relaunched after close()

    # The same explicit failure applies even under backend="auto" -- a
    # post-close call is a usage bug, never grounds for a silent fallback.
    mac_auto = MacOS(backend="auto")
    mac_auto.close()
    with pytest.raises(MacOSError, match=r"close\(\) already tore down"):
        mac_auto._acquire_native()
    assert launch_count == 1


def test_dropping_macos_promptly_closes_its_native_session_under_cpython(monkeypatch) -> None:
    """``Accessibility`` holds a *weak* reference back to its ``MacOS``
    host (breaking the ``MacOS.ax`` <-> ``Accessibility._host`` strong
    cycle): dropping the last strong reference to a ``MacOS`` must let
    CPython's plain refcounting collect it -- and run its finalizer --
    immediately, with no ``gc.collect()`` anywhere in this test. A
    lingering cycle would instead leave it uncollected until some later,
    unpredictable cyclic-gc pass, keeping its native agent child alive
    for however long that takes.
    """
    import weakref

    from macos_harness import agent as agent_module
    from macos_harness.macos import MacOSError

    closed: list[str] = []

    monkeypatch.setattr(
        agent_module,
        "launch",
        lambda **kwargs: agent_module.AgentSession(
            process=_StubProcess(),
            client=_StubClient(on_close=lambda: closed.append("client")),
        ),
    )

    mac = MacOS(backend="native")
    ax = mac.ax  # retained separately -- must not itself keep `mac` alive
    mac._acquire_native()
    assert closed == []

    weak_mac = weakref.ref(mac)
    del mac
    assert weak_mac() is None, (
        "MacOS must be collected by refcounting alone the instant the "
        "last strong reference drops -- no cycle to wait on gc.collect() for"
    )
    assert closed == ["client"]  # the finalizer already reaped the session

    with pytest.raises(MacOSError, match="already been closed or garbage collected"):
        ax.raw(0)


def test_macos_concurrent_first_use_launches_exactly_one_child(monkeypatch) -> None:
    import threading
    import time as time_module

    from macos_harness import agent as agent_module

    launch_count = 0
    launch_lock = threading.Lock()


    def _fake_launch(**kwargs: object) -> agent_module.AgentSession:
        nonlocal launch_count
        with launch_lock:
            launch_count += 1
        time_module.sleep(0.05)  # widen the race window
        return agent_module.AgentSession(process=_StubProcess(), client=_StubClient())

    monkeypatch.setattr(agent_module, "launch", _fake_launch)

    mac = MacOS(backend="native")
    results: list[Any] = []
    results_lock = threading.Lock()

    def _worker() -> None:
        client = mac._acquire_native()
        with results_lock:
            results.append(client)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)

    assert launch_count == 1
    assert len(results) == 8
    assert len({id(client) for client in results}) == 1


def test_native_backend_routes_list_apps_through_the_client(monkeypatch) -> None:
    client = _FakeNativeClient()
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)

    apps = mac.list_apps()

    assert apps == client.apps
    assert [call[0] for call in client.calls] == ["list_apps"]


def test_native_backend_routes_targeted_ax_search_and_interns_handles(
    monkeypatch,
) -> None:
    client = _FakeNativeClient()
    client.query_result = [
        {"role": "AXButton", "title": "Not Now"},
        {"role": "AXButton", "title": "Never"},
    ]
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 4242)

    matches = mac.ax_search(app="Chrome", text="N", limit=5, reset_elements=True)

    assert [match["role"] for match in matches] == ["AXButton", "AXButton"]
    assert [match["title"] for match in matches] == ["Not Now", "Never"]
    element_indices = [match["element_index"] for match in matches]
    assert element_indices == sorted(element_indices)
    assert len(set(element_indices)) == 2

    assert len(client.calls) == 1
    op, params = client.calls[0]
    assert op == "query"
    assert params["app_pid"] == 4242
    assert params["text"] == "N"
    assert params["limit"] == 5
    assert params["reset_elements"] is True


def test_native_search_for_a_role_without_a_search_key_works_at_default_bounds(
    monkeypatch,
) -> None:
    client = _FakeNativeClient()
    client.query_result = [
        {"role": "AXGroup", "description": "Explorer"},
        {"role": "AXHeading", "title": "Explorer"},
    ]
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 4242)

    matches = mac.ax.query("Explorer", app="Code", role="heading")

    assert [(match["role"], match["title"]) for match in matches] == [("AXHeading", "Explorer")]


def test_native_handles_share_the_monotonic_element_registry_with_local_elements(
    monkeypatch,
) -> None:
    client = _FakeNativeClient()
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 99)

    local_index = mac._remember_element(object())
    native_matches = mac.ax_search(app="Chrome", text="Save", reset_elements=False)
    native_index = native_matches[0]["element_index"]

    assert native_index > local_index
    assert mac._element(local_index) is not None
    assert mac._element(native_index) is not None

    mac._elements = {}
    with pytest.raises(MacOSError, match="Unknown element index"):
        mac._element(local_index)
    with pytest.raises(MacOSError, match="Unknown element index"):
        mac._element(native_index)


def test_subtree_search_on_a_native_handle_fails_explicitly(monkeypatch) -> None:
    from macos_harness.native import _NativeHandle

    client = _FakeNativeClient()
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    sentinel = _NativeHandle(client, 7, client.generation)
    index = mac._remember_element(sentinel)

    with pytest.raises(MacOSError, match="native agent handle"):
        mac.ax_search(element_index=index, text="anything")


def test_element_actions_route_through_the_native_handle_client(monkeypatch) -> None:
    from macos_harness.native import _NativeHandle

    client = _FakeNativeClient()
    mac = MacOS(backend="native")
    sentinel = _NativeHandle(client, 11, client.generation)
    index = mac._remember_element(sentinel)

    assert mac.get(index, "AXValue") == "value:AXValue"
    assert mac.get_attributes(index, ["AXRole", "AXTitle"]) == {
        "AXRole": "value:AXRole",
        "AXTitle": "value:AXTitle",
    }
    mac.set(index, "hello", attribute="AXValue")
    mac.perform_action(index, "press")

    assert [call[0] for call in client.calls] == [
        "get",
        "get_attributes",
        "set",
        "get_attributes",
        "get",
        "perform",
    ]
    assert client.calls[2][1] == {
        "handle": sentinel,
        "attribute": "AXValue",
        "value": "hello",
    }
    assert client.calls[5][1] == {"handle": sentinel, "action": "AXPress"}


def test_targeted_ax_press_dispatches_once_through_native_and_never_locally(
    monkeypatch,
) -> None:
    client = _FakeNativeClient()
    client.press_result = {"role": "AXButton", "title": "Not Now"}
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    stale_index = mac._remember_element(object())

    def _fail_wait(**kwargs: Any) -> None:
        raise AssertionError(
            "targeted native press must not call ax_wait (redundant traversal)"
        )

    def _fail_search(**kwargs: Any) -> None:
        raise AssertionError(
            "targeted native press must not call ax_search (redundant traversal)"
        )

    def _fail_perform(element_index: int, action: str) -> None:
        raise AssertionError("targeted native press must not also perform locally")

    monkeypatch.setattr(mac, "ax_wait", _fail_wait)
    monkeypatch.setattr(mac, "ax_search", _fail_search)
    monkeypatch.setattr(mac, "perform_action", _fail_perform)

    match = mac.ax_press(app="Chrome", text="Not Now")

    assert match["title"] == "Not Now"
    assert [call[0] for call in client.calls] == ["press"]
    with pytest.raises(MacOSError, match="Unknown element index"):
        mac._element(stale_index)


def test_auto_backend_falls_back_to_python_when_native_client_is_none(
    monkeypatch,
) -> None:
    client = _FakeNativeClient()
    mac = MacOS(backend="auto")
    monkeypatch.setattr(mac, "_acquire_native", lambda: None)
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_application_element", lambda pid, **kwargs: object())
    monkeypatch.setattr(
        macos_module.AS,
        "AXUIElementCopyParameterizedAttributeValue",
        lambda *args: (macos_module.AS.kAXErrorParameterizedAttributeUnsupported, None),
    )
    monkeypatch.setattr(
        mac,
        "_snapshot_tree",
        lambda *args, **kwargs: macos_module._TreeSnapshot(
            [{"element_index": 0, "depth": 0, "role": "AXApplication"}],
            node_cut=False,
            depth_cut=False,
            read_cut=False,
        ),
    )

    matches = mac.ax_search(app="Finder", text="whatever")

    assert matches == []
    assert matches.complete is True
    assert matches.visited == 1
    assert client.calls == []


def test_auto_backend_never_falls_back_after_a_request_is_dispatched(
    monkeypatch,
) -> None:
    client = _FakeNativeClient()

    def _boom(params: dict[str, JSONValue]) -> NativeQueryResult:
        raise MacOSError("agent-side failure")

    client.query = _boom  # type: ignore[method-assign]
    mac = MacOS(backend="auto")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)

    with pytest.raises(MacOSError, match="agent-side failure"):
        mac.ax_search(app="Finder", text="whatever")


def test_native_search_still_updates_last_app_for_later_local_calls(
    monkeypatch,
) -> None:
    client = _FakeNativeClient()
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    info = {
        "name": "Chrome",
        "bundle_id": "com.google.Chrome",
        "pid": 321,
        "path": "/Chrome",
    }
    monkeypatch.setattr(mac, "_resolve_app", lambda query: (object(), info))

    mac.ax_search(app="Chrome", text="Save")

    assert mac._last_app == info
    assert mac._pid(None) == 321


def test_ax_search_all_reraises_accessibility_permission_error_unwrapped(
    monkeypatch,
) -> None:
    mac = MacOS(backend="auto")
    info = {
        "name": "Finder",
        "bundle_id": "com.apple.finder",
        "pid": 111,
        "path": "/System/Library/CoreServices/Finder.app",
    }
    monkeypatch.setattr(mac, "_resolve_app", lambda query: (object(), info))

    def _boom(**kwargs: Any) -> list[dict[str, Any]]:
        raise AccessibilityPermissionError("Accessibility permission is required.")

    monkeypatch.setattr(mac, "ax_search", _boom)

    with pytest.raises(AccessibilityPermissionError):
        mac.ax_search_all(apps="Finder", text="Not Now")


def test_ax_search_all_still_wraps_non_permission_errors_when_strict(
    monkeypatch,
) -> None:
    mac = MacOS(backend="auto")
    info = {
        "name": "Finder",
        "bundle_id": "com.apple.finder",
        "pid": 111,
        "path": "/System/Library/CoreServices/Finder.app",
    }
    monkeypatch.setattr(mac, "_resolve_app", lambda query: (object(), info))

    def _boom(**kwargs: Any) -> list[dict[str, Any]]:
        raise MacOSError("agent-side failure")

    monkeypatch.setattr(mac, "ax_search", _boom)

    with pytest.raises(MacOSError, match="AX search failed for Finder"):
        mac.ax_search_all(apps="Finder", text="Not Now")


# ---------------------------------------------------------------------------
# Local-only smoke tests: real Swift agent, real Accessibility trust. Skip
# everywhere else. See bench/ax_smoke.py for repeated-query timing.
# ---------------------------------------------------------------------------


@pytest.mark.native
@pytest.mark.smoke
def test_query_parity_on_finder_bounded_fallback() -> None:
    """Local and native bounded-search fallbacks report the same node fields."""
    _require_trusted_native_agent()

    with MacOS(backend="python") as python_mac, MacOS(backend="native") as native_mac:
        try:
            python_matches = python_mac.ax.query(
                role="menu item", app="Finder", visible_only=False, limit=40
            )
        except MacOSError:
            pytest.skip("Finder menu bar was not queryable locally in this environment")
        if not python_matches:
            pytest.skip("Finder has no queryable menu items locally in this environment")
        try:
            native_matches = native_mac.ax.query(
                role="menu item", app="Finder", visible_only=False, limit=40
            )
        except MacOSError:
            pytest.skip("Finder menu bar was not queryable natively in this environment")
        if not native_matches:
            pytest.skip("Finder has no queryable menu items natively in this environment")

        def _field_names(matches: Sequence[Mapping[str, object]]) -> set[str]:
            names: set[str] = set()
            for match in matches:
                names.update(key for key in match if key != "element_index")
            return names

        assert _field_names(python_matches) == _field_names(native_matches)


# A small, real AppKit target app -- not an osascript dialog, which is not
# reliably a running NSApplication `_resolve_app` can bind to. It launches
# unable to come to the front, since an app that may takes the front at
# launch whenever the terminal that started it is in front; once launched
# it turns accessory, out of the Dock and Cmd+Tab, and is a genuine
# NSApplication with a genuine NSWindow and NSButton, discoverable and
# pressable through the same Accessibility APIs as any regular app.
# `orderFrontRegardless` shows the window without activating the helper.
# The button's target-action really flips its own title on press, so a
# round trip through AXPress is verified by an actual state change, not
# just a non-error return -- and it counts its own presses, encoding every
# press past the first into a distinct title ("harness-pressed-2", ...), so
# a second dispatch is something a test can observe rather than merely
# assume never happened.
_HARNESS_PROBE_HELPER = r'''
import os
import sys

from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSApplicationActivationPolicyProhibited,
    NSBackingStoreBuffered,
    NSBezelStyleRounded,
    NSButton,
    NSMakeRect,
    NSObject,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
)


_presses = 0


class _Target(NSObject):
    def applicationDidFinishLaunching_(self, notification):
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        _window.orderFrontRegardless()
        print(f"READY {os.getpid()}", flush=True)

    def pressed_(self, sender):
        global _presses
        _presses += 1
        if "remove" in sys.argv[1:]:
            sender.removeFromSuperview()
            return
        sender.setTitle_(
            "harness-pressed" if _presses == 1 else f"harness-pressed-{_presses}"
        )


def main():
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyProhibited)

    style = (
        NSWindowStyleMaskTitled
        | NSWindowStyleMaskClosable
        | NSWindowStyleMaskMiniaturizable
        | NSWindowStyleMaskResizable
    )
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(100.0, 100.0, 240.0, 120.0), style, NSBackingStoreBuffered, False
    )
    window.setTitle_("macos-harness-probe")

    button = NSButton.alloc().initWithFrame_(NSMakeRect(40.0, 40.0, 160.0, 32.0))
    button.setTitle_("harness-ok")
    button.setBezelStyle_(NSBezelStyleRounded)
    button.setEnabled_(True)

    target = _Target.alloc().init()
    button.setTarget_(target)
    button.setAction_("pressed:")

    window.contentView().addSubview_(button)

    # Keep strong references alive for the whole run -- not merely
    # implied by the still-active `main()` frame while `app.run()`
    # blocks, but explicit and unambiguous.
    global _window, _button, _target_ref
    _window, _button, _target_ref = window, button, target

    app.setDelegate_(target)
    app.run()


main()
'''


def _read_ready_line(proc: subprocess.Popen[str], *, timeout: float = 10.0) -> str:
    """Block on the probe helper's first stdout line, bounded by ``timeout``
    via a background reader thread -- a bare ``readline()`` has no timeout
    of its own and could hang forever if the helper never produces output.
    """
    result: queue.Queue[str] = queue.Queue(maxsize=1)

    def _reader() -> None:
        assert proc.stdout is not None
        result.put(proc.stdout.readline())

    threading.Thread(target=_reader, daemon=True).start()
    try:
        line = result.get(timeout=timeout)
    except queue.Empty:
        raise TimeoutError(
            f"harness probe helper (pid {proc.pid}) never printed READY "
            f"within {timeout}s"
        ) from None
    if not line:
        raise RuntimeError(
            f"harness probe helper (pid {proc.pid}) exited before printing "
            f"READY (returncode={proc.poll()})"
        )
    return line.strip()

@pytest.mark.native
@pytest.mark.smoke
def test_native_press_round_trip_without_activation() -> None:
    """A receipted ``mac.do.press`` on a background AppKit helper window
    never steals focus, and its button's target-action really fires: the
    title flips from "harness-ok" to "harness-pressed", confirmed by the
    operation's own ``Gone`` postcondition -- never by polling -- and the
    frontmost app is unchanged before and after.

    The receipt itself is the contract under test: a real dispatch
    (``acted``), a postcondition that actually confirmed the effect
    (``verified``/``changed``), the native agent named as the executor
    that carried it out, and a second identical call under the same
    ``once`` token replaying that exact receipt instead of pressing the
    button again -- which the helper's own press counter would otherwise
    expose as a "harness-pressed-2" title.
    """
    _require_trusted_native_agent()

    before = MacOS._frontmost_app()
    proc = subprocess.Popen(
        [sys.executable, "-c", _HARNESS_PROBE_HELPER],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        ready = _read_ready_line(proc)
        assert ready.startswith("READY "), f"unexpected helper output: {ready!r}"
        helper_pid = int(ready.split(" ", 1)[1])
        # One request for both calls: an at-most-once replay is only a
        # replay for a byte-identical canonical request, so a second call
        # site drifting by one argument would raise instead of replaying.
        request = {
            "app": helper_pid,
            "text": "harness-ok",
            "timeout": 20.0,
            "postcondition": gone("harness-ok"),
            "once": f"native-smoke-press-{helper_pid}",
        }

        with MacOS(backend="native") as mac:
            before_match = mac.ax.wait("harness-ok", app=helper_pid, timeout=10.0)
            old_title = mac.ax.get(before_match["element_index"], "AXTitle")

            receipt = mac.do.press(**request)

            after_match = mac.ax.wait("harness-pressed", app=helper_pid, timeout=10.0)
            new_title = mac.ax.get(after_match["element_index"], "AXTitle")

            replay = mac.do.press(**request)
            # A replay never reaches the agent at all, so `after_match`'s
            # handle -- which any real search would have invalidated --
            # is still live to read the final title through.
            final_title = mac.ax.get(after_match["element_index"], "AXTitle")

        assert receipt.op == "press"
        assert receipt.outcome is Outcome.DONE
        assert receipt.acted is Acted.YES
        assert receipt.changed is True
        assert receipt.verified is True
        assert receipt.executor is Executor.NATIVE
        assert receipt.backend == "native"
        assert receipt.once == request["once"]
        assert receipt.replayed is False
        assert receipt.error is None
        assert receipt.target["role"] == "AXButton"
        assert receipt.target["title"] == "harness-ok"
        assert receipt.target["app"]["pid"] == helper_pid

        assert old_title == "harness-ok"
        assert new_title == "harness-pressed"

        # Same token, same request: the finished receipt comes back off
        # the ledger, stamped as a replay and otherwise identical, and
        # the button was never pressed a second time.
        assert replay.replayed is True
        assert {**replay.to_json(), "replayed": False} == receipt.to_json()
        assert final_title == "harness-pressed"

        after = MacOS._frontmost_app()
        before_pid = before["pid"] if before else None
        after_pid = after["pid"] if after else None
        assert before_pid == after_pid
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.mark.native
@pytest.mark.smoke
@pytest.mark.parametrize("backend", ["python", "native"])
@pytest.mark.parametrize(
    ("disappear", "use_index"), [(False, False), (True, False), (True, True)]
)
def test_named_pointer_marks_the_semantic_target_in_a_screenshot(
    backend, disappear, use_index, tmp_path
) -> None:
    _require_trusted_native_agent()
    process = subprocess.Popen(
        [sys.executable, "-c", _HARNESS_PROBE_HELPER, "remove" if disappear else "keep"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        ready = _read_ready_line(process)
        pid = int(ready.split(" ", 1)[1])
        with MacOS(backend=backend, agent_id="research") as mac:
            target = mac.ax.wait("harness-ok", app=pid, timeout=20)
            frame = target["frame"]
            if use_index:
                mac.perform_action(target["element_index"])
            else:
                mac.ax.press(app=pid, text="harness-ok", timeout=20)
            if disappear:
                assert not mac.ax.query("harness-ok", app=pid)
            else:
                pressed = mac.ax.wait("harness-pressed", app=pid, timeout=10)
                assert mac.ax.get(pressed["element_index"], "AXTitle") == "harness-pressed"
            screenshot = mac.see(pid, path=tmp_path / "named-pointer.png", show_pointer=True)
            pointer = screenshot["virtual_pointer"]
            assert pointer is not None
            assert pointer["agent_id"] == "research"
            assert pointer["screen"] == {
                "x": frame["x"] + frame["width"] / 2,
                "y": frame["y"] + frame["height"] / 2,
            }
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()


# An AppKit app with no window, Dock icon, or activation: says "ready" once
# it has finished launching and stays up until killed.
_LATE_APP_SCRIPT = """\
from AppKit import NSApplication, NSApplicationActivationPolicyProhibited
from Foundation import NSDate, NSRunLoop

app = NSApplication.sharedApplication()
app.setActivationPolicy_(NSApplicationActivationPolicyProhibited)
app.finishLaunching()
print("ready", flush=True)
NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(30))
"""


@pytest.mark.native
@pytest.mark.smoke
def test_native_list_apps_sees_an_app_launched_after_the_first_read() -> None:
    """An app that starts after the agent first listed apps -- the process
    behind a permission dialog, say -- must appear in later native lists,
    or no all-apps sweep through the agent can ever reach it."""
    _require_native_agent()

    with MacOS(backend="native") as mac:
        mac.list_apps()
        late = subprocess.Popen(
            [sys.executable, "-c", _LATE_APP_SCRIPT], stdout=subprocess.PIPE, text=True
        )
        try:
            assert _read_ready_line(late) == "ready"
            deadline = time.monotonic() + 5
            while late.pid not in {app["pid"] for app in mac.list_apps()}:
                assert time.monotonic() < deadline, (
                    "an app launched after the agent's first list never appeared"
                )
                time.sleep(0.05)
        finally:
            late.kill()
            late.wait()


# A background AppKit app whose one button brings the app itself to the
# front, as an app that answers a press by activating does. It launches
# unable to come to the front, as `_HARNESS_PROBE_HELPER` does, so the
# press finds it behind another app and the focus guard has a change to
# report.
_SELF_ACTIVATING_HELPER = r'''
import os

from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSApplicationActivationPolicyProhibited,
    NSBackingStoreBuffered,
    NSButton,
    NSMakeRect,
    NSObject,
    NSWindow,
    NSWindowStyleMaskTitled,
)


class _Target(NSObject):
    def applicationDidFinishLaunching_(self, notification):
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        window.orderFrontRegardless()
        print(f"READY {os.getpid()}", flush=True)

    def pressed_(self, sender):
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)


app = NSApplication.sharedApplication()
app.setActivationPolicy_(NSApplicationActivationPolicyProhibited)
window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
    NSMakeRect(100.0, 100.0, 240.0, 120.0), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False
)
button = NSButton.alloc().initWithFrame_(NSMakeRect(40.0, 40.0, 160.0, 32.0))
button.setTitle_("harness-activate")
target = _Target.alloc().init()
button.setTarget_(target)
button.setAction_("pressed:")
window.contentView().addSubview_(button)
app.setDelegate_(target)
app.run()
'''


def _require_live_ax(backend: str) -> None:
    """Skip unless live smoke tests are on and ``backend`` holds trust."""
    if backend == "native":
        _require_trusted_native_agent()
    elif os.environ.get("MACOS_HARNESS_RUN_NATIVE_SMOKE") != "1":
        pytest.skip("set MACOS_HARNESS_RUN_NATIVE_SMOKE=1 to run live smoke tests")
    elif not macos_module.AS.AXIsProcessTrusted():
        pytest.skip("this process lacks Accessibility trust")


@pytest.mark.smoke
@pytest.mark.parametrize("backend", ["python", pytest.param("native", marks=pytest.mark.native)])
def test_press_reports_a_target_that_makes_itself_frontmost(backend: str) -> None:
    """A press whose target answers by coming to the front raises
    `FocusChangedError`, even as the first thing a fresh process does:
    the guard must compare the frontmost app before and after the press,
    not one reading taken at the process's first look."""
    _require_live_ax(backend)

    helper = subprocess.Popen(
        [sys.executable, "-c", _SELF_ACTIVATING_HELPER],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        helper_pid = int(_read_ready_line(helper).split(" ", 1)[1])
        with MacOS(backend=backend) as mac, pytest.raises(FocusChangedError, match="became frontmost"):
            mac.ax.press("harness-activate", app=helper_pid, role="button", timeout=10.0)
    finally:
        helper.kill()
        helper.wait()


_P = ParamSpec("_P")


def _recording_app_pids(
    search: Callable[Concatenate[MacOS, _P], SearchMatches],
) -> Callable[Concatenate[_SearchRecordingMac, _P], SearchMatches]:
    """Wrap ``MacOS.ax_search`` so the Mac lists every app it searches one by one."""

    def record(mac: _SearchRecordingMac, /, *args: _P.args, **kwargs: _P.kwargs) -> SearchMatches:
        pid = kwargs.get("app_pid")
        if isinstance(pid, int):
            mac.searched.append(pid)
        return search(mac, *args, **kwargs)

    return record


class _SearchRecordingMac(MacOS):
    """A real Mac that lists every app its sweeps search one by one."""

    def __init__(self, *, backend: str) -> None:
        super().__init__(backend=backend)
        self.searched: list[int] = []

    ax_search = _recording_app_pids(MacOS.ax_search)


# A background AppKit app whose one window is on screen. Unlike the
# helpers above it may take the front at launch: an app that launches
# unable to come to the front never gets its window on screen.
_WINDOW_HELPER = r'''
import os

from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackingStoreBuffered,
    NSMakeRect,
    NSWindow,
    NSWindowStyleMaskTitled,
)

app = NSApplication.sharedApplication()
app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
    NSMakeRect(100.0, 100.0, 240.0, 120.0), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False
)
window.orderFrontRegardless()
print(f"READY {os.getpid()}", flush=True)
app.run()
'''


def _wait_for_a_window_on_screen(pid: int) -> None:
    """Block until ``pid`` owns a window on screen: an app frozen before
    its run loop draws its window shows nothing."""
    deadline = time.monotonic() + 5
    with MacOS(backend="python") as mac:
        while not any(window["on_screen"] for window in mac.windows(pid)):
            assert time.monotonic() < deadline, f"pid {pid} never put a window on screen"
            time.sleep(0.05)


@pytest.mark.smoke
@pytest.mark.parametrize("backend", ["python", pytest.param("native", marks=pytest.mark.native)])
def test_all_apps_sweep_skips_a_frozen_app_and_still_finds_an_answering_one(backend: str) -> None:
    """An all-apps search finds the button of an app that answers. An app
    that cannot answer while it shows a window -- here one stopped
    mid-run -- is never searched on its own, so it costs the sweep no
    timeout of its own, and the sweep says it is incomplete rather than
    passing it for searched."""
    _require_live_ax(backend)

    helpers = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        for script in (_SELF_ACTIVATING_HELPER, _WINDOW_HELPER)
    ]
    try:
        answering, frozen = (int(_read_ready_line(helper).split(" ", 1)[1]) for helper in helpers)
        _wait_for_a_window_on_screen(frozen)
        os.kill(frozen, signal.SIGSTOP)
        with _SearchRecordingMac(backend=backend) as mac:
            found = mac.ax.query_all("harness-activate", role="button", limit=10)
        assert [match["app"]["pid"] for match in found] == [answering]
        assert found.complete is False
        assert found.unanswered >= 1
        assert answering in mac.searched
        assert frozen not in mac.searched
    finally:
        for helper in helpers:
            helper.kill()
            helper.wait()


class _HelperScopedMac(MacOS):
    """A real Mac whose all-apps sweeps reach only the given apps, so what
    a sweep reports rests on those apps alone."""

    def __init__(self, *, backend: str, pids: set[int]) -> None:
        super().__init__(backend=backend)
        self.pids = pids

    def _resolve_apps(self, selectors: tuple[str, ...] | None) -> list[dict[str, object]]:
        return [info for info in super()._resolve_apps(selectors) if info["pid"] in self.pids]


@pytest.mark.smoke
@pytest.mark.parametrize("backend", ["python", pytest.param("native", marks=pytest.mark.native)])
def test_on_screen_sweep_stays_complete_past_a_frozen_app_that_shows_nothing(backend: str) -> None:
    """A sweep of what is on screen loses nothing to an app that cannot
    answer but has no window on screen -- a stopped background process --
    so it still reports itself complete."""
    _require_live_ax(backend)

    answering = subprocess.Popen(
        [sys.executable, "-c", _SELF_ACTIVATING_HELPER],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    hidden = subprocess.Popen(
        [sys.executable, "-c", _LATE_APP_SCRIPT],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        answering_pid = int(_read_ready_line(answering).split(" ", 1)[1])
        assert _read_ready_line(hidden) == "ready"
        os.kill(hidden.pid, signal.SIGSTOP)
        with _HelperScopedMac(backend=backend, pids={answering_pid, hidden.pid}) as mac:
            found = mac.ax.query_all("harness-activate", role="button", limit=10)
        assert [match["app"]["pid"] for match in found] == [answering_pid]
        assert found.complete is True
        assert found.unanswered == 0
    finally:
        for helper in (answering, hidden):
            helper.kill()
            helper.wait()


# A background AppKit app with no window whose main menu holds one closed
# menu, and in it the item "harness-menu-entry".
_MENU_HELPER = r'''
import os

from AppKit import NSApplication, NSApplicationActivationPolicyAccessory, NSMenu, NSMenuItem

app = NSApplication.sharedApplication()
app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
top = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("harness-menu", None, "")
menu = NSMenu.alloc().initWithTitle_("harness-menu")
menu.addItemWithTitle_action_keyEquivalent_("harness-menu-entry", None, "")
top.setSubmenu_(menu)
main = NSMenu.alloc().initWithTitle_("main")
main.addItem_(top)
app.setMainMenu_(main)
print(f"READY {os.getpid()}", flush=True)
app.run()
'''


@pytest.mark.smoke
@pytest.mark.parametrize("backend", ["python", pytest.param("native", marks=pytest.mark.native)])
def test_a_search_for_what_is_on_screen_leaves_out_closed_menus_bar_one_for_menu_items(backend: str) -> None:
    """A closed menu's items are not on screen, so a search for what is on
    screen leaves them out -- in Safari they are most of the tree -- while
    a search for menu items, the one a menu command's press takes, still
    finds them."""
    _require_live_ax(backend)

    helper = subprocess.Popen(
        [sys.executable, "-c", _MENU_HELPER],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        pid = int(_read_ready_line(helper).split(" ", 1)[1])
        with _HelperScopedMac(backend=backend, pids={pid}) as mac:
            swept = mac.ax.query_all("harness-menu-entry", role="any", limit=10)
            scoped = mac.ax.query("harness-menu-entry", app=pid, role="any")
            items = mac.ax.query("harness-menu-entry", app=pid, role="menu item")
        for search in (swept, scoped):
            assert list(search) == []
            assert search.complete is True
        assert [match["title"] for match in items] == ["harness-menu-entry"]
    finally:
        helper.kill()
        helper.wait()


_STATIC_LABEL_HELPER = r'''
import os
from AppKit import (
    NSApplication, NSApplicationActivationPolicyAccessory,
    NSApplicationActivationPolicyProhibited, NSBackingStoreBuffered,
    NSMakeRect, NSObject, NSTextField, NSWindow, NSWindowStyleMaskTitled,
)

class Ready(NSObject):
    def applicationDidFinishLaunching_(self, notification):
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        window.orderFrontRegardless()
        print(f"READY {os.getpid()}", flush=True)

app = NSApplication.sharedApplication()
app.setActivationPolicy_(NSApplicationActivationPolicyProhibited)
window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
    NSMakeRect(120, 120, 460, 130), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False
)
for index, text in enumerate(("Finish the assistant redesign", "Pick a transcription model")):
    label = NSTextField.labelWithString_(text)
    label.setFrame_(NSMakeRect(20, 65 - index * 40, 410, 30))
    window.contentView().addSubview_(label)
target = Ready.alloc().init()
app.setDelegate_(target)
app.run()
'''


@pytest.mark.smoke
@pytest.mark.parametrize("backend", ["python", pytest.param("native", marks=pytest.mark.native)])
def test_wait_finds_visible_static_labels_without_returning_values(backend: str) -> None:
    _require_live_ax(backend)
    helper = subprocess.Popen(
        [sys.executable, "-c", _STATIC_LABEL_HELPER],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        pid = int(_read_ready_line(helper).split(" ", 1)[1])
        with MacOS(backend=backend) as mac:
            for text in ("Finish the assistant redesign", "Pick a transcription model"):
                found = mac.ax.wait(text, app=pid, timeout=2)
                assert found["role"] == "AXStaticText"
                assert found["pid"] == pid
                assert "value" not in found
    finally:
        helper.kill()
        helper.wait()


_CHANGING_LABEL_HELPER = r'''
import os
import sys
from AppKit import (
    NSApplication, NSApplicationActivationPolicyAccessory,
    NSApplicationActivationPolicyProhibited, NSBackingStoreBuffered,
    NSMakeRect, NSObject, NSTextField, NSTimer, NSWindow, NSWindowStyleMaskTitled,
)

class Ready(NSObject):
    def applicationDidFinishLaunching_(self, notification):
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        window.orderFrontRegardless()
        self.ticks = 0
        if sys.argv[1] == "busy":
            NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(1 / 60, self, "tick:", None, True)
        else:
            for delay, text in ((2.5, "Export finished"), (4.5, "Export archived")):
                NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(delay, self, "show:", text, False)
        print(f"READY {os.getpid()}", flush=True)

    def show_(self, timer):
        label.setStringValue_(timer.userInfo())

    def tick_(self, timer):
        self.ticks += 1
        label.setStringValue_(f"Exporting {self.ticks}")

app = NSApplication.sharedApplication()
app.setActivationPolicy_(NSApplicationActivationPolicyProhibited)
window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
    NSMakeRect(120, 120, 460, 90), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False
)
label = NSTextField.labelWithString_("Exporting")
label.setFrame_(NSMakeRect(20, 30, 410, 30))
window.contentView().addSubview_(label)
target = Ready.alloc().init()
app.setDelegate_(target)
app.run()
'''


@pytest.mark.smoke
def test_wait_sees_a_label_that_lasts_less_than_its_interval() -> None:
    """A wait in one app rests until the app reports a change, not out
    its interval: the label reads "Export finished" for two seconds,
    between searches six seconds apart, and the wait still sees it."""
    _require_live_ax("python")
    helper = subprocess.Popen(
        [sys.executable, "-c", _CHANGING_LABEL_HELPER, "once"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        pid = int(_read_ready_line(helper).split(" ", 1)[1])
        with MacOS() as mac:
            found = mac.ax.wait("Export finished", app=pid, timeout=8, interval=6)
        assert found["role"] == "AXStaticText"
        assert found["pid"] == pid
    finally:
        helper.kill()
        helper.wait()


@pytest.mark.smoke
def test_wait_searches_a_busy_app_at_most_twice_per_interval() -> None:
    """While the app keeps reporting changes, a rest still lasts half the
    interval, so a label that changes 60 times a second does not set the
    pace: a wait that searched after every change ran 73 to 94 searches
    here, and one that never woke early, 19."""
    _require_live_ax("python")
    helper = subprocess.Popen(
        [sys.executable, "-c", _CHANGING_LABEL_HELPER, "busy"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    timeout, interval = 2.0, 0.1
    try:
        pid = int(_read_ready_line(helper).split(" ", 1)[1])
        with MacOS() as mac, pytest.raises(MacOSError) as raised:
            mac.ax.wait("Export finished", app=pid, timeout=timeout, interval=interval)
        assert raised.value.code == ErrorCode.TIMEOUT
        assert raised.value.details["polls"] <= 2 + 2 * timeout / interval
    finally:
        helper.kill()
        helper.wait()


def test_native_press_retries_only_on_delayed_appearance(monkeypatch) -> None:
    """A native targeted press that finds no unique match yet -- the
    agent's own ``PressCoordinator`` always reports this as
    ``element.unknown`` before ``AXPress`` is ever dispatched -- is
    retried until the deadline, exactly mirroring the local ``ax_wait``
    retry shape instead of failing on the first empty search."""
    client = _FakeNativeClient()
    client.press_errors = [
        MacOSError(
            "AX press expected exactly one match for pid 55, found 0",
            code=ErrorCode.ELEMENT_UNKNOWN,
        ),
        MacOSError(
            "AX press expected exactly one match for pid 55, found 0",
            code=ErrorCode.ELEMENT_UNKNOWN,
        ),
    ]
    client.press_result = {"role": "AXButton", "title": "Not Now"}
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    match = mac.ax_press(app="Chrome", text="Not Now", timeout=1.0, interval=0.01)

    assert match["title"] == "Not Now"
    assert [call[0] for call in client.calls] == ["press", "press", "press"]


def test_native_press_gives_up_with_a_timeout_code_once_the_deadline_passes(
    monkeypatch,
) -> None:
    """A single ``element.unknown`` with ``timeout=0`` is promoted to a
    dedicated ``timeout`` error -- the same machine-readable outcome
    ``ax_wait`` reports for the local backend -- rather than surfacing
    the raw last search failure, and never retries past the deadline."""
    client = _FakeNativeClient()
    client.press_errors = [
        MacOSError(
            "AX press expected exactly one match for pid 55, found 0",
            code=ErrorCode.ELEMENT_UNKNOWN,
        ),
    ]
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    with pytest.raises(MacOSError, match="timed out") as exc_info:
        mac.ax_press(app="Chrome", text="Not Now", timeout=0, interval=0.01)

    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details["timeout"] == 0
    assert [call[0] for call in client.calls] == ["press"]  # timeout=0 still tries once


def test_native_strict_press_timeout_reports_which_bound_stopped_the_search(
    monkeypatch,
) -> None:
    """An exact press the agent could not prove unique -- one match from a
    search its node budget cut short -- is ``element.unknown`` with the
    agent's ``complete``/``visited`` beside it. The timeout keeps those so
    the caller knows to raise ``max_nodes`` rather than wait longer."""
    client = _FakeNativeClient()
    client.press_errors = [
        MacOSError(
            "AX press found one match for pid 55 but the search stopped "
            "before confirming it is unique",
            code=ErrorCode.ELEMENT_UNKNOWN,
            details={"complete": False, "visited": 300},
        ),
    ]
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    with pytest.raises(MacOSError, match="timed out") as exc_info:
        mac.ax_press(app="Chrome", title="Save", timeout=0, max_nodes=300)

    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details == {
        "timeout": 0,
        "pid": 55,
        "max_nodes": 300,
        "complete": False,
        "visited": 300,
        "reason": "deadline_exhausted_before_dispatch",
    }
    (_, params), = client.calls
    assert params["title"] == "Save"
    assert params["identifier"] is None
    assert params["description"] is None


def test_native_query_carries_exact_selectors_and_completeness(monkeypatch) -> None:
    """The agent does the exact matching, so the selectors must reach it
    on the wire, and its verdict on completeness must reach the caller."""
    client = _FakeNativeClient()
    client.query_result = [{"role": "AXButton", "title": "Save", "identifier": "_NS:9"}]
    client.query_complete = False
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 55)

    matches = mac.ax.query(app="Pages", identifier="_NS:9", description="Save it")

    (_, params), = client.calls
    assert params["text"] is None
    assert params["title"] is None
    assert params["identifier"] == "_NS:9"
    assert params["description"] == "Save it"
    assert [match["identifier"] for match in matches] == ["_NS:9"]
    assert matches.complete is False
    assert matches.visited == 1


def test_native_press_never_retries_after_a_possibly_applied_failure(monkeypatch) -> None:
    """Any native press failure other than a pre-dispatch
    ``element.unknown`` -- here ``focus.changed``, reported only after
    the agent's own ``AXPress`` already ran -- propagates immediately:
    retrying could fire the action a second time."""
    client = _FakeNativeClient()
    client.press_errors = [
        FocusChangedError("Process 55 became frontmost during AX press; stopped")
    ]
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    monkeypatch.setattr(
        macos_module.time,
        "sleep",
        lambda seconds: pytest.fail("must not retry a possibly-applied failure"),
    )

    with pytest.raises(FocusChangedError, match="became frontmost"):
        mac.ax_press(app="Chrome", text="Not Now", timeout=5.0)

    assert [call[0] for call in client.calls] == ["press"]


def test_native_press_never_retries_an_ambiguous_match(monkeypatch) -> None:
    """A native press whose search settles on more than one match is
    ``bad_request`` -- an ambiguous target, not an unknown one -- and
    retrying could never resolve it: the same search criteria will find
    the same matches again. Propagates on the very first call, exactly
    like ``focus.changed``, spending none of the caller's timeout."""
    client = _FakeNativeClient()
    client.press_errors = [
        MacOSError(
            "AX press expected exactly one match for pid 55, found 2 (ambiguous)",
            code=ErrorCode.BAD_REQUEST,
            details={"count": 2},
        )
    ]
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    monkeypatch.setattr(
        macos_module.time,
        "sleep",
        lambda seconds: pytest.fail("must not retry an ambiguous match"),
    )

    with pytest.raises(MacOSError, match="ambiguous") as exc_info:
        mac.ax_press(app="Chrome", text="Not Now", timeout=5.0)

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["count"] == 2
    assert [call[0] for call in client.calls] == ["press"]


def test_native_press_never_retries_a_nonpressable_match(monkeypatch) -> None:
    """A native press whose unique match has no ``AXPress`` action is
    ``unsupported_op``: the element was found just fine, and retrying
    the same search will find the same unpressable element again, so
    this also propagates on the very first call."""
    client = _FakeNativeClient()
    client.press_errors = [
        MacOSError(
            "AX press target does not expose AXPress; available actions: ['AXShowMenu']",
            code=ErrorCode.UNSUPPORTED_OP,
        )
    ]
    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    monkeypatch.setattr(
        macos_module.time,
        "sleep",
        lambda seconds: pytest.fail("must not retry a non-pressable match"),
    )

    with pytest.raises(MacOSError, match="does not expose AXPress") as exc_info:
        mac.ax_press(app="Chrome", text="Not Now", timeout=5.0)

    assert exc_info.value.code == ErrorCode.UNSUPPORTED_OP
    assert [call[0] for call in client.calls] == ["press"]


def test_ax_press_validates_timeout_and_interval_before_backend_dispatch(
    monkeypatch,
) -> None:
    """Timeout/interval validation happens once, before either backend
    branch runs -- native and local callers see the identical rejection
    without ever touching the native agent."""
    mac = MacOS(backend="native")
    monkeypatch.setattr(
        mac,
        "_acquire_native",
        lambda: pytest.fail("must not reach the native backend"),
    )

    with pytest.raises(MacOSError, match="timeout") as exc_info:
        mac.ax_press(app="Chrome", text="Not Now", timeout=-1)
    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == "timeout"

    with pytest.raises(MacOSError, match="interval") as exc_info:
        mac.ax_press(app="Chrome", text="Not Now", interval=0)
    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == "interval"


def test_native_press_does_not_restart_its_budget_after_acquiring_the_agent(monkeypatch) -> None:
    client = _FakeNativeClient()
    now = 10.0

    def acquire():
        nonlocal now
        now += 0.06
        return client

    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    monkeypatch.setattr(mac, "_acquire_native", acquire)
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: now)

    with pytest.raises(MacOSError, match="deadline") as error:
        mac.ax_press(app=55, title="Save", timeout=0.05)

    assert error.value.code == ErrorCode.TIMEOUT
    assert error.value.details["reason"] == "deadline_exhausted_before_dispatch"
    assert client.calls == []


def test_native_press_does_not_retry_after_sleep_exhausts_the_budget(monkeypatch) -> None:
    client = _FakeNativeClient()
    client.press_errors = [
        MacOSError("no unique match", code=ErrorCode.ELEMENT_UNKNOWN,
                   details={"complete": False, "visited": 20}),
    ]
    now = 10.0

    def sleep(seconds):
        nonlocal now
        now += seconds + 0.01

    mac = MacOS(backend="native")
    monkeypatch.setattr(mac, "_pid", lambda app: 55)
    monkeypatch.setattr(mac, "_acquire_native", lambda: client)
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: now)
    monkeypatch.setattr(macos_module.time, "sleep", sleep)

    with pytest.raises(MacOSError, match="deadline") as error:
        mac.ax_press(app=55, title="Save", timeout=0.05, interval=0.1)

    assert error.value.code == ErrorCode.TIMEOUT
    assert error.value.details["reason"] == "deadline_exhausted_before_dispatch"
    assert error.value.details["complete"] is False
    assert error.value.details["visited"] == 20
    assert [op for op, params in client.calls] == ["press"]


@pytest.mark.parametrize("slow_read", ["search", "frontmost"])
def test_local_press_cannot_act_after_observation_spends_the_budget(monkeypatch, slow_read) -> None:
    now = 10.0
    pressed = False

    def wait(**kwargs):
        nonlocal now
        if slow_read == "search":
            now += 0.06
        return {"element_index": 7, "app": {"pid": 55}}

    def frontmost():
        nonlocal now
        if slow_read == "frontmost":
            now += 0.06
        return {"pid": 99}

    def perform(element_index, action):
        nonlocal pressed
        pressed = True

    mac = MacOS(backend="python")
    monkeypatch.setattr(mac, "ax_wait", wait)
    monkeypatch.setattr(mac, "_frontmost_app", frontmost)
    monkeypatch.setattr(mac, "perform_action", perform)
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: now)

    with pytest.raises(MacOSError, match="deadline") as error:
        mac.ax_press(app=55, title="Save", timeout=0.05)

    assert error.value.code == ErrorCode.TIMEOUT
    assert error.value.details["reason"] == "deadline_exhausted_before_dispatch"
    assert pressed is False
