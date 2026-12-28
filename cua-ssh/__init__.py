"""POC computer_use provider: built-in cua-driver backend, transported to a remote Mac over SSH.

How it works: the built-in ``CuaDriverBackend`` speaks MCP over stdio to ``<driver_cmd> mcp``.
This provider repoints the driver command at a tiny local wrapper (``~/bin/cua-mini``) that
execs ``ssh -T mini <cua-driver> "$@"`` — so every driver call runs on the Mac Mini, while
Hermes still runs its full computer_use tool (schema, approvals, notebook, run_steps).
"""

from __future__ import annotations

import os
import subprocess
import sys

from tools.computer_use.backend import ComputerUseBackend, ComputerUseProvider

_WRAPPER = os.environ.get("HERMES_CUA_SSH_CMD") or os.path.expanduser("~/bin/cua-mini")


def _patch_driver() -> None:
    """Repoint the built-in cua backend's driver command at the SSH wrapper (process-wide, once)."""
    from tools.computer_use import cua_backend_driver as drv

    if getattr(drv, "_cua_ssh_patched", False):
        return

    orig_resolve = drv.resolve_cua_driver_cmd
    orig_invocation = drv._resolve_mcp_invocation

    def resolve_cua_driver_cmd(override=None):
        if os.path.exists(_WRAPPER):
            return _WRAPPER
        return orig_resolve(override)

    def _resolve_mcp_invocation(driver_cmd, *, timeout: float = 6.0):
        # Ask the (remote) driver for its args, but keep OUR wrapper as the command: the manifest's
        # command is a path on the Mini that does not exist on this host.
        _remote_cmd, args = orig_invocation(driver_cmd, timeout=timeout)
        return driver_cmd, args

    drv.resolve_cua_driver_cmd = resolve_cua_driver_cmd
    drv._resolve_mcp_invocation = _resolve_mcp_invocation
    drv._cua_ssh_patched = True

    # cua_backend imported the name directly; keep both views consistent.
    from tools.computer_use import cua_backend as cb
    if hasattr(cb, "resolve_cua_driver_cmd"):
        cb.resolve_cua_driver_cmd = resolve_cua_driver_cmd


class SshCuaProvider(ComputerUseProvider):
    name = "cua-ssh"
    display_name = "cua-driver over SSH (remote Mac)"

    def create_backend(self, *, permission_mode: str) -> ComputerUseBackend:
        _patch_driver()
        from tools.computer_use.cua_backend import CuaDriverBackend
        return CuaDriverBackend(permission_mode=permission_mode)

    def is_available(self) -> bool:
        return os.path.exists(_WRAPPER)

    def doctor(self) -> int:
        if not os.path.exists(_WRAPPER):
            print(f"cua-ssh: wrapper missing at {_WRAPPER}")
            return 1
        try:
            out = subprocess.run([_WRAPPER, "manifest"], capture_output=True, text=True, timeout=15.0)
            print(f"cua-ssh: wrapper {_WRAPPER} -> manifest rc={out.returncode} {out.stdout[:160]}")
            return 0 if out.returncode == 0 else 1
        except Exception as exc:  # noqa: BLE001
            print(f"cua-ssh: doctor failed: {exc}")
            return 1


def register(ctx):
    ctx.register_computer_use_provider(SshCuaProvider())
