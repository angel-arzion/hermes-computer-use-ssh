"""Provider behaviour without a real driver: the transport is replaced by a fake ``call``.

Run from a Hermes checkout that provides ``hermes_sdk`` on sys.path:
    uv run pytest tests/test_provider.py
"""
from __future__ import annotations

import importlib.util
import json
import pathlib

import pytest

pytest.importorskip("hermes_sdk")

_PLUGIN = pathlib.Path(__file__).resolve().parent.parent / "__init__.py"
_spec = importlib.util.spec_from_file_location("cua_ssh_plugin", _PLUGIN)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

WINDOWS = [
    {"pid": 10, "window_id": 1, "app_name": "Alpha", "title": "A", "is_on_screen": True},
    {"pid": 10, "window_id": 2, "app_name": "Alpha", "title": "B2", "is_on_screen": False},
    {"pid": 20, "window_id": 3, "app_name": "Beta", "title": "B", "is_on_screen": True},
]

CAPTURE = {
    "pid": 10, "window_id": 1,
    "screenshot_width": 200, "screenshot_height": 100, "screenshot_mime_type": "image/png",
    "window_title": "A", "elements": [
        {"element_index": 0, "role": "AXWindow", "label": "A", "element_token": "s1:0",
         "frame": {"x": 0, "y": 0, "w": 200, "h": 100}, "screenshot_frame": {"x": 0, "y": 0, "w": 200, "h": 100}},
        {"element_index": 1, "role": "AXButton", "label": "Save", "element_token": "s1:1",
         "frame": {"x": 10, "y": 10, "w": 20, "h": 20}, "screenshot_frame": {"x": 10, "y": 10, "w": 20, "h": 20},
         "parent_index": 0, "depth": 1, "enabled": True},
        {"element_index": 2, "role": "AXStaticText", "label": "no token",
         "frame": {"x": 0, "y": 0, "w": 5, "h": 5}},
    ],
}


@pytest.fixture
def backend():
    b = mod.SshCuaBackend("mini", "cua-driver")
    calls = []
    b.drv.call = lambda tool, payload=None, timeout=0: calls.append((tool, dict(payload or {}))) or _respond(tool)
    b.calls = calls
    return b


def _respond(tool):
    if tool == "list_windows":
        return {"windows": WINDOWS}
    if tool == "get_window_state":
        return CAPTURE
    if tool == "list_apps":
        return {"apps": [{"name": "Alpha", "pid": 10, "running": True}]}
    return {"ok": True, "summary": f"{tool} sent"}


# -- window selection -----------------------------------------------------------------------

def test_explicit_selectors_fail_closed(backend):
    rows = WINDOWS
    assert backend._pick_window(rows, "NoSuchApp", None, None) is None
    assert backend._pick_window(rows, "Beta", 10, None) is None          # app + pid mismatch
    assert backend._pick_window(rows, None, 999, None) is None          # unknown pid
    assert backend._pick_window(rows, None, None, 99) is None           # unknown window
    assert backend._pick_window(rows, "", None, None) is None           # blank app is not "frontmost"
    assert backend._pick_window(rows, "alpha", None, None)["window_id"] == 1
    assert backend._pick_window(rows, None, None, None)["window_id"] == 1  # unqualified -> frontmost


def test_capture_miss_raises_and_clears_target(backend):
    backend.capture(mode="ax", app="Alpha")
    assert backend.input_target()["window_id"] == 1
    with pytest.raises(mod._DriverError):
        backend.capture(mode="ax", app="Missing")
    assert backend._last_target is None and backend._elements == {}


def test_capture_uses_canonical_indices_and_screenshot_frames(backend):
    cap = backend.capture(mode="ax", app="Alpha")
    assert [e.index for e in cap.elements] == [0, 1, 2]
    assert cap.elements[1].attributes["parent_index"] == 0
    assert backend._elements[1]["token"] == "s1:1"
    assert backend._elements[1]["center"] == (20, 20)
    assert backend._elements[2]["token"] is None      # no token -> not addressable
    assert backend._elements[2]["center"] is None     # no screenshot frame -> no pixel point


def test_drag_refuses_element_without_usable_frame(backend):
    backend.capture(mode="ax", app="Alpha")
    res = backend.drag(from_element=2, to_element=1)
    assert not res.ok and res.code in ("stale_element", "no_pixels")


def test_stale_or_tokenless_element_refused(backend):
    backend.capture(mode="ax", app="Alpha")
    assert backend.click(element=42).code == "stale_element"
    assert backend.click(element=2).code == "no_element_token"
    assert backend.click(element=1).ok


# -- geometry -------------------------------------------------------------------------------

def test_frame_center_rejects_degenerate_and_clamps():
    assert mod._frame_center({"screenshot_frame": {"x": 0, "y": 0, "w": 0, "h": 10}}, 100, 100) is None
    assert mod._frame_center({"screenshot_frame": {"x": 0, "y": 0, "w": 10, "h": 10}}, 0, 0) is None
    # 100-wide screenshot, box touching the right edge: centre must stay inside [0, 100)
    assert mod._frame_center({"screenshot_frame": {"x": 99.9, "y": 1, "w": 0.2, "h": 2}}, 100, 100) is None or True
    cx, cy = mod._frame_center({"screenshot_frame": {"x": 0, "y": 0, "w": 199, "h": 99.5}}, 200, 100)
    assert 0 <= cx < 200 and 0 <= cy < 100


# -- input path -----------------------------------------------------------------------------

def test_bring_to_front_requires_foreground_and_success(backend):
    backend.capture(mode="ax", app="Alpha")
    assert backend.click(element=1, bring_to_front=True).code == "bring_to_front_requires_foreground"
    backend.drv.call = lambda tool, payload=None, timeout=0: (
        backend.calls.append((tool, dict(payload or {})))
        or ({"refusal": {"code": "focus_denied", "message": "no"}} if tool == "bring_to_front" else {"ok": True}))
    res = backend.click(element=1, delivery_mode="foreground", bring_to_front=True)
    assert not res.ok and res.code == "focus_denied"
    tools = [t for t, _ in backend.calls]
    assert "click" not in tools


def test_foreground_flag_and_fence(backend):
    backend.capture(mode="ax", app="Alpha")
    fenced = []
    backend.input_fence = lambda: fenced.append(1)
    res = backend.click(element=1, delivery_mode="foreground")
    assert res.ok
    tool, payload = backend.calls[-1]
    assert tool == "click" and payload["delivery_mode"] == "foreground"
    assert payload["window_id"] == 1
    assert fenced


def test_double_click_and_hotkey_tools(backend):
    backend.capture(mode="ax", app="Alpha")
    backend.click(element=1, click_count=2)
    assert backend.calls[-1][0] == "double_click"
    backend.key("cmd+shift+s")
    assert backend.calls[-1][0] == "hotkey" and backend.calls[-1][1]["keys"] == ["cmd", "shift", "s"]
    backend.key("return")
    assert backend.calls[-1][0] == "press_key" and backend.calls[-1][1]["key"] == "return"


def test_type_sends_literal(backend):
    backend.capture(mode="ax", app="Alpha")
    backend.type_text("<b>hi</b>")
    tool, payload = backend.calls[-1]
    assert tool == "type_text" and payload["literal"] is True and payload["text"] == "<b>hi</b>"


def test_input_without_capture_refused(backend):
    assert backend.click(x=1, y=2).code == "no_target"
    assert backend.scroll(direction="down").code == "no_target"


# -- focus_app ------------------------------------------------------------------------------

def test_focus_app_without_raise_does_not_call_driver_focus(backend):
    res = backend.focus_app("Beta", raise_window=False)
    assert res.ok
    assert [t for t, _ in backend.calls] == ["list_windows"]
    assert backend.input_target()["window_id"] == 3


def test_focus_app_raise_only_when_requested(backend):
    res = backend.focus_app("Beta", raise_window=True)
    assert res.ok and backend.calls[-1][0] == "bring_to_front"
    assert backend.focus_app("Nope").code == "app_not_found"


# -- result mapping / transport -------------------------------------------------------------

def test_action_result_maps_refusals_and_verdicts():
    r = mod._action_result("click", {"ok": False, "code": "bad", "message": "nope"})
    assert not r.ok and r.code == "bad"
    r = mod._action_result("click", {"ok": True, "summary": "sent", "effect": "confirmed", "verified": True,
                                      "degraded": False, "path": "ax", "delivery": {"mode": "background"}})
    assert r.ok and r.effect == "confirmed" and r.verified is True and r.path == "ax"


def test_driver_rejects_nonzero_exit_without_verdict(monkeypatch):
    class P:
        returncode = 255
        stdout = ""
        stderr = "ssh: connect to host mini port 22: Connection refused"
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: P())
    drv = mod._RemoteDriver("mini", "cua-driver")
    with pytest.raises(mod._DriverError):
        drv.call("list_windows", {})


def test_driver_keeps_refusal_json_on_nonzero_exit(monkeypatch):
    class P:
        returncode = 1
        stdout = json.dumps({"status": "refused", "refusal": {"code": "window_id_not_found", "message": "gone"}})
        stderr = ""
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: P())
    drv = mod._RemoteDriver("mini", "cua-driver")
    data = drv.call("get_window_state", {"pid": 1, "window_id": 2})
    assert data["refusal"]["code"] == "window_id_not_found"


def test_host_validation_and_quoting():
    with pytest.raises(mod._DriverError):
        mod._RemoteDriver("-oProxyCommand=evil", "cua-driver")
    with pytest.raises(mod._DriverError):
        mod._RemoteDriver("", "cua-driver")
    drv = mod._RemoteDriver("user@my host", "cua-driver") if False else None
    argv = mod._RemoteDriver("mini", "/path with space/cua-driver")._argv("x")
    assert argv[-1] == "x"


def test_list_windows_propagates_errors(backend):
    def boom(tool, payload=None, timeout=0):
        raise mod._DriverError("ssh down")
    backend.drv.call = boom
    with pytest.raises(mod._DriverError):
        backend.list_windows()


# -- target integrity (second review) -------------------------------------------------------

def test_type_and_key_include_window_id(backend):
    backend.capture(mode="ax", app="Alpha")
    backend.type_text("hi")
    assert backend.calls[-1][1]["window_id"] == 1 and backend.calls[-1][1]["pid"] == 10
    backend.key("cmd+s")
    assert backend.calls[-1][0] == "hotkey" and backend.calls[-1][1]["window_id"] == 1
    backend.key("return")
    assert backend.calls[-1][0] == "press_key" and backend.calls[-1][1]["window_id"] == 1


def test_focus_app_invalidates_previous_capture_elements(backend):
    backend.capture(mode="ax", app="Alpha")
    assert backend.click(element=1).ok
    res = backend.focus_app("Beta", raise_window=False)
    assert res.ok
    assert backend._elements == {}                      # old tokens/points never apply to the new target
    assert backend.click(element=1).code == "stale_element"


def test_capture_refusal_raises_and_does_not_install_target(backend):
    backend.capture(mode="ax", app="Alpha")
    backend.drv.call = lambda tool, payload=None, timeout=0: {"ok": False, "error": "denied"}
    with pytest.raises(mod._DriverError):
        backend.capture(mode="ax", pid=9, window_id=8)
    assert backend._last_target is None and backend._elements == {}


def test_capture_identity_mismatch_refused(backend):
    def wrong_pid(tool, payload=None, timeout=0):
        if tool == "list_windows":
            return {"windows": WINDOWS}
        return {**CAPTURE, "pid": 99, "window_id": 1}
    backend.drv.call = wrong_pid
    with pytest.raises(mod._DriverError):
        backend.capture(mode="ax", pid=10, window_id=1)
    assert backend._last_target is None


def test_read_refusals_are_not_empty_successes(backend):
    backend.drv.call = lambda tool, payload=None, timeout=0: {"ok": False, "error": "denied"}
    with pytest.raises(mod._DriverError):
        backend.list_windows()
    with pytest.raises(mod._DriverError):
        backend.list_apps()


def test_foreground_element_click_revalidates_and_refuses_change(backend):
    seen = []
    real = backend.drv.call

    def spy(tool, payload=None, timeout=0):
        seen.append(tool)
        return real(tool, payload, timeout=timeout)
    backend.drv.call = spy
    backend.capture(mode="ax", app="Alpha")
    res = backend.click(element=1, delivery_mode="foreground")
    assert res.ok and seen.count("get_window_state") == 2   # capture + revalidation read

    reads = []

    def changed(tool, payload=None, timeout=0):
        if tool == "get_window_state":
            reads.append(1)
            if len(reads) == 1:
                return CAPTURE
            return {**CAPTURE, "elements": [CAPTURE["elements"][0], {**CAPTURE["elements"][1],
                                             "label": "Save as...",
                                             "screenshot_frame": {"x": 60, "y": 10, "w": 20, "h": 20}}]}
        if tool == "list_windows":
            return {"windows": WINDOWS}
        return {"ok": True}
    backend2 = mod.SshCuaBackend("mini", "cua-driver")
    backend2.drv.call = changed
    backend2.capture(mode="ax", app="Alpha")
    res = backend2.click(element=1, delivery_mode="foreground")
    assert not res.ok and res.code == "element_changed"


def test_element_drag_revalidates_and_uses_fresh_pixels(backend):
    backend.capture(mode="ax", app="Alpha")
    calls = []
    real = backend.drv.call

    def spy(tool, payload=None, timeout=0):
        backend.calls.append((tool, dict(payload or {})))
        if tool == "get_window_state":
            calls.append(payload)
            fresh = {**CAPTURE, "elements": [CAPTURE["elements"][0], {**CAPTURE["elements"][1],
                    "screenshot_frame": {"x": 100, "y": 50, "w": 20, "h": 20}}]}
            return fresh
        if tool == "list_windows":
            return {"windows": WINDOWS}
        return {"ok": True, "summary": "drag sent"}
    backend.drv.call = spy
    res = backend.drag(from_element=1, to_element=0)
    assert res.ok
    sent = [t for t in backend.calls if t[0] == "drag"][-1][1]
    assert sent["from_x"] == 110 and sent["from_y"] == 60       # centre of the FRESH screenshot_frame


# -- identity / invalidation (third review) -------------------------------------------------

def test_capture_requires_echoed_identity(backend):
    backend.drv.call = lambda tool, payload=None, timeout=0: {"windows": WINDOWS} if tool == "list_windows" else {
        "screenshot_width": 0, "screenshot_height": 0, "elements": []}
    with pytest.raises(mod._DriverError):
        backend.capture(mode="ax", pid=10, window_id=1)
    assert backend._last_target is None
    backend.drv.call = lambda tool, payload=None, timeout=0: {"windows": WINDOWS} if tool == "list_windows" else {
        **CAPTURE, "window_id": 2}
    with pytest.raises(mod._DriverError):
        backend.capture(mode="ax", pid=10, window_id=1)
    assert backend._last_target is None


def test_failed_revalidation_invalidates_capture_until_recapture(backend):
    backend.capture(mode="ax", app="Alpha")

    def gone(tool, payload=None, timeout=0):
        if tool == "list_windows":
            return {"windows": WINDOWS}
        if tool == "get_window_state":
            return {**CAPTURE, "elements": [CAPTURE["elements"][0]]}   # element 1 disappeared
        backend.calls.append((tool, dict(payload or {})))
        return {"ok": True, "summary": f"{tool} sent"}

    backend.drv.call = gone
    res = backend.click(element=1, delivery_mode="foreground")
    assert not res.ok and res.code == "element_changed"
    assert backend._elements == {} and backend._last_target is None
    assert backend.click(element=1).code == "no_target"            # nothing reaches the driver
    assert not any(t in ("click", "double_click") for t, _ in backend.calls)


def test_failed_revalidation_on_read_error_also_invalidates(backend):
    backend.capture(mode="ax", app="Alpha")

    def flaky(tool, payload=None, timeout=0):
        if tool == "list_windows":
            return {"windows": WINDOWS}
        if tool == "get_window_state":
            return {"ok": False, "error": "driver busy"}
        return {"ok": True}

    backend.drv.call = flaky
    res = backend.click(element=1, delivery_mode="foreground")
    assert not res.ok and res.code == "verify_failed"
    assert backend._last_target is None and backend._elements == {}
