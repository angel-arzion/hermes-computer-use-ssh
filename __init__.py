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
from typing import Any, Optional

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
    if not (math.isfinite(fx) and math.isfinite(fy) and fw > 0 and fh > 0):
        return None
    cx, cy = math.floor(fx + fw / 2), math.floor(fy + fh / 2)
    if not (0 <= cx < width and 0 <= cy < height):
        return None
    return cx, cy


def _refusal(action: str, message: str, code: str, delivery_mode: Optional[str] = None) -> ActionResult:
    return ActionResult(ok=False, action=action, message=message, code=code, delivery_mode=delivery_mode)


def _action_result(action: str, data: dict[str, Any], requested_mode: Optional[str] = None) -> ActionResult:
    refusal = data.get("refusal")
    if isinstance(refusal, dict) and refusal:
        return ActionResult(ok=False, action=action, code=str(refusal.get("code") or "refused"),
                             message=str(refusal.get("message") or data.get("summary") or "refused"),
                             delivery_mode=requested_mode)
    if data.get("error") or data.get("ok") is False or data.get("status") == "refused":
        return ActionResult(ok=False, action=action, code=str(data.get("code") or "refused"),
                             message=str(data.get("error") or data.get("message") or data.get("summary") or "refused")[:400],
                             delivery_mode=requested_mode)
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

    def _windows(self) -> list[dict[str, Any]]:
        data = self.drv.call("list_windows", {})
        rows = data.get("windows") if isinstance(data.get("windows"), list) else []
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

    def _element_token(self, action: str, index: Optional[int]) -> tuple[Optional[str], Optional[ActionResult]]:
        if index is None:
            return None, None
        entry = self._elements.get(int(index))
        if entry is None:
            return None, _refusal(action, f"element {index} is not from the latest capture; capture again", "stale_element")
        if not entry.get("token"):
            return None, _refusal(action, f"element {index} has no driver token; capture again", "no_element_token")
        return entry["token"], None

    def _point(self, action: str, element: Optional[int], xy: Optional[tuple[int, int]]) -> tuple[Optional[tuple[int, int]], Optional[ActionResult]]:
        if element is not None:
            entry = self._elements.get(int(element))
            if entry is None:
                return None, _refusal(action, f"element {element} is not from the latest capture; capture again", "stale_element")
            center = entry.get("center")
            if center is None:
                return None, _refusal(action, f"element {element} has no usable screenshot frame; capture again", "no_pixels")
            return center, None
        if xy is not None:
            return (int(xy[0]), int(xy[1])), None
        return None, _refusal(action, f"{action} needs an element or point", "missing_target")

    # -- capture ---------------------------------------------------------------------------

    def capture(self, mode: str = "som", app: Optional[str] = None, pid: Optional[int] = None,
                window_id: Optional[int] = None) -> CaptureResult:
        self._clear_target()
        self.capture_listing = []
        if app and app.strip().lower() in ("screen", "desktop"):
            data = self.drv.call("get_desktop_state", {}, timeout=_CAPTURE_TIMEOUT)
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
        params: dict[str, Any] = {
            "pid": _int(target.get("pid")),
            "window_id": _int(target.get("window_id")),
            "include_screenshot": mode != "ax",
            "include_accessibility_tree": mode != "vision",
            "tree_format": "elements",
            "max_elements": _MAX_ELEMENTS,
        }
        data = self.drv.call("get_window_state", params, timeout=_CAPTURE_TIMEOUT)
        width, height = _int(data.get("screenshot_width")), _int(data.get("screenshot_height"))
        self._window_size = (width, height)
        self._set_target(target)
        elements: list[UIElement] = []
        for row in data.get("elements") or []:
            if not isinstance(row, dict) or not isinstance(row.get("element_index"), int):
                continue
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
            element = UIElement(
                index=index,
                role=str(row.get("role") or ""),
                label=str(label)[:240],
                bounds=(_int(frame.get("x")), _int(frame.get("y")), _int(frame.get("w")), _int(frame.get("h"))),
                app=str(target.get("app_name") or ""),
                pid=_int(target.get("pid")),
                window_id=_int(target.get("window_id")),
                attributes=attrs,
                element_token=token,
            )
            elements.append(element)
            self._elements[index] = {"token": token, "center": _frame_center(attrs, width, height)}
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

    def _run_input(self, tool: str, action: str, args: dict[str, Any],
                   delivery_mode: Optional[str], bring_to_front: bool) -> ActionResult:
        """Shared delivery path: validate mode, focus when separately approved, fence, invoke."""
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
        fence()
        return _action_result(action, self.drv.call(tool, args), requested_mode=delivery_mode)

    def _target_base(self, action: str, *, need_window: bool = True) -> tuple[Optional[ActionResult], dict[str, Any]]:
        if self._last_target is None or self._last_target.get("pid") is None:
            return _refusal(action, "No active target: capture a window first.", "no_target"), {}
        args: dict[str, Any] = {"pid": self._last_target["pid"]}
        if need_window and self._last_target.get("window_id"):
            args["window_id"] = self._last_target["window_id"]
        return None, args

    def click(self, *, element: Optional[int] = None, x: Optional[int] = None, y: Optional[int] = None,
              button: str = "left", click_count: int = 1, modifiers: Optional[list[str]] = None,
              delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("click")
        if refusal:
            return refusal
        tool = "double_click" if click_count == 2 else "click"
        if click_count not in (1, 2):
            return _refusal("click", f"unsupported click_count {click_count}; use 1 or 2", "unsupported_action")
        if element is not None:
            token, err = self._element_token("click", element)
            if err:
                return err
            args["element_token"] = token
        elif x is not None and y is not None:
            args["x"], args["y"] = int(x), int(y)
        else:
            return _refusal("click", "click requires element= or x/y.", "missing_target")
        if button and button != "left":
            args["button"] = button
        if modifiers:
            args["modifier"] = list(modifiers)
        return self._run_input(tool, "click", args, delivery_mode, bring_to_front)

    def drag(self, *, from_element: Optional[int] = None, to_element: Optional[int] = None,
             from_xy: Optional[tuple[int, int]] = None, to_xy: Optional[tuple[int, int]] = None,
             button: str = "left", modifiers: Optional[list[str]] = None,
             delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("drag")
        if refusal:
            return refusal
        if from_xy is not None and to_xy is not None:
            src, dst = (int(from_xy[0]), int(from_xy[1])), (int(to_xy[0]), int(to_xy[1]))
        elif from_element is not None and to_element is not None:
            src, err = self._point("drag", from_element, None)
            if err:
                return err
            dst, err = self._point("drag", to_element, None)
            if err:
                return err
        else:
            return _refusal("drag", "drag requires from_element/to_element or from_coordinate/to_coordinate.", "missing_target")
        args.update({"from_x": src[0], "from_y": src[1], "to_x": dst[0], "to_y": dst[1]})
        if button and button != "left":
            args["button"] = button
        if modifiers:
            args["modifier"] = list(modifiers)
        return self._run_input("drag", "drag", args, delivery_mode, bring_to_front)

    def scroll(self, *, direction: str, amount: int = 3, element: Optional[int] = None,
               x: Optional[int] = None, y: Optional[int] = None, modifiers: Optional[list[str]] = None,
               delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("scroll")
        if refusal:
            return refusal
        args.update({"direction": direction, "amount": int(amount)})
        if element is not None:
            token, err = self._element_token("scroll", element)
            if err:
                return err
            args["element_token"] = token
        elif x is not None or y is not None:
            if x is not None:
                args["x"] = int(x)
            if y is not None:
                args["y"] = int(y)
        if modifiers:
            args["modifier"] = list(modifiers)
        return self._run_input("scroll", "scroll", args, delivery_mode, bring_to_front)

    def type_text(self, text: str, *, delivery_mode: Optional[str] = None,
                  bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("type", need_window=False)
        if refusal:
            return refusal
        args["text"] = text
        args["literal"] = True  # preserve the exact approved text, including markup
        return self._run_input("type_text", "type", args, delivery_mode, bring_to_front)

    def key(self, keys: str, *, delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        refusal, args = self._target_base("key", need_window=False)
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
        apps = data.get("apps") if isinstance(data.get("apps"), list) else []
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
        self._set_target(match)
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
