# Install

**Before you connect anything,** read [Read this first](safety.md#read-this-first) and your instrument's stop action: [supply](supply.md#read-this-first), [generator](generator.md#read-this-first) or [load](load.md#read-this-first). For a meter, [check the wiring](meter.md) first. **For a supply,** turn its outputs off, disconnect everything from them, and turn [Output Recall](supply.md#read-this-first) off, as in [the front page's steps](../README.md#connect-a-real-instrument).

Steps 1 to 3 run on the lab machine, as the user the service will run as. Steps 4 to 6 set up the bench with Claude Code, on the lab machine itself or on another computer.

## Requirements

**Lab machine:**
- Linux with systemd user services. Use the kernel's `usbtmc` module for the supply, scope and generator and a supported USB-serial adapter for the meter.
- For an OWON load, the kernel's `ch341` module, which gives the load's own USB port a `/dev/ttyUSBn` node.
- [uv](https://docs.astral.sh/uv/) on `PATH`. The deploy builds each release on a uv-managed Python 3.14 and downloads it the first time; it never uses the distribution's Python, so a system upgrade can't break an installed release.
- git, a POSIX shell, GNU coreutils (`mv -T`, `realpath -m`), and `flock` from util-linux.
- `sudo`, once, for the udev rule, the group and lingering. The install script itself uses no `sudo`.
- Optional: read access to the kernel log (`journalctl -k`), so USB faults are reported with the kernel's lines about the device. Depending on the distribution that comes with `wheel`, `adm` or `systemd-journal`.

**What differs between distributions:**
- **Groups.** The USBTMC group, `testgear`, is Beamfind's own. The serial port group is usually `uucp` on Arch and `dialout` on Debian, Ubuntu and Fedora.
- **Lingering** (`loginctl enable-linger`), so the service runs while nobody is logged in. Some distributions need `sudo` for it.

**Where Claude Code runs:** Claude Code 2.1.246 or newer (tested with 2.1.346), on the lab machine itself or on another computer. We don't know how older versions behave with Beamfind's approval prompts. From another computer it also needs OpenSSH with key-based login to the lab machine; `BatchMode=yes` means ssh never stops to ask for a password.

The test suite runs on macOS and Linux. The service itself is Linux-only. It's meant to run on any Linux with systemd user sessions. It has been installed on Arch, Ubuntu 26.04 and Debian 13, but only the one on Arch has had instruments connected.

## 1. Clone

Skip this if you have the `beamfind` folder already, for instance from the demo.

```sh
git clone https://github.com/timothybrown/beamfind.git
cd beamfind
```

## 2. Prepare the machine (once, with sudo)

```sh
sudo groupadd --system testgear
sudo usermod -aG testgear "$USER"
sudo install -m 0644 deploy/udev/70-beamfind.rules /etc/udev/rules.d/
sudo loginctl enable-linger "$USER"
```

The rule gives the `/dev/usbtmcN` nodes for the 2220, 2230, Tektronix scopes and AFG2021 generator to group `testgear`, mode 0660. For the Tektronix MSO/DPO2000 scope family it also lets `testgear` write each scope's USB `authorized` file in sysfs. That permission takes effect when a scope is plugged in or the machine boots.

A USBTMC clear hung a busy MSO2024B on the bench, so Beamfind never sends a clear to this family. If a query goes unanswered, Beamfind quarantines the scope and tries once to re-authorize it by writing 0, then 1 after a pause, to `authorized`. The kernel resets the USB link without a power cycle. If recovery fails, power-cycle the scope when prompted. That loses the acquisition.

For a meter, check the group on the cable's node with `ls -l /dev/ttyUSB0` (substitute the actual `ttyUSB` or `ttyACM` node). The service account needs read and write access. If it's your login, use `sudo usermod -aG uucp "$USER"` on Arch or `sudo usermod -aG dialout "$USER"` on Debian, Ubuntu or Fedora, following the actual group. The `testgear` rule doesn't grant serial access.

A load's own USB port gets a `/dev/ttyUSBn` node too, and the service needs the same read and write access to it. Another program, such as `brltty`, must not be using that node.

Then **reboot.** The service runs under your systemd user manager, which picks up a new group only when it restarts: a reboot, or with lingering off, a full logout. The reboot also applies the udev rule. Until then the service can't open the instrument, and says so.

## 3. Install

After the reboot, go back to the `beamfind` folder.

```sh
sh deploy/install.sh
```

`install.sh`:
- builds a release from the clone's committed `HEAD` in `~/.local/share/beamfind/releases/<commit>/`, with its own `.venv` (`uv sync --frozen --no-dev`), and smoke-tests it;
- points `current` at it on a first install, or `pending` after that;
- installs the systemd user units, the shims `beamfind`, `beamfindd` and `beamfind-bridge` in `~/.local/bin`, and a git hook in the clone for deploying by push (see [DEVELOPMENT.md](../DEVELOPMENT.md));
- creates `~/.config/beamfind/bench.toml` with an empty `[units]` table if the file is missing. It leaves an existing file untouched.
- checks the file with `beamfindd --check` and enables `beamfind.socket` only if the check passes.

It writes only under your home directory and in the clone, and needs no `sudo`. The commands it installs are in `~/.local/bin`; if that folder isn't on your `PATH` yet, add it, or open a new login shell.

## 4. Connect Claude Code

**We've only tried Claude Code on another computer,** a Mac, over ssh. Running it on the lab machine itself is meant to work, but nobody has tried it yet.

**On the lab machine itself,** register the bridge in Claude Code under the name `beamfind`:

```sh
claude mcp add --scope user beamfind -- "$HOME/.local/bin/beamfind-bridge"
```

Claude Code starts the bridge without a shell, so the entry needs the full path; the double quotes let your shell fill in `$HOME`. The bridge finds the service's socket through `$XDG_RUNTIME_DIR`, which a normal login session sets. Claude Code's own shell commands then run as a user who can open the instruments directly, so keep its shell permissions tight (see [What it doesn't protect against](safety.md#what-it-doesnt-protect-against)).

**From another computer,** over ssh. Define `lab-host` in `~/.ssh/config`:

```
Host lab-host
    HostName lab.example.net
    User you
    IdentityFile ~/.ssh/id_ed25519
```

Check that the service answers over a non-interactive ssh command:

```sh
ssh lab-host '~/.local/bin/beamfind status'
```

Connection sharing (`ControlMaster`) is optional. The [start-up times we measured](simulator.md#tested-setup) are without it.

Register the server in Claude Code under the name `beamfind`, from a clone of the repository on that computer:

```sh
claude mcp add-json --scope user beamfind - < deploy/claude/mcp-server.json
```

Without a clone, pass the same JSON inline:

```sh
claude mcp add-json --scope user beamfind '{"type": "stdio", "command": "ssh", "args": ["-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", "lab-host", "~/.local/bin/beamfind-bridge"]}'
```

## 5. Set up the bench with Claude

Run `/mcp__beamfind__setup` in Claude Code or ask Claude to set up the bench. Have the instruments in front of you. Claude checks the bench file and lists connected USB instruments without sending them commands. Confirm each model and its channels. Give Claude each instrument's own serial from its label or menus, even if it looks like the USB serial. See [supported instruments](../INSTRUMENTS.md) if a model is missing.

For a **Tektronix AFG2021**, give Claude the generator's serial and trace both CH1 and Trigger Out. Check the [load and peak limits](bench-file.md#generator-wiring-and-limits) before approving them. Make sure [user lingering](#2-prepare-the-machine-once-with-sudo) is enabled for the service account so the generator timer keeps running after logout.

For a meter, trace the cable yourself. `bench_scan` lists cables under `serial_ports` without opening them. `can_open` reports read and write access, for USB instruments too. A null value means the node couldn't be inspected. Check [serial permissions](#2-prepare-the-machine-once-with-sudo), then scan again. Have the meter's RS-232 menu and [wiring details](meter.md#using-the-meter) handy.

For an **OWON OEL load**, read the model on its front panel first. Beamfind supports only the [nine OEL15, OEL30 and OEL60 models listed](../INSTRUMENTS.md#owon-oel-owon_oel-driver). An OEL85 isn't supported yet, so don't add one. Connect a USB-C data cable from the load's front port to the USB port it will stay in. The rear port isn't supported. Give Claude the load's own serial number, and check the [three bench limits](bench-file.md#load-limits-and-usb-port) against the source. Make sure [user lingering](#2-prepare-the-machine-once-with-sudo) is enabled, so the load's timer keeps running after you log out.

Describe what's connected to each channel. For a supply, check the proposed limits against the wiring and load. A requested voltage cap also restricts the front panel. **Read every value in Claude Code's `bench_file_edit` prompt before approving.** An approval in chat doesn't count.

When the bench is idle, Claude calls `bench_restart` to load the changes and checks `bench_status` after reconnecting. In each Claude Code session, type `/mcp`, pick `beamfind` and choose **Reconnect**, since the tool list stays the old one until then. Ask Claude to show the instrument's status and offer the permission settings for its unmarked tools.

To set up by hand instead, start from the small example for each instrument you have: [supply](../deploy/examples/supply.toml), [scope](../deploy/examples/scope.toml), [meter](../deploy/examples/meter.toml), [generator](../deploy/examples/generator.toml) or [load](../deploy/examples/load.toml). Copy them into one bench file using the [hand-edit steps](bench-file.md#editing-the-file-by-hand). Replace the serials and wiring, and choose safe limits for every supply and generator channel and for a load. For a 2220 remove CH3 from both tables.

[The full example](../deploy/bench.example.toml) shows five instruments wired to each other. If you adapt it, remove the instruments you don't have. **It leaves supply CH2 without a voltage or current limit below its rating** and requests a hardware cap only on CH3.

## 6. Choose which unmarked tools to allow

Claude Code would otherwise ask before every Beamfind call. On the lab machine, print the allow rules for your bench file:

```sh
beamfindd --print-permissions
```

**Review what these can do before you allow them.** They're ordinary settings, but they can act on a live circuit:

- **`afg_configure` and `afg_trigger`:** [live generator changes](generator.md#using-the-generator).
- **`meter_configure` and `command_set`:** the [meter's effects](meter.md#using-the-meter), such as passing current through the circuit.
- **`load_configure`:** [what a load's approval allows](load.md#what-a-loads-approval-allows).

Then merge the tools you want from its `permissions.allow` list into `~/.claude/settings.json` on the machine where Claude Code runs. **Allow at least `bench_safe` and each instrument's off tool,** such as `supply_output_off`, `afg_output_off` or `load_input_off`, so that Claude Code doesn't stop to ask before a turn-off.

The list names every unmarked tool, one by one, never a wildcard. The marked tools aren't in it, and would prompt anyway. Tool names follow your instrument names, so regenerate it when you add or rename an instrument or upgrade to get new unmarked tools such as `supply_limits_lower`. `deploy/claude/permissions.json` shows the output for the supply alone. Run the command above for your own bench.

## Updating

```sh
git pull                 # in your clone on the lab machine
sh deploy/install.sh
beamfind restart
```

`install.sh` builds the new commit beside the running release and leaves it pending. `beamfind restart` switches to it only when the bench is idle. That requires no lease, arming grant or pending timer, no call running and every switchable output it can read confirmed off. After an ordinary panel hand-back, the idle check reads the outputs again. If you took the panel back, the check leaves it alone and treats unconfirmed outputs as unknown. An unknown output on an instrument Beamfind can reach keeps the bench busy.

**An instrument that's switched off or unplugged** doesn't block a restart by itself. `restart`, `beamfind status --idle` and `bench_restart` name it, with why Beamfind couldn't reach it. Any outputs it has are unknown and may be on, so look at the instrument. It blocks the restart if an output there last read on, if Beamfind began to turn one on or change it live and has no reading since, or if a timer is pending. To restart without it, make sure at the instrument that its outputs are off, then follow the whole-bench checks for [forcing a restart](#forcing-a-restart).

Beamfind notices that an instrument has gone, or is back, only when it next talks to it. This check reads the outputs of each supply, generator and load again, unless somebody holds it, it's busy or set aside after a fault, or Beamfind already couldn't reach it. A generator's panel stays usable meanwhile.

**With a load on the bench,** the idle check reads its input if nobody holds it. `beamfind status --idle` and `bench_restart` do the same. That [interrupts its panel](load.md#the-loads-panel) for under a second. If the load blocks the restart, [follow the line for its state](load.md#if-the-load-doesnt-answer-or-blocks-a-restart).

If your installed udev rule lacks the `05e6:2220` line, the AFG2021 line (`0699:0349`), the Tek scope product IDs (vendor `0699`, including `03a4` for the MSO2024B) or their `authorized` rules, reinstall it with the `sudo install` command in [step 2](#2-prepare-the-machine-once-with-sudo). The user installer `sh deploy/install.sh` leaves the system rule alone.

Reboot, or run `sudo udevadm control --reload` and `sudo udevadm trigger` to update the device nodes, then replug the scope. A plain trigger sends a `change` event. The scope's `authorized` permissions need an `add` event.

### If nothing answers after an update

A new version that keeps crashing as it starts can use up the number of starts systemd allows, and then the old version can't start either. `beamfind status` says it can't reach the service. Check at the instruments what's on, since Beamfind can't turn anything off meanwhile. Then, on the lab machine:

```sh
systemctl --user reset-failed beamfind.socket beamfind.service
systemctl --user start beamfind.socket
beamfind status
```

If it still doesn't answer, `journalctl --user -u beamfind.service` says why.

### Forcing a restart

**`beamfind restart --force` can restart a busy bench.** It skips the checks for every instrument, not only the one in the way. First finish other calls and run `bench_safe`, which ends every grant. Verify that every output reads off, and check at the panel any instrument Beamfind can't reach. Release every hold and account for each reason the restart was refused. Check the bench again afterwards.

## What lives where on the lab machine

| Path | What |
|---|---|
| `~/.local/share/beamfind/releases/<commit>/` | Each release, with its own `.venv`; complete once it holds a `COMPLETE` file |
| `~/.local/share/beamfind/current`, `pending` | Links to releases; `deploy.lock` and the hook's copy of `lib.sh` sit beside them |
| `~/.local/share/uv/python/` | The uv-managed Python the releases run on; don't uninstall it |
| `~/.local/bin/beamfind`, `beamfindd`, `beamfind-bridge` | Shims that run `current` |
| `~/.config/systemd/user/beamfind.socket`, `beamfind.service` | The user units |
| `~/.config/beamfind/bench.toml` | The bench file |
| `~/.config/beamfind/instruments/` | Drop-in drivers, if any |
| `~/.local/state/beamfind/` | The journal, audit log, leases, limits record, meter mismatch records and bench-file history |
| `$XDG_RUNTIME_DIR/beamfind/mcp.sock` | The socket |

## How it works

```mermaid
flowchart LR
    subgraph ws["Another computer (optional)"]
        cc["Claude Code"]
    end
    subgraph lab["Lab machine (Linux)"]
        ccl["Claude Code"]
        bridge["beamfind-bridge"]
        sock["beamfind.socket<br/>(systemd user socket)"]
        daemon["beamfindd"]
        cli["beamfind CLI"]
        cable["USB-serial cable<br/>/dev/ttyUSBn or /dev/ttyACMn"]
        kern["usbtmc kernel driver<br/>/dev/usbtmcN"]
    end
    psu["Keithley 2220/2230"]
    scope["Tektronix MSO/DPO2000(B)"]
    cc -->|"stdio over ssh"| bridge
    ccl -->|"stdio"| bridge
    bridge -->|"Unix socket"| sock
    cli -->|"Unix socket"| sock
    sock --> daemon
    daemon -->|"one worker per instrument"| kern
    kern -->|"USB"| psu
    kern -->|"USB"| scope
    kern -->|"USB"| afg["Tektronix AFG2021"]
    daemon --> cable
    cable -->|"RS-232"| meter["DMM4020 / 8808A / Fluke 45"]
    daemon -->|"its own USB port, /dev/ttyUSBn"| load["OWON OEL load"]
```

- **Claude Code** starts `beamfind-bridge` as a stdio MCP server. On the lab machine itself it runs `~/.local/bin/beamfind-bridge` directly. From another computer it runs it over ssh, as `ssh -T -o BatchMode=yes -o ServerAliveInterval=15 lab-host '~/.local/bin/beamfind-bridge'`. The full path works even where `~/.local/bin` isn't on the `PATH` of a non-interactive ssh command. (Typed into a shell, the quotes stop your own shell expanding `~`; Claude Code runs ssh without a shell, so the server entry needs none.)
- **`beamfind-bridge`** relays newline-delimited JSON-RPC between its standard input and output (ssh's, when Claude Code is remote) and the service's Unix socket, `$XDG_RUNTIME_DIR/beamfind/mcp.sock`. It uses only Python's standard library. If the service restarts, the bridge reconnects with the same session token, so the session keeps its leases (an arming grant ends with the restart) and Claude Code never sees the restart. A call in flight at that moment is answered "may or may not have run: check `bench_status`".
- **`beamfind.socket`** is a systemd user socket (mode 0600, in a 0700 directory). The first connection starts **`beamfindd`**, the service, which then keeps running. With lingering on, it runs with nobody logged in.
- **Inside `beamfindd`:** the MCP server, the tool registry, leases, arming grants, the intent journal and audit log, and one worker thread and queue per instrument. Each worker runs whole sequences through its instrument's driver.
- **The scope, supply and generator drivers** speak SCPI (Standard Commands for Programmable Instruments, the text command language most bench instruments use, such as `VOLT 5` or `MEAS:CURR? CH1`) through the kernel's `usbtmc` driver. The instrument is found by USB vendor and product ID and serial number through sysfs on every open, since device numbers change when devices re-enumerate.
- **The meter driver** finds the cable by its USB IDs and serial on each open, then checks the meter over RS-232. It sends one command per line and reads through the meter's prompt.
- **The load driver** finds the load by its USB IDs and the USB port it's plugged in to. It sends nothing but `*IDN?` until the model and the load's own serial number match.
- **The catalog** for each instrument family (`catalogs/keithley2230.json`, `catalogs/tek_mso2000.json`, `catalogs/tek_afg.json` or `catalogs/fluke45.json`) is written by hand: every command form with its effect class, arguments, ranges and whether the bench verified it. An index of the manual's command headers (header, group and page) beside it lets `command_search` say a command exists even when it isn't in the catalog.
- **Drivers** are Python modules: the built-in ones, drop-in files in `~/.config/beamfind/instruments/` (the `instruments` folder beside the bench file), or packages that declare a `beamfind.instruments` entry point.
- **The `beamfind` command line** on the lab machine talks to the same socket:
  - `beamfind status [--json]`: the bench's status; `beamfind status --idle` says whether it's idle (exit 0 idle, 3 busy, 4 no answer) and names any instrument it couldn't reach.
  - `beamfind safe [--json]` runs `bench_safe`, skipping the meter. It exits 0 only when Beamfind confirms that every switchable output is off. **Success does not mean electrical isolation.** The summary lists the generator's Trigger Out, which keeps pulsing unless the generator is in DC mode.
  - `beamfind log [-n N] [--json]`: the newest audit records.
  - `beamfind restart [--force]`: promote a pending release, or restart the current one, only when the bench is idle.

## Limitations

- **Not on PyPI.** It deploys from a git clone.
