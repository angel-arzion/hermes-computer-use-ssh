# hermes-computer-use-ssh (`cua-ssh`)

A Hermes Agent **computer_use backend provider** that drives a **remote cua-driver over SSH**.

Hermes runs on a headless gateway (a Raspberry Pi, a server, a container host); the screen you want
to control belongs to another machine (a Mac Mini, a workstation). The built-in `computer_use`
toolset normally drives the local or sandboxed screen, and the remote-Desktop path needs Hermes
Desktop installed on that machine. This provider instead points the same `computer_use` tool at a
`cua-driver` running on the remote host: every call is one
`ssh <host> '<driver_path> call <tool> <json>'` round trip, and the driver's JSON reply is mapped
back to the normal `ComputerUseBackend` result shapes.

You keep Hermes' own tool schema, approvals, capture/SOM handling and `capture_after`, and the Mac
stays Desktop-free.

## Requirements

- Hermes Agent with the Python plugin SDK (`hermes_sdk`); this package declares `requires_hermes: ">=1.1.2"`.
- Gateway OS tested: Linux and macOS (anywhere `ssh` exists). The remote side needs cua-driver, which
  is currently macOS/Windows/Linux; this package was tested against a macOS remote host.
- `ssh` on the gateway host with key-based access to the remote machine (`BatchMode=yes`).
- On the remote machine: `cua-driver` installed (tested with 0.76.3) and its Accessibility +
  Screen Recording permissions granted; the machine awake and unlocked for input.
- `plugins.isolation: in_process` in the profile config — computer-use drivers always load in process.

## Install

```sh
hermes plugins install cua-ssh          # once listed in the catalog
# or, from a checkout:
cp -r hermes-computer-use-ssh ~/.hermes/plugins/cua-ssh
```

`config.yaml`:

```yaml
computer_use:
  backend: cua-ssh
plugins:
  isolation: in_process
```

Settings (`plugins.entries.cua-ssh.settings`, or environment variables):

| setting      | env                   | default        |
|--------------|-----------------------|----------------|
| `ssh_host`   | `HERMES_CUA_SSH_HOST` | `mini`         |
| `driver_path`| `HERMES_CUA_SSH_DRIVER` | `cua-driver` |
| `ssh_options`| `HERMES_CUA_SSH_OPTIONS` | (none)      |

```yaml
plugins:
  entries:
    cua-ssh:
      settings:
        ssh_host: mini
        driver_path: /Users/me/.cua-driver/packages/current/cua-driver
```

Check: `hermes computer-use status` should show `Computer Use backend: cua-ssh ... available`.
Then just talk to your agent ("use computer_use to capture the Obsidian window…") — the built-in
`computer_use` tool is the interface; no extra tools are added.

## Actions

All single actions: `capture` (som / vision / ax, an app name, pid+window_id, or `screen`),
`click` / `double_click` / `right_click` / `middle_click`, `drag`, `scroll`, `type`, `key`,
`set_value`, `list_apps`, `list_windows`, `focus_app`, `wait`.

Not offered: the notebook `program` action and `run_steps` sequences. Current Hermes gates those
behind the built-in `cua` backend name; a PR to gate them on a provider capability flag instead is
open upstream: https://github.com/NousResearch/hermes-agent/pull/178468. Once Hermes exposes the
notebook to providers, this package can opt in.

## Known issues

- Every action/capture spawns one `ssh` child process; no daemon or long-running connection is kept.
  Each call adds one SSH round trip (~0.2–0.5 s on a LAN) on top of the driver call.
- Element indices belong to the latest capture: use the exact indices the capture returned (cua-driver's
  canonical indices; currently 0-based). Capture again after the screen changes; foreground element
  input and element drags re-read the window and refuse an element whose role, label or bounds moved.
  Coordinate actions use window-local screenshot pixels (cua-driver's own `screenshot_frame` coordinates).
- `drag` with elements needs elements whose captured frame has a usable screenshot frame; if cua-driver
  does not report one, use `from_coordinate` / `to_coordinate`. A failed element revalidation drops the
  capture (target and indices): capture again before any further input.
- `mode='vision'` is best-effort per cua-driver's get_window_state contract (image + metadata).
- The remote machine has to be awake and unlocked; lock screens show as empty trees.

## Disclosure

- Network: only `ssh` to the configured host (no third-party services, no telemetry).
- Shell: executes `<driver_path> call <tool> <json>` on the remote host for each call, via `ssh`; `start()`
  and `doctor()` run `<driver_path> manifest` there. `ssh_options` is trusted administrator configuration
  (same trust as `~/.ssh/config`), never model input.
- Data direction: screenshots and accessibility trees travel from the remote host to the Hermes host.
  Screenshots land in Hermes' normal image cache; accessibility rows are handed to the model as tool
  output and stay in the conversation like any other tool result. Mouse/keyboard input (including any
  text you type) travels from the gateway to the remote desktop, exactly as the built-in driver would
  drive a local screen.
- Process arguments: the JSON payload (including typed text) is part of the remote `ssh` command line,
  so it is visible in the gateway's process list for the duration of the call. Typed text can itself
  contain secrets — do not type credentials you would not put in a command line.
- Credentials: none stored; SSH keys/certs are used only by the system `ssh` client.
- State: nothing written locally besides Hermes' own capture/image cache.

## Licence

MIT
