# hermes-computer-use-ssh (POC)

A minimal **computer_use provider plugin for Hermes Agent** that drives a *remote Mac* (`cua-driver` over SSH stdio) through Hermes' built-in `computer_use` toolset.

Status: proof of concept, tested against Hermes Agent v1.1.2 (2026.9.24) with a macOS host reached over SSH from a Linux gateway.

## What it does

Hermes' built-in `computer_use` toolset speaks MCP over stdio to `cua-driver`. This plugin registers a provider named `cua-ssh` that reuses the built-in `CuaDriverBackend` but points its driver command at a tiny wrapper script (`~/bin/cua-mini`) which runs `ssh -T <host> <cua-driver> "$@"`.

Result: the agent runs on this machine, the desktop actions run on the remote Mac.

## Install

1. Put the wrapper on the gateway:

   ```sh
   cp bin/cua-mini ~/bin/cua-mini && chmod +x ~/bin/cua-mini
   # edit host alias + remote cua-driver path
   ~/bin/cua-mini manifest | head -c 200   # should print the driver manifest JSON
   ```

2. Copy the provider into the profile's plugins dir:

   ```sh
   cp -r cua-ssh ~/.hermes/profiles/<profile>/plugins/cua-ssh
   ```

3. Enable it in the profile config:

   ```yaml
   toolsets:
     - computer_use
   computer_use:
     backend: cua-ssh
   ```

4. Set `HERMES_CUA_DRIVER_CMD=~/bin/cua-mini` in the agent's environment so Hermes does not try to
   install/verify a *local* cua-driver. Check:

   ```sh
   hermes -p <profile> computer-use status   # -> backend: cua-ssh ... available
   ```

## Known limitation

In Hermes v1.1.2, `tools/computer_use/schema.py` hides the `program` (notebook) and `run_steps`
actions unless `computer_use.backend == "cua"` (the built-in local driver). With a custom backend
you get the native tool with single actions only:

`capture`, `list_windows`, `list_apps`, `click`, `double_click`, `right_click`, `middle_click`,
`drag`, `scroll`, `type`, `key`, `set_value`, `wait`, `focus_app`.

The notebook/`run_steps` boost needs Hermes to relax that gate for external providers.
