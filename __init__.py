"""cua-ssh — drive a remote cua-driver over SSH from Hermes' built-in computer_use toolset.

Registers one ``ComputerUseProvider`` named ``cua-ssh``. Select it in the profile config::

    computer_use:
      backend: cua-ssh

Settings (``plugins.entries.cua-ssh.settings``, or the environment variables):
  ssh_host     SSH destination: an alias from ~/.ssh/config or ``user@host`` (default ``mini``)
  driver_path  remote cua-driver binary (default ``cua-driver``)
  ssh_options  extra ssh flags, e.g. ``-p 2222 -i ~/.ssh/id_ed25519`` — trusted administrator input

Every call runs ``ssh ... '<driver_path>' call <tool> '<json>'`` on the remote machine and reads the
driver's JSON reply. The remote machine needs cua-driver installed and its Accessibility /
Screen Recording permissions granted. Hermes-side requirements: ``ssh`` on PATH and
``plugins.isolation: in_process`` (computer-use drivers always load in process).
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import uuid
from typing import Any, Callable, Optional

from hermes_sdk import Plugin
from hermes_sdk.providers import (
    ActionResult,
    CaptureResult,
    ComputerUseBackend,
    ComputerUseProvider,
    UIElement,
)

plugin = Plugin()

DEFAULT_SSH_HOST = "mini"
DEFAULT_DRIVER = "cua-driver"
_CALL_TIMEOUT = 90.0
_CAPTURE_TIMEOUT = 120.0
_MAX_ELEMENTS = 400
_HOST_RE = re.compile(r"^[A-Za-z0-9._@:\[\]-]+$")


class _DriverError(RuntimeError):
    pass


class _RemoteDriver:
    """One cua-driver command channel: ssh to the machine that owns the screen."""

    def __init__(self, host: str, driver: str, ssh_options: str = "") -> None:
        self.host = (host or "").strip()
        if not self.host or self.host.startswith("-") or not _HOST_RE.match(self.host):
            raise _DriverError(f"invalid ssh_host {host!r}: use an SSH alias or user@host")
        self.driver = (driver or DEFAULT_DRIVER).strip() or DEFAULT_DRIVER
        # ssh_options is administrator configuration (same trust as ~/.ssh/config); never model input.
        self.extra = shlex.split(ssh_options or "")
        self.session = f"hermes-cua-ssh-{uuid.uuid4().hex[:10]}"

    def _argv(self, remote: str) -> list[str]:
        return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *self.extra, self.host, remote]

    def call(self, tool: str, payload: Optional[dict[str, Any]] = None, *, timeout: float = _CALL_TIMEOUT) -> dict[str, Any]:
        body = dict(payload or {})
        body.setdefault("session", self.session)
        remote = f"{shlex.quote(self.driver)} call {shlex.quote(tool)} {shlex.quote(json.dumps(body))}"
        try:
            proc = subprocess.run(self._argv(remote), capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise _DriverError("`ssh` is not installed on this host") from exc
        except subprocess.TimeoutExpired as exc:
            raise _DriverError(f"cua-driver {tool} timed out after {timeout:.0f}s") from exc
        out, err = (proc.stdout or "").strip(), (proc.stderr or "").strip()
        start = min((i for i in (out.find("{"), out.find("[")) if i != -1), default=-1)
        data: Any = None
        if start != -1:
            try:
                data = json.loads(out[start:])
            except json.JSONDecodeError:
                data = None
        if isinstance(data, list):
            data = {"result": data}
        if isinstance(data, dict) and proc.returncode == 0:
            return data
        if isinstance(data, dict) and (data.get("refusal") or data.get("error") or data.get("ok") is False):
            return data  # driver answered with a structured refusal on a non-zero exit: keep its verdict
        detail = (err or out)[:300] or f"rc={proc.returncode}"
        raise _DriverError(f"cua-driver {tool} failed: {detail}")

    def ping(self) -> bool:
        """Cheap reachability probe: the driver's own ``manifest`` verb prints one JSON document."""
        remote = f"{shlex.quote(self.driver)} manifest"
        try:
            proc = subprocess.run(self._argv(remote), capture_output=True, text=True, timeout=20.0)
        except (FileNotFoundError, subprocess.TimeoutExpired, _DriverError):
            return False
        out = (proc.stdout or "").strip()
        return proc.returncode == 0 and out.startswith("{")


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _frame_center(attrs: dict[str, Any], width: int, height: int) -> Optional[tuple[int, int]]:
    """Window-local screenshot pixel centre of a captured element, when the driver gave a usable one."""
    frame = attrs.get("screenshot_frame")
    if not isinstance(frame, dict) or width <= 0 or height <= 0:
        return None
    try:
        fx, fy, fw, fh = (float(frame[k]) for k in ("x", "y", "w", "h"))
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (fx, fy, fw, fh)) or fw <= 0 or fh <= 0:
        return None
    cx, cy = math.floor(fx + fw / 2), math.floor(fy + fh / 2)
    if not (0 <= cx < width and 0 <= cy < height):
        return None
    return cx, cy


def _refusal(action: str, message: str, code: str, delivery_mode: Optional[str] = None) -> ActionResult:
    return ActionResult(ok=False, action=action, message=message, code=code, delivery_mode=delivery_mode)


def _structured_refusal(data: dict[str, Any]) -> Optional[tuple[str, str]]:
    """(code, message) when the driver answered with a structured refusal/error, else None."""
    refusal = data.get("refusal")
    if isinstance(refusal, dict) and refusal:
        return str(refusal.get("code") or "refused"), str(refusal.get("message") or data.get("summary") or "refused")
    if data.get("error") or data.get("ok") is False or data.get("status") == "refused":
        message = data.get("error") or data.get("message") or data.get("summary") or "refused"
        return str(data.get("code") or "refused"), str(message)[:400]
    return None


def _action_result(action: str, data: dict[str, Any], requested_mode: Optional[str] = None) -> ActionResult:
    refusal = _structured_refusal(data)
    if refusal is not None:
        code, message = refusal
        return ActionResult(ok=False, action=action, code=code, message=message, delivery_mode=requested_mode)
    delivery = data.get("delivery") if isinstance(data.get("delivery"), dict) else {}
    return ActionResult(
        ok=True,
        action=action,
        message=str(data.get("summary") or ""),
        effect=data.get("effect") if isinstance(data.get("effect"), str) else None,
        escalation=data.get("escalation") if isinstance(data.get("escalation"), dict) else None,
        path=str(data["path"]) if isinstance(data.get("path"), str) else (str(data["route"]) if data.get("route") else None),
        degraded=data.get("degraded") if isinstance(data.get("degraded"), bool) else None,
        verified=data.get("verified") if isinstance(data.get("verified"), bool) else None,
        delivery_mode=requested_mode or (delivery.get("mode") if isinstance(delivery.get("mode"), str) else None),
        meta={k: data[k] for k in ("next_call", "hint") if k in data},
    )


def _element_row(row: dict[str, Any], width: int, height: int) -> Optional[tuple[UIElement, dict[str, Any]]]:
    """Map one structured driver element row to a UIElement plus its addressing record."""
    if not isinstance(row, dict) or not isinstance(row.get("element_index"), int):
        return None
    index = row["element_index"]
    frame = row.get("frame") if isinstance(row.get("frame"), dict) else {}
    shot = row.get("screenshot_frame") if isinstance(row.get("screenshot_frame"), dict) else None
    label = row.get("label") if isinstance(row.get("label"), str) else (row.get("value") or "")
    token = row.get("element_token") if isinstance(row.get("element_token"), str) and row.get("element_token") else None
    attrs: dict[str, Any] = {"element_token": token}
    if shot is not None:
        attrs["screenshot_frame"] = shot
    if row.get("enabled") is False:
        attrs["enabled"] = False
    for key in ("parent_index", "depth"):
        if type(row.get(key)) is int and row[key] >= 0:
            attrs[key] = row[key]
    bounds = (_int(frame.get("x")), _int(frame.get("y")), _int(frame.get("w")), _int(frame.get("h")))
    element = UIElement(
        index=index,
        role=str(row.get("role") or ""),
        label=str(label)[:240],
        bounds=bounds,
        attributes=attrs,
        element_token=token,
    )
    record = {"token": token, "center": _frame_center(attrs, width, height),
              "role": element.role, "label": element.label, "bounds": bounds}
    return element, record


class SshCuaBackend(ComputerUseBackend):
    """ComputerUseBackend that drives cua-driver on another machine over SSH."""

    def __init__(self, host: str, driver: str, ssh_options: str = "") -> None:
        self.drv = _RemoteDriver(host, driver, ssh_options)
        self._elements: dict[int, dict[str, Any]] = {}
        self._last_target: Optional[dict[str, Any]] = None
        self._last_app: Optional[str] = None
        self._window_size: tuple[int, int] = (0, 0)
        self.capture_listing: list[dict[str, Any]] = []
        self.capture_page = None

    # -- lifecycle -------------------------------------------------------------------------

    def start(self) -> None:
        if not self.drv.ping():
            raise _DriverError(f"cua-driver not reachable on {self.drv.host!r} (ssh host / driver_path settings)")

    def stop(self) -> None:
        self._elements.clear()

    def is_available(self) -> bool:
        try:
            return shutil.which("ssh") is not None and bool(self.drv.host)
        except _DriverError:
            return False

    # -- target bookkeeping ----------------------------------------------------------------

    def _clear_target(self) -> None:
        self._elements = {}
        self._last_target = None
        self._last_app = None

    def _set_target(self, row: dict[str, Any]) -> None:
        self._last_target = {"pid": _int(row.get("pid")), "window_id": _int(row.get("window_id"))}
        self._last_app = str(row.get("app_name") or row.get("app") or "")
        self._elements = {}  # element indices/points describe the previous capture, never the new target

    def _windows(self) -> list[dict[str, Any]]:
        data = self.drv.call("list_windows", {})
        refusal = _structured_refusal(data)
        if refusal is not None:
            raise _DriverError(f"list_windows refused: {refusal[1]}")
        rows = data.get("windows")
        if not isinstance(rows, list):
            raise _DriverError("list_windows returned no windows array")
        return [r for r in rows if isinstance(r, dict) and r.get("pid") and r.get("window_id")]

    def _pick_window(self, rows: list[dict[str, Any]], app: Optional[str], pid: Optional[int],
                     window_id: Optional[int]) -> Optional[dict[str, Any]]:
        """Resolve the capture target. Explicit selectors fail closed; only an unqualified capture
        may fall back to the frontmost visible window."""
        if pid is not None and window_id is not None:
            for row in rows:
                if _int(row.get("pid")) == pid and _int(row.get("window_id")) == window_id:
                    return row
            return {"pid": pid, "window_id": window_id, "app_name": app or "", "title": ""}
        if pid is not None:
            matches = [r for r in rows if _int(r.get("pid")) == pid]
            if app:
                needle = app.strip().lower()
                matches = [r for r in matches if needle in str(r.get("app_name") or "").lower()]
            return matches[0] if matches else None
        if window_id is not None:
            matches = [r for r in rows if _int(r.get("window_id")) == window_id]
            return matches[0] if matches else None
        if app is not None:
            needle = app.strip().lower()
            if not needle:
                return None
            matches = [r for r in rows if needle in str(r.get("app_name") or "").lower()]
            on_screen = [r for r in matches if r.get("is_on_screen")]
            return on_screen[0] if on_screen else (matches[0] if matches else None)
        visible = [r for r in rows if r.get("is_on_screen")]
        return visible[0] if visible else (rows[0] if rows else None)

    def _element_record(self, action: str, index: Optional[int]) -> tuple[Optional[dict[str, Any]], Optional[ActionResult]]:
        if index is None:
            return None, None
        entry = self._elements.get(int(index))
        if entry is None:
            return None, _refusal(action, f"element {index} is not from the latest capture; capture again", "stale_element")
        return entry, None

    def _element_token(self, action: str, index: Optional[int]) -> tuple[Optional[str], Optional[ActionResult]]:
        entry, err = self._element_record(action, index)
        if err:
            return None, err
        if entry is None or not entry.get("token"):
            return None, _refusal(action, f"element {index} has no driver token; capture again", "no_element_token")
        return entry["token"], None

    # -- capture ---------------------------------------------------------------------------

    def _call_capture(self, tool: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = self.drv.call(tool, payload, timeout=_CAPTURE_TIMEOUT)
        refusal = _structured_refusal(data)
        if refusal is not None:
            raise _DriverError(f"{tool} refused: {refusal[1]}")
        return data

    def capture(self, mode: str = "som", app: Optional[str] = None, pid: Optional[int] = None,
                window_id: Optional[int] = None) -> CaptureResult:
        self._clear_target()
        self.capture_listing = []
        if app and app.strip().lower() in ("screen", "desktop"):
            data = self._call_capture("get_desktop_state", {})
            return CaptureResult(mode=mode, width=_int(data.get("screenshot_width")),
                                 height=_int(data.get("screenshot_height")),
                                 png_b64=data.get("screenshot_png_b64") if mode != "ax" else None,
                                 app="screen", window_title="full screen",
                                 image_mime_type=data.get("screenshot_mime_type"))
        rows = self._windows()
        self.capture_listing = rows
        target = self._pick_window(rows, app, pid, window_id)
        if target is None:
            raise _DriverError(f"no window matches {app!r} (app/pid/window_id selectors must match; list_windows found none)")
        want_pid, want_window = _int(target.get("pid")), _int(target.get("window_id"))
        data = self._call_capture("get_window_state", {
            "pid": want_pid,
            "window_id": want_window,
            "include_screenshot": mode != "ax",
            "include_accessibility_tree": mode != "vision",
            "tree_format": "elements",
            "max_elements": _MAX_ELEMENTS,
        })
        # The driver must echo the target it actually read; never install a target it did not confirm.
        if "pid" not in data or "window_id" not in data:
            raise _DriverError("get_window_state did not confirm the captured target (pid/window_id missing)")
        if _int(data.get("pid")) != want_pid or _int(data.get("window_id")) != want_window:
            raise _DriverError(f"get_window_state returned pid={data.get('pid')} window_id={data.get('window_id')} "
                               f"for requested pid={want_pid} window_id={want_window}")
        width, height = _int(data.get("screenshot_width")), _int(data.get("screenshot_height"))
        self._window_size = (width, height)
        self._set_target(target)
        elements: list[UIElement] = []
        for row in data.get("elements") or []:
            mapped = _element_row(row, width, height)
            if mapped is None:
                continue
            element, record = mapped
            element.app = str(target.get("app_name") or "")
            element.pid, element.window_id = want_pid, want_window
            elements.append(element)
            self._elements[element.index] = record
        return CaptureResult(
            mode=mode, width=width, height=height,
            png_b64=data.get("screenshot_png_b64") if mode != "ax" else None,
            elements=elements, app=str(target.get("app_name") or ""),
            window_title=str(data.get("window_title") or target.get("title") or ""),
            image_mime_type=data.get("screenshot_mime_type"), ax_max_elements=_MAX_ELEMENTS,
        )

    # -- input -----------------------------------------------------------------------------

    def _fence(self) -> None:
        fence = getattr(self, "input_fence", None)
        if callable(fence):
            fence()

    def _read_elements(self, pid: int, window_id: int, *, need_pixels: bool = False) -> dict[int, dict[str, Any]]:
        """Fresh element read of the same window, used to revalidate element addressing.

        ``need_pixels`` requests the screenshot-bearing read (tree-only reads carry no ``screenshot_frame``),
        which element drags need to place fresh coordinates."""
        data = self._call_capture("get_window_state", {
            "pid": pid, "window_id": window_id,
            "include_screenshot": bool(need_pixels), "include_accessibility_tree": True,
            "tree_format": "elements", "max_elements": _MAX_ELEMENTS,
        })
        if "pid" not in data or "window_id" not in data:
            raise _DriverError("revalidation read did not confirm the target (pid/window_id missing)")
        if _int(data.get("pid")) != pid or _int(data.get("window_id")) != window_id:
            raise _DriverError(f"revalidation read returned pid={data.get('pid')} window_id={data.get('window_id')} "
                               f"for requested pid={pid} window_id={window_id}")
        if need_pixels:
            width, height = _int(data.get("screenshot_width")), _int(data.get("screenshot_height"))
            if width > 0 and height > 0:
                self._window_size = (width, height)
        fresh: dict[int, dict[str, Any]] = {}
        for row in data.get("elements") or []:
            mapped = _element_row(row, self._window_size[0], self._window_size[1])
            if mapped is not None:
                element, record = mapped
                fresh[element.index] = record
        return fresh

    def _revalidate(self, action: str, indices: list[int], *, need_pixels: bool = False) -> Optional[ActionResult]:
        """Re-read the captured window and refuse an element whose role/label/bounds changed (foreground
        element input and pixel-translated element drags, where the driver has no token to check).
        A failed verification invalidates the whole capture: nothing from it may reach the driver again."""
        def fail(message: str, code: str) -> ActionResult:
            self._clear_target()
            return _refusal(action, message, code)

        if not self._last_target:
            return _refusal(action, "No active target: capture a window first.", "no_target")
        pid, window_id = self._last_target["pid"], self._last_target.get("window_id")
        if not window_id:
            return fail("No active window_id for element verification.", "no_target")
        try:
            fresh = self._read_elements(pid, window_id, need_pixels=need_pixels)
        except _DriverError as exc:
            return fail(str(exc), "verify_failed")
        for index in indices:
            old = self._elements.get(index)
            new = fresh.get(index)
            if old is None:
                return fail(f"element {index} is not from the latest capture; capture again", "stale_element")
            if new is None:
                return fail(f"element {index} is gone from the window; capture again", "element_changed")
            if (new["role"], new["label"], new["bounds"]) != (old["role"], old["label"], old["bounds"]):
                return fail(f"element {index} moved or changed since the capture; capture again", "element_changed")
            if not need_pixels and new.get("center") is None:
                new["center"] = old.get("center")  # same bounds: the earlier pixel point is still valid
            self._elements[index] = new
        return None

    def _run_input(self, tool: str, action: str, args: dict[str, Any],
                   delivery_mode: Optional[str], bring_to_front: bool,
                   prepare: Optional[Callable[[], Optional[ActionResult]]] = None) -> ActionResult:
        """Shared delivery path: validate mode, focus when separately approved, revalidate, fence, invoke."""
        if delivery_mode not in (None, "background", "foreground"):
            return _refusal(action, f"unknown delivery_mode {delivery_mode!r}", "bad_delivery_mode")
        if bring_to_front:
            if delivery_mode != "foreground":
                return _refusal(action, "bring_to_front requires delivery_mode='foreground'.", "bring_to_front_requires_foreground")
            if not self._last_target or not self._last_target.get("window_id"):
                return _refusal(action, "Capture an exact target before requesting persistent foreground focus.",
                                "bring_to_front_target_required")
        if delivery_mode == "foreground":
            args["delivery_mode"] = "foreground"
        fence = self._fence
        if bring_to_front:
            try:
                focus = _action_result("bring_to_front", self.drv.call("bring_to_front", {**self._last_target}))
            except _DriverError as exc:
                return _refusal(action, str(exc), "bring_to_front_failed")
            fence()
            if not focus.ok:
                return _refusal(action, focus.message or "bring_to_front was refused", focus.code or "bring_to_front_refused",
                                delivery_mode=delivery_mode)
        if prepare is not None:
            fence()
            err = prepare()
            if err is not None:
                return err
        fence()
        return _action_result(action, self.drv.call(tool, args), requested_mode=delivery_mode)

    def _target_base(self, action: str) -> tuple[Optional[ActionResult], dict[str, Any]]:
        if self._last_target is None or self._last_target.get("pid") is None:
            return _refusal(action, "No active target: capture a window first.", "no_target"), {}
        if not self._last_target.get("window_id"):
            return _refusal(action, "No active window_id: capture the window again.", "no_target"), {}
        return None, {"pid": self._last_target["pid"], "window_id": self._last_target["window_id"]}

    def click(self, *, element: Optional[int] = None, x: Optional[int] = None, y: Optional[int] = None,
              button: str = "left", click_count: int = 1, modifiers: Optional[list[str]] = None,
              delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("click")
        if refusal:
            return refusal
        if click_count not in (1, 2):
            return _refusal("click", f"unsupported click_count {click_count}; use 1 or 2", "unsupported_action")
        tool = "double_click" if click_count == 2 else "click"
        prepare = None
        if element is not None:
            token, err = self._element_token("click", element)
            if err:
                return err
            args["element_token"] = token
            if delivery_mode == "foreground":
                index = int(element)
                prepare = lambda: self._refresh_after_verify("click", args, index)  # noqa: E731
        elif x is not None and y is not None:
            args["x"], args["y"] = int(x), int(y)
        else:
            return _refusal("click", "click requires element= or x/y.", "missing_target")
        if button and button != "left":
            args["button"] = button
        if modifiers:
            args["modifier"] = list(modifiers)
        return self._run_input(tool, "click", args, delivery_mode, bring_to_front, prepare)

    def _refresh_after_verify(self, action: str, args: dict[str, Any], index: int) -> Optional[ActionResult]:
        err = self._revalidate(action, [index])
        if err is not None:
            return err
        entry = self._elements.get(index)
        if not entry or not entry.get("token"):
            return _refusal(action, f"element {index} has no driver token after revalidation", "no_element_token")
        args["element_token"] = entry["token"]
        return None

    def drag(self, *, from_element: Optional[int] = None, to_element: Optional[int] = None,
             from_xy: Optional[tuple[int, int]] = None, to_xy: Optional[tuple[int, int]] = None,
             button: str = "left", modifiers: Optional[list[str]] = None,
             delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("drag")
        if refusal:
            return refusal
        prepare: Optional[Callable[[], Optional[ActionResult]]] = None
        if from_xy is not None and to_xy is not None:
            args.update({"from_x": int(from_xy[0]), "from_y": int(from_xy[1]),
                         "to_x": int(to_xy[0]), "to_y": int(to_xy[1])})
        elif from_element is not None and to_element is not None:
            for index in (from_element, to_element):
                entry, err = self._element_record("drag", index)
                if err:
                    return err
                if entry is None or entry.get("center") is None:
                    return _refusal("drag", f"element {index} has no usable screenshot frame; capture again", "no_pixels")
            src, dst = int(from_element), int(to_element)

            def prepare() -> Optional[ActionResult]:  # pixels come from a fresh read, not a stale capture
                err = self._revalidate("drag", [src, dst], need_pixels=True)
                if err is not None:
                    return err
                for element, prefix in ((src, "from"), (dst, "to")):
                    center = self._elements[element].get("center")
                    if center is None:
                        return _refusal("drag", f"element {element} has no usable screenshot frame", "no_pixels")
                    args[f"{prefix}_x"], args[f"{prefix}_y"] = center
                return None
        else:
            return _refusal("drag", "drag requires from_element/to_element or from_coordinate/to_coordinate.", "missing_target")
        if button and button != "left":
            args["button"] = button
        if modifiers:
            args["modifier"] = list(modifiers)
        return self._run_input("drag", "drag", args, delivery_mode, bring_to_front, prepare)

    def scroll(self, *, direction: str, amount: int = 3, element: Optional[int] = None,
               x: Optional[int] = None, y: Optional[int] = None, modifiers: Optional[list[str]] = None,
               delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("scroll")
        if refusal:
            return refusal
        args.update({"direction": direction, "amount": int(amount)})
        prepare = None
        if element is not None:
            token, err = self._element_token("scroll", element)
            if err:
                return err
            args["element_token"] = token
            if delivery_mode == "foreground":
                index = int(element)
                prepare = lambda: self._refresh_after_verify("scroll", args, index)  # noqa: E731
        elif x is not None or y is not None:
            if x is not None:
                args["x"] = int(x)
            if y is not None:
                args["y"] = int(y)
        if modifiers:
            args["modifier"] = list(modifiers)
        return self._run_input("scroll", "scroll", args, delivery_mode, bring_to_front, prepare)

    def type_text(self, text: str, *, delivery_mode: Optional[str] = None,
                  bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("type")
        if refusal:
            return refusal
        args["text"] = text
        args["literal"] = True  # preserve the exact approved text, including markup
        return self._run_input("type_text", "type", args, delivery_mode, bring_to_front)

    def key(self, keys: str, *, delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("key")
        if refusal:
            return refusal
        parts = [p.strip() for p in str(keys).split("+") if p.strip()]
        if not parts:
            return _refusal("key", "key needs a key name", "missing_target")
        if len(parts) > 1:
            args["keys"] = parts  # hotkey: modifiers + key in one list
            return self._run_input("hotkey", "key", args, delivery_mode, bring_to_front)
        args["key"] = parts[0]
        return self._run_input("press_key", "key", args, delivery_mode, bring_to_front)

    def set_value(self, value: str, element: Optional[int] = None) -> ActionResult:
        token, err = self._element_token("set_value", element)
        if err:
            return err
        if token is None:
            return _refusal("set_value", "set_value needs an element index", "missing_target")
        refusal, args = self._target_base("set_value")
        if refusal:
            return refusal
        args.update({"element_token": token, "value": str(value)})
        return _action_result("set_value", self.drv.call("set_value", args))

    # -- discovery -------------------------------------------------------------------------

    def list_apps(self) -> list[dict[str, Any]]:
        data = self.drv.call("list_apps", {})
        refusal = _structured_refusal(data)
        if refusal is not None:
            raise _DriverError(f"list_apps refused: {refusal[1]}")
        apps = data.get("apps")
        if not isinstance(apps, list):
            raise _DriverError("list_apps returned no apps array")
        return [a for a in apps if isinstance(a, dict)]

    def list_windows(self) -> list[dict[str, Any]]:
        return self._windows()

    def focus_app(self, app: str, raise_window: bool = False) -> ActionResult:
        """Route later input to an app. Only raise the window when the caller asked for it."""
        rows = self._windows()
        needle = str(app or "").strip().lower()
        match = next((r for r in rows if needle and needle in str(r.get("app_name") or "").lower()), None)
        if match is None:
            return _refusal("focus_app", f"no window for app {app!r}", "app_not_found")
        if raise_window:
            try:
                data = self.drv.call("bring_to_front", {"pid": _int(match.get("pid")), "window_id": _int(match.get("window_id"))})
            except _DriverError as exc:
                return _refusal("focus_app", str(exc), "bring_to_front_failed")
            result = _action_result("focus_app", data)
            if not result.ok:
                return result
        else:
            result = ActionResult(ok=True, action="focus_app", message=f"targeted {match.get('app_name')!r} without raising")
        self._set_target(match)  # also drops element indices from the previous capture
        return result


def _settings(services: Any) -> dict[str, str]:
    def get(key: str, env: str, default: str) -> str:
        value = None
        if services is not None:
            try:
                value = services.settings.get(key)
            except Exception:  # noqa: BLE001 -- settings are optional; env/default still apply
                value = None
        if value is None:
            value = os.environ.get(env)
        return str(value).strip() if value not in (None, "") else default

    return {
        "ssh_host": get("ssh_host", "HERMES_CUA_SSH_HOST", DEFAULT_SSH_HOST),
        "driver_path": get("driver_path", "HERMES_CUA_SSH_DRIVER", DEFAULT_DRIVER),
        "ssh_options": get("ssh_options", "HERMES_CUA_SSH_OPTIONS", ""),
    }


class SshCuaProvider(ComputerUseProvider):
    name = "cua-ssh"
    display_name = "cua-driver over SSH (remote machine)"

    def __init__(self, services: Any = None) -> None:
        self._services = services
        self._cfg = _settings(services)

    def create_backend(self, *, permission_mode: str) -> ComputerUseBackend:
        return SshCuaBackend(self._cfg["ssh_host"], self._cfg["driver_path"], self._cfg["ssh_options"])

    def is_available(self) -> bool:
        try:
            return bool(self._cfg["ssh_host"]) and shutil.which("ssh") is not None
        except _DriverError:
            return False

    def doctor(self) -> Optional[int]:
        ok = _RemoteDriver(self._cfg["ssh_host"], self._cfg["driver_path"], self._cfg["ssh_options"]).ping()
        print(f"cua-ssh: ssh {self._cfg['ssh_host']} -> {self._cfg['driver_path']}: {'ok' if ok else 'unreachable'}")
        return 0 if ok else 1


def _build_provider(services: Any) -> SshCuaProvider:
    return SshCuaProvider(services)


plugin.provider(_build_provider)
