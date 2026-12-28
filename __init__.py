"""cua-ssh — drive a remote cua-driver over SSH from Hermes' built-in computer_use toolset.

Registers one ``ComputerUseProvider`` named ``cua-ssh``. Select it in the profile config::

    computer_use:
      backend: cua-ssh

Settings (``plugins.entries.cua-ssh.settings``, or the plugin's own config):
  ssh_host    SSH destination: local alias or ``user@host`` (default ``mini``)
  driver_path remote cua-driver binary (default ``cua-driver``)
  ssh_options extra ssh flags, e.g. ``-p 2222 -i ~/.ssh/id_ed25519``

Every call runs ``ssh ... '<driver_path>' call <tool> '<json>'`` on the remote machine and reads
the driver's JSON reply. The remote machine needs cua-driver installed and its Accessibility /
Screen Recording permissions granted. Hermes-side requirements: ``ssh`` on PATH and
``plugins.isolation: in_process`` (computer-use drivers always load in process).
"""

from __future__ import annotations

import json
import os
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


class _DriverError(RuntimeError):
    pass


class _RemoteDriver:
    """One cua-driver command channel: ssh to the machine that owns the screen."""

    def __init__(self, host: str, driver: str, ssh_options: str = "") -> None:
        self.host = host.strip()
        self.driver = driver.strip() or DEFAULT_DRIVER
        self.extra = shlex.split(ssh_options or "")
        self.session = f"hermes-cua-ssh-{uuid.uuid4().hex[:10]}"

    def _argv(self, tool: str, payload: dict[str, Any]) -> list[str]:
        remote = f"{self.driver} call {shlex.quote(tool)} {shlex.quote(json.dumps(payload))}"
        return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *self.extra, self.host, remote]

    def call(self, tool: str, payload: Optional[dict[str, Any]] = None, *, timeout: float = _CALL_TIMEOUT) -> dict[str, Any]:
        body = dict(payload or {})
        body.setdefault("session", self.session)
        try:
            proc = subprocess.run(self._argv(tool, body), capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise _DriverError("`ssh` is not installed on this host") from exc
        except subprocess.TimeoutExpired as exc:
            raise _DriverError(f"cua-driver {tool} timed out after {timeout:.0f}s") from exc
        out, err = (proc.stdout or "").strip(), (proc.stderr or "").strip()
        start = min((i for i in (out.find("{"), out.find("[")) if i != -1), default=-1)
        if start != -1:
            try:
                data = json.loads(out[start:])
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict):
                return data
            if data is not None:
                return {"result": data}
        detail = (err or out)[:300] or f"rc={proc.returncode}"
        raise _DriverError(f"cua-driver {tool} failed: {detail}")

    def ping(self) -> bool:
        """Cheap reachability probe: the driver's own ``manifest`` verb prints one JSON document."""
        remote = f"{self.driver} manifest"
        try:
            proc = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                   *self.extra, self.host, remote], capture_output=True, text=True, timeout=20.0)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False
        out = (proc.stdout or "").strip()
        return proc.returncode == 0 and out.startswith("{")


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _frame_center(attrs: dict[str, Any], width: int, height: int) -> Optional[tuple[int, int]]:
    """Window-local screenshot pixel centre of a captured element, when the driver gave one."""
    frame = attrs.get("screenshot_frame")
    if not isinstance(frame, dict):
        return None
    try:
        cx = float(frame["x"]) + float(frame["w"]) / 2
        cy = float(frame["y"]) + float(frame["h"]) / 2
    except (KeyError, TypeError, ValueError):
        return None
    if (width > 0 and not 0 <= cx < width) or (height > 0 and not 0 <= cy < height):
        return None
    return round(cx), round(cy)


def _action_result(action: str, data: dict[str, Any]) -> ActionResult:
    refusal = data.get("refusal")
    if isinstance(refusal, dict) and refusal:
        return ActionResult(ok=False, action=action, code=str(refusal.get("code") or "refused"),
                             message=str(refusal.get("message") or data.get("summary") or "refused"))
    if data.get("error"):
        return ActionResult(ok=False, action=action, message=str(data["error"])[:400])
    if data.get("status") == "refused":
        return ActionResult(ok=False, action=action, code="refused",
                             message=str(data.get("message") or data.get("summary") or "refused"))
    delivery = data.get("delivery") if isinstance(data.get("delivery"), dict) else {}
    return ActionResult(
        ok=True,
        action=action,
        message=str(data.get("summary") or ""),
        effect=data.get("effect") if isinstance(data.get("effect"), str) else None,
        escalation=data.get("escalation") if isinstance(data.get("escalation"), dict) else None,
        path=str(data["route"]) if data.get("route") else None,
        delivery_mode=delivery.get("mode"),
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
        return bool(self.drv.host) and shutil.which("ssh") is not None

    # -- target bookkeeping ----------------------------------------------------------------

    def _set_target(self, row: dict[str, Any]) -> None:
        self._last_target = {"pid": _int(row.get("pid")), "window_id": _int(row.get("window_id"))}
        self._last_app = str(row.get("app_name") or row.get("app") or "")

    def _windows(self) -> list[dict[str, Any]]:
        data = self.drv.call("list_windows", {})
        rows = data.get("windows") if isinstance(data.get("windows"), list) else []
        return [r for r in rows if isinstance(r, dict) and r.get("pid") and r.get("window_id")]

    def _pick_window(self, rows: list[dict[str, Any]], app: Optional[str], pid: Optional[int],
                     window_id: Optional[int]) -> Optional[dict[str, Any]]:
        if pid is not None and window_id is not None:
            for row in rows:
                if _int(row.get("pid")) == pid and _int(row.get("window_id")) == window_id:
                    return row
            return {"pid": pid, "window_id": window_id, "app_name": app or "", "title": ""}
        if pid is not None:
            for row in rows:
                if _int(row.get("pid")) == pid:
                    return row
        if app:
            needle = app.strip().lower()
            matches = [r for r in rows if needle in str(r.get("app_name") or "").lower()]
            on_screen = [r for r in matches if r.get("is_on_screen")]
            if on_screen:
                return on_screen[0]
            if matches:
                return matches[0]
        if window_id is not None:
            for row in rows:
                if _int(row.get("window_id")) == window_id:
                    return row
        visible = [r for r in rows if r.get("is_on_screen")]
        return visible[0] if visible else (rows[0] if rows else None)

    def _element(self, index: Optional[int]) -> tuple[Optional[dict[str, Any]], Optional[ActionResult]]:
        if index is None:
            return None, None
        entry = self._elements.get(int(index))
        if entry is None:
            return None, ActionResult(ok=False, action="element", code="stale_element",
                                      message=f"element {index} is not from the latest capture; capture again")
        return entry, None

    def _deliver(self, payload: dict[str, Any], delivery_mode: Optional[str], bring_to_front: bool) -> None:
        if delivery_mode:
            payload["delivery_mode"] = delivery_mode
        if bring_to_front and self._last_target:
            self.drv.call("bring_to_front", {**self._last_target})
            payload.pop("delivery_mode", None)

    # -- capture ---------------------------------------------------------------------------

    def capture(self, mode: str = "som", app: Optional[str] = None, pid: Optional[int] = None,
                window_id: Optional[int] = None) -> CaptureResult:
        self.capture_listing = []
        if app and app.strip().lower() in ("screen", "desktop"):
            data = self.drv.call("get_desktop_state", {}, timeout=_CAPTURE_TIMEOUT)
            self._elements = {}
            return CaptureResult(mode=mode, width=_int(data.get("screenshot_width")),
                                 height=_int(data.get("screenshot_height")),
                                 png_b64=data.get("screenshot_png_b64") if mode != "ax" else None,
                                 app="screen", window_title="full screen",
                                 image_mime_type=data.get("screenshot_mime_type"))
        rows = self._windows()
        self.capture_listing = rows
        target = self._pick_window(rows, app, pid, window_id)
        if target is None:
            raise _DriverError("no matching window (list_windows returned none)")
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
        self._elements = {}
        elements: list[UIElement] = []
        for number, row in enumerate(data.get("elements") or [], start=1):
            if not isinstance(row, dict):
                continue
            frame = row.get("frame") if isinstance(row.get("frame"), dict) else {}
            shot = row.get("screenshot_frame") if isinstance(row.get("screenshot_frame"), dict) else None
            label = row.get("label") or row.get("value") or row.get("title") or ""
            attrs: dict[str, Any] = {
                "element_token": row.get("element_token"),
                "enabled": row.get("enabled"),
                "actions": row.get("actions"),
                "parent_index": row.get("parent_index"),
                "depth": row.get("depth"),
            }
            if shot is not None:
                attrs["screenshot_frame"] = shot
            element = UIElement(
                index=number,
                role=str(row.get("role") or ""),
                label=str(label)[:240],
                bounds=(_int(frame.get("x")), _int(frame.get("y")), _int(frame.get("w")), _int(frame.get("h"))),
                app=str(target.get("app_name") or ""),
                pid=_int(target.get("pid")),
                window_id=_int(target.get("window_id")),
                attributes=attrs,
                element_token=str(row["element_token"]) if row.get("element_token") else None,
            )
            elements.append(element)
            self._elements[number] = {"token": element.element_token, "center": _frame_center(attrs, width, height)}
        return CaptureResult(
            mode=mode, width=width, height=height,
            png_b64=data.get("screenshot_png_b64") if mode != "ax" else None,
            elements=elements, app=str(target.get("app_name") or ""),
            window_title=str(data.get("window_title") or target.get("title") or ""),
            image_mime_type=data.get("screenshot_mime_type"), ax_max_elements=_MAX_ELEMENTS,
        )

    # -- input -----------------------------------------------------------------------------

    def _act(self, tool: str, action: str, payload: dict[str, Any]) -> ActionResult:
        if self._last_target:
            payload.setdefault("pid", self._last_target["pid"])
        return _action_result(action, self.drv.call(tool, payload))

    def click(self, *, element: Optional[int] = None, x: Optional[int] = None, y: Optional[int] = None,
              button: str = "left", click_count: int = 1, modifiers: Optional[list[str]] = None,
              delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        payload: dict[str, Any] = {}
        if element is not None:
            entry, err = self._element(element)
            if err:
                return err
            payload["element_token"] = entry["token"]
        elif x is not None and y is not None:
            payload["x"], payload["y"] = int(x), int(y)
        else:
            return ActionResult(ok=False, action="click", message="click needs an element or x,y")
        if button and button != "left":
            payload["button"] = button
        if click_count and click_count > 1:
            payload["count"] = int(click_count)
        if modifiers:
            payload["modifier"] = list(modifiers)
        self._deliver(payload, delivery_mode, bring_to_front)
        return self._act("click", "click", payload)

    def _point(self, element: Optional[int], xy: Optional[tuple[int, int]]) -> tuple[Optional[tuple[int, int]], Optional[ActionResult]]:
        if element is not None:
            entry, err = self._element(element)
            if err:
                return None, err
            if entry.get("center") is None:
                return None, ActionResult(ok=False, action="point", code="no_pixels",
                                          message=f"element {element} has no screenshot frame; capture first")
            return entry["center"], None
        return (int(xy[0]), int(xy[1])) if xy else (None, None), None

    def drag(self, *, from_element: Optional[int] = None, to_element: Optional[int] = None,
             from_xy: Optional[tuple[int, int]] = None, to_xy: Optional[tuple[int, int]] = None,
             button: str = "left", modifiers: Optional[list[str]] = None,
             delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        src, err = self._point(from_element, from_xy)
        if err:
            return err
        dst, err = self._point(to_element, to_xy)
        if err:
            return err
        if not src or not dst:
            return ActionResult(ok=False, action="drag", message="drag needs two points or elements")
        payload: dict[str, Any] = {"from_x": src[0], "from_y": src[1], "to_x": dst[0], "to_y": dst[1]}
        if button and button != "left":
            payload["button"] = button
        if modifiers:
            payload["modifier"] = list(modifiers)
        self._deliver(payload, delivery_mode, bring_to_front)
        return self._act("drag", "drag", payload)

    def scroll(self, *, direction: str, amount: int = 3, element: Optional[int] = None,
               x: Optional[int] = None, y: Optional[int] = None, modifiers: Optional[list[str]] = None,
               delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        payload: dict[str, Any] = {"direction": direction, "amount": int(amount)}
        if element is not None:
            entry, err = self._element(element)
            if err:
                return err
            payload["element_token"] = entry["token"]
        elif x is not None or y is not None:
            if x is not None:
                payload["x"] = int(x)
            if y is not None:
                payload["y"] = int(y)
        if modifiers:
            payload["modifier"] = list(modifiers)
        self._deliver(payload, delivery_mode, bring_to_front)
        return self._act("scroll", "scroll", payload)

    def type_text(self, text: str, *, delivery_mode: Optional[str] = None,
                  bring_to_front: bool = False) -> ActionResult:
        payload: dict[str, Any] = {"text": text}
        self._deliver(payload, delivery_mode, bring_to_front)
        return self._act("type_text", "type", payload)

    def key(self, keys: str, *, delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        parts = [p.strip() for p in str(keys).split("+") if p.strip()]
        if not parts:
            return ActionResult(ok=False, action="key", message="key needs a key name")
        payload: dict[str, Any] = {"key": parts[-1]}
        if len(parts) > 1:
            payload["modifiers"] = parts[:-1]
        self._deliver(payload, delivery_mode, bring_to_front)
        return self._act("press_key", "key", payload)

    def set_value(self, value: str, element: Optional[int] = None) -> ActionResult:
        if element is None:
            return ActionResult(ok=False, action="set_value", message="set_value needs an element index")
        entry, err = self._element(element)
        if err:
            return err
        payload: dict[str, Any] = {"element_token": entry["token"], "value": str(value)}
        if self._last_target:
            payload["window_id"] = self._last_target["window_id"]
        return self._act("set_value", "set_value", payload)

    # -- discovery -------------------------------------------------------------------------

    def list_apps(self) -> list[dict[str, Any]]:
        data = self.drv.call("list_apps", {})
        apps = data.get("apps") if isinstance(data.get("apps"), list) else []
        return [a for a in apps if isinstance(a, dict)]

    def list_windows(self) -> list[dict[str, Any]]:
        try:
            return self._windows()
        except _DriverError:
            return []

    def focus_app(self, app: str, raise_window: bool = False) -> ActionResult:
        rows = self._windows()
        needle = str(app or "").strip().lower()
        match = next((r for r in rows if needle and needle in str(r.get("app_name") or "").lower()), None)
        if match is None:
            return ActionResult(ok=False, action="focus_app", message=f"no window for app {app!r}")
        try:
            data = self.drv.call("bring_to_front", {"pid": _int(match.get("pid")), "window_id": _int(match.get("window_id"))})
        except _DriverError as exc:
            return ActionResult(ok=False, action="focus_app", message=str(exc))
        self._set_target(match)
        return _action_result("focus_app", data)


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
        return bool(self._cfg["ssh_host"]) and shutil.which("ssh") is not None

    def doctor(self) -> Optional[int]:
        ok = _RemoteDriver(self._cfg["ssh_host"], self._cfg["driver_path"], self._cfg["ssh_options"]).ping()
        print(f"cua-ssh: ssh {self._cfg['ssh_host']} -> {self._cfg['driver_path']}: {'ok' if ok else 'unreachable'}")
        return 0 if ok else 1


def _build_provider(services: Any) -> SshCuaProvider:
    return SshCuaProvider(services)


plugin.provider(_build_provider)
