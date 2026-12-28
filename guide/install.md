# Install

**Before you connect anything,** read [Read this first](safety.md#read-this-first) and your instrument's stop action: [Keithley supply](supply.md#read-this-first), [Rigol supply](rigol-dp800.md#read-this-first), [generator](generator.md#read-this-first) or [load](load.md#read-this-first). For a meter, [check the wiring](meter.md) first. **For a supply,** turn its outputs off, disconnect everything from them, and on a Keithley turn [Output Recall](supply.md#read-this-first) off, as in [the front page's steps](../README.md#connect-a-real-instrument).

Steps 1 to 3 run on the lab machine, as the user the service will run as. Steps 4 to 6 set up the bench with Claude Code, on the lab machine itself or on another computer.

## Requirements

**Lab machine:**
- Linux with systemd user services. Use the kernel's `usbtmc` module for the supply, scope and generator and a supported USB-serial adapter for the meter.
- For an OWON load, the kernel's `ch341` module, which gives the load's own USB port a `/dev/ttyUSBn` node. For a BK Precision 8500 or ITECH IT8500+ load, the `pl2303` module does the same for the makers' USB adapters.
- [uv](https://docs.astral.sh/uv/), on `PATH` or in `~/.local/bin`. If it's missing, the install script gives you the line that installs it. The deploy builds each release on a uv-managed Python 3.14 and downloads it the first time; it never uses the distribution's Python, so a system upgrade can't break an installed release.
- git, a POSIX shell, GNU coreutils (`mv -T`, `realpath -m`), and `flock` from util-linux.
- `sudo`, once, for the udev rule. The install script itself uses no `sudo`.
- Optional: read access to the kernel log (`journalctl -k`), so USB faults are reported with the kernel's lines about the device. Depending on the distribution that comes with `wheel`, `adm` or `systemd-journal`.

**What differs between distributions:**
- **The serial port group** is usually `uucp` on Arch and `dialout` on Debian, Ubuntu and Fedora.
- **Lingering** (`loginctl enable-linger`), so the service runs while nobody is logged in. It needs no `sudo` on Debian 13 and Ubuntu 26.04. If yours refuses it, use `sudo loginctl enable-linger "$USER"`.
- **Sleep.** Many desktop systems suspend by themselves after a while, and then no Beamfind timer can turn an output off. Look in the lab machine's power settings, and switch that off.

**Where Claude Code runs:** Claude Code 2.1.246 or newer (tested with 2.1.358), on the lab machine itself or on another computer. We don't know how older versions behave with Beamfind's approval prompts. From another computer it also needs OpenSSH with key-based login to the lab machine; `BatchMode=yes` means ssh never stops to ask for a password.

The test suite runs on macOS and Linux. The service itself is Linux-only. It's meant to run on any Linux with systemd user sessions. It has been installed on Arch, Ubuntu 26.04 and Debian 13, but only the one on Arch has had instruments connected.

## 1. Clone

Skip this if you have the `beamfind` folder already, for instance from the demo.

```sh
git clone https://github.com/timothybrown/beamfind.git
cd beamfind
```

## 2. Install

Plug your instruments in and switch them on, so that the check at the end can see them. Then, in the `beamfind` folder:

```sh
sh deploy/install.sh
```

`install.sh`:
- builds a release from the clone's committed `HEAD` in `~/.local/share/beamfind/releases/<commit>/`, with its own `.venv` (`uv sync --frozen --no-dev`), and smoke-tests it;
- points `current` at it on a first install, or `pending` after that;
- installs the systemd user units, the shims `beamfind`, `beamfindd` and `beamfind-bridge` in `~/.local/bin`, and a git hook in the clone for deploying by push (see [DEVELOPMENT.md](../DEVELOPMENT.md));
- creates `~/.config/beamfind/bench.toml` with an empty `[units]` table if the file is missing. It leaves an existing file untouched.
- checks the file with `beamfindd --check` and enables `beamfind.socket` only if the file passes;
- runs `beamfind doctor`, which says what works, what to paste for the rest and how to connect Claude Code. A `fix` there doesn't mean that the install failed. After an update it tells you to restart first instead (see [Updating](#updating)).

It writes only under your home directory and in the clone, and needs no `sudo`. The commands it installs are in `~/.local/bin`; if that folder isn't on your `PATH` yet, add it, or open a new login shell.

## 3. Give your account access

The check at the end of the install asks the running service what it can open. It sends the instruments nothing and changes nothing. Each line says `ok` or `fix`, and a `fix` says what to do. Paste its lines as they are, then run the check again:

```sh
~/.local/bin/beamfind doctor
```

It exits 0 when nothing is left to fix. Run `beamfind` itself without `sudo`: the check and the rule are for your own account.

**The lines with `sudo` install a udev rule** that `beamfind udev-rule` writes. Beamfind never runs `sudo` itself. The rule makes your account the owner of:

- the `/dev/usbtmcN` node of every USB instrument that a loaded driver knows, your own drivers in `~/.config/beamfind/instruments/` included;
- the USB `authorized` file of each Tektronix MSO/DPO2000 and 2000B scope, which Beamfind uses to [reset the scope's USB link](#resetting-a-scopes-usb-link);
- each serial cable you name.

It works at once, also for an instrument that's plugged in already. You don't need a new group, a new login or a reboot. To read the rule first, run `beamfind udev-rule`.

**A meter or a load** has a serial port, `/dev/ttyUSBn` or `/dev/ttyACMn`. Beamfind can't tell what's on a cable, so the rule covers one only if you name it with `--cable`. `doctor` shows the line for each cable the service can't open. The rule finds the cable by its USB IDs and its USB serial number, so it still works if the port's number changes. A cable without a serial number is found by the USB port it's in, so keep it there. Another program, such as `brltty`, must not be using a load's port.

A later `beamfind udev-rule` keeps the cables in the rule you've installed. The file says how to drop one.

### Several accounts on one computer

The rule gives the instruments to one account. A second account's would take them away from the first, so `beamfind udev-rule` refuses. `doctor` then gives the lines that share the instruments through a group instead. They're these, less any you don't need:

```sh
sudo groupadd --system testgear
sudo usermod -aG testgear "$USER"
~/.local/bin/beamfind udev-rule --group testgear --out ~/.local/share/beamfind/70-beamfind.rules \
  && sudo install -m 0644 ~/.local/share/beamfind/70-beamfind.rules /etc/udev/rules.d/ \
  && sudo udevadm control --reload && sudo udevadm trigger --settle
```

Each account needs the `usermod` line, then a **reboot**: the service gets a new group only when your systemd user manager starts again. A serial cable keeps the distribution's group, so add each account to that one too, such as `sudo usermod -aG dialout "$USER"`. The accounts' services don't know about each other, and a lease in one doesn't hold in the other. So never use one instrument from two accounts at once.

**If you installed Beamfind with the group `testgear` before,** nothing needs to change. `doctor` says so. The two rules also work together.

### Resetting a scope's USB link

A USBTMC clear hung a busy MSO2024B on the bench, so Beamfind never sends a clear to this family. If a query goes unanswered, Beamfind quarantines the scope and tries once to re-authorize it by writing 0, then 1 after a pause, to `authorized`. The kernel resets the USB link without a power cycle. If recovery fails, power-cycle the scope when prompted. That loses the acquisition.

## 4. Connect Claude Code

**We've mostly used Claude Code on another computer,** a Mac, over ssh. On the lab machine itself, it has only read the supply so far.

When nothing is left to fix and the bench file has no instrument yet, `~/.local/bin/beamfind doctor` ends with the lines to paste, for this computer and for another one.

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

Without a clone, use the line that the check prints:

```sh
claude mcp add --scope user beamfind -- ssh -T -o BatchMode=yes -o ServerAliveInterval=15 lab-host .local/bin/beamfind-bridge
```

## 5. Set up the bench with Claude

Run `/mcp__beamfind__setup` in Claude Code. Have the instruments in front of you. Claude checks the bench file and lists connected USB instruments without sending them commands. Tell it whether another program is using any of them. Claude then asks each new instrument that it can use who it is. If one answers, Claude gives you its model and serial number. **Compare the serial number with the instrument's label or menus. If they differ, stop:** it may be another instrument. See [supported instruments](../INSTRUMENTS.md) if a model is missing.

For a **Tektronix AFG2021**, trace both CH1 and Trigger Out. Check the [load and peak limits](bench-file.md#generator-wiring-and-limits) before approving them. Make sure [`doctor`](#3-give-your-account-access) says that the service keeps running after you log out so that the generator's timer does too.

For a meter on a serial cable, trace the cable yourself. `bench_scan` lists cables under `serial_ports` without opening them. `can_open` reports read and write access, for USB instruments too. A null value means the node couldn't be inspected. If it's false, run [`beamfind doctor`](#3-give-your-account-access), then scan again. Have the meter's RS-232 menu and [wiring details](meter.md#using-the-meter) handy.

**A meter or a load has to say who it is before you can add it.** Beamfind can't tell what's on a cable, so Claude asks you. Switch the instrument on, and make sure no other program uses the port. Claude then calls `bench_identify_port`, and Claude Code asks you each time. Check the port, driver, cable and line settings, and scroll up if the prompt says there are more lines. Opening a port can reset some boards, so say no if the cable might go to something else. If there's no answer, read the baud rate in the instrument's menu again, then close the menu: a meter doesn't answer while it's open. Each new try asks you again. If you haven't read a meter's speed in its menu, one approval can cover all the speeds the menu has. Beamfind opens the port once and tries them in the order the prompt gives, until one answers.

For a **Rigol DP800 supply**, know that its driver is written from Rigol's manuals and that nobody has tried it on a real one. Claude asks whether you accept that. Read [its page](rigol-dp800.md#read-this-first) first. Make sure [`doctor`](#3-give-your-account-access) says that the service keeps running after you log out, so that the supply's timer does too. For a first try with nothing connected, still ask for a low limit on one output, such as 2 V and 0.5 A. Claude suggests 0 V for an unused output, and then even 1 V needs an approved raise.

For an **HP or Agilent 66xx supply**, the driver is written from the makers' guides too, and it needs a GPIB adapter that speaks VXI-11. Look under the supply's **Address** key: `LANG` has to say `SCPI`. Read [its page](hp66xx.md#read-this-first) first, and above all [what to watch with a battery](hp66xx.md#with-a-battery-on-it).

For a **Korad KA3005P supply** or one of its kin, plug its USB cable in, or a USB-serial cable to its RS-232 port, and tell Claude which one it is. That cable has to be for this supply alone. We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Keep its power button in reach, and read [its page](korad-ka3005p.md#read-this-first) first.

For an **OWON SPE supply**, plug its USB cable in and tell Claude that it's there: the scan shows only a USB-serial chip that many things have. We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Read [its page](owon-spe.md#read-this-first) first, above all the two things to switch off at its panel.

For a **Siglent SPD3303X or SPD3303X-E supply**, plug its USB cable in. We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Read [how to stop it](siglent-spd3303x.md#read-this-first) first, and [what to watch with a battery](siglent-spd3303x.md#with-a-battery).

For a **Rigol DS1000Z scope**, plug its USB cable in. We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Whether a recording is new is a best guess on this scope, and each result says so. [Its page](rigol-ds1000z.md) has the rest.

For a **Rigol DHO800 or DHO900 scope**, plug its USB cable in, or tell Claude the IPv4 address of its network port. The same goes for it as for the DS1000Z, and [its page](rigol-dho800.md) has the rest.

For a **Siglent SDS800X HD scope**, plug its USB cable in. The same goes for it as for the Rigols, and [its page](siglent-sds800x-hd.md) has the rest.

For a **Siglent SDG2000X or SDG1000X generator**, connect its network port and tell Claude its IPv4 address: [here's where to find it](siglent-sdg.md#connect-it). USB works too, but owners have had trouble with it on Linux. <!-- untested: sdg-network-first --> We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Read [how to stop it](siglent-sdg.md#read-this-first) first, and find its two Output keys.

For a **Rigol DG1000Z generator**, connect its network port and tell Claude its IPv4 address ([here's where to find it](rigol-dg1000z.md#connect-it)), or plug its USB cable in. We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Read [how to stop it](rigol-dg1000z.md#read-this-first) first, and find its two Output keys and its Help key.

For a **Keysight 34461A**, plug its USB cable straight in: it needs no serial cable. Or connect its network port, and tell Claude the IPv4 address from its network menu. Claude Code then asks you before Beamfind connects. Its driver is written from Keysight's manual, and nobody has tried it on a real one. Claude asks whether you accept that. Look which current jack holds a lead, front and rear, and what's on the rear VM Comp connector. Beamfind doesn't measure current with it ([why](meter.md#the-keysight-34461a)). <!-- untested: k34461a-no-current -->

For a **Siglent SDM3045X, SDM3055 or SDM3065X**, connect its network port and tell Claude its IPv4 address: [here's where to find it](siglent-sdm.md#connect-it). Or plug its USB cable in, which works only for the USB IDs that we know. <!-- untested: sdm-usb-ids --> We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Switch its second display (Dual) off first, and look what's in its amps jack and on the rear VM Comp connector. Beamfind doesn't measure current with it ([why](siglent-sdm.md#read-this-first)). <!-- untested: sdm-no-current -->

For an **HP 34401A or 3456A behind a GPIB adapter**, the scan shows nothing. Tell Claude the adapter's IPv4 address, such as `192.0.2.10`, and the GPIB address set on the meter. Claude Code asks you before Beamfind connects. The adapter has to speak VXI-11 and answer `*IDN?` itself. We've tried only our own, so we can't name one to buy. A 34401A shows its address when you switch it on. Switching it off and on puts its settings back, so if it's in use, look in its I/O MENU. Nobody has tried its driver on a real one, and Claude asks whether you accept that. Look what's on its amps jack and on the rear VM Comp connector: Beamfind doesn't measure current with it ([why](meter.md#the-hp-34401a)). <!-- untested: hp34401a-no-current --> [More](bench-file.md#an-instrument-behind-a-network-adapter).

For a **Keithley 197, 197A, 175 or 175A with its IEEE-488 interface, or a 195 or 195A**, also behind a GPIB adapter, it's the same: tell Claude the adapter's IPv4 address and the meter's GPIB address, which is [on switches at the back or on its display](keithley-197-195.md#connect-it). A 197 and a 197A are confirmed. Nobody has tried a 175, 195 or 195A yet, and Claude asks whether you accept that. A 197 or 175 has to run on line power, and a 197A's CALIBRATION switch belongs on DISABLED. In current Beamfind only listens to them ([why](keithley-197-195.md#read-this-first)).

For an **HP 34401A on its RS-232 port**, you need a USB-serial cable or adapter and a null-modem cable that crosses DTR and DSR too: with three wires the meter hears and never answers. **Never use that port if the meter was changed to give pass/fail signals on it:** it can be damaged. In the meter's I/O MENU, set INTERFACE to RS-232, and look up BAUD RATE and PARITY. [The guide](meter.md#its-rs-232-port) has the steps. Then Claude asks it with `bench_identify_port`, as above. What holds for its driver, its amps jack and VM Comp is the same as behind an adapter.

For a **Keithley 2000**, you need a USB-serial cable or adapter and a straight cable, not a null modem, or a GPIB adapter that speaks VXI-11. At the meter, SHIFT, RS232 switches that port on and shows its baud rate, and SHIFT, GPIB shows the address: [here are the steps](keithley-2000.md#connect-it). TX TERM has to be LF. <!-- untested: k2000-cable --> We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Take the leads out of its AMPS jack, and look what's on the rear TRIGGER LINK connector. Beamfind doesn't measure current with it ([why](keithley-2000.md#read-this-first)). <!-- untested: k2000-amps-jack -->

For an **OWON OEL load**, read the model on its front panel first. Beamfind supports only the [nine OEL15, OEL30 and OEL60 models listed](../INSTRUMENTS.md#owon-oel-owon_oel-driver). An OEL85 isn't supported yet, so don't add one. Connect a USB-C data cable from the load's front port to the USB port it will stay in. The rear port isn't supported. Compare the serial number that Claude reads with the load's own, and check the [three bench limits](bench-file.md#load-limits-and-usb-port) against the source. Make sure [`doctor`](#3-give-your-account-access) says that the service keeps running after you log out, so that the load's timer does too.

For a **BK Precision 8500 or ITECH IT8500+ load**, look at the cable before you plug it in. **An ordinary RS-232 cable can damage the load:** it needs [the maker's own adapter](bk-8500.md#connect-it). We haven't tested its driver on a real one yet, and Claude asks whether you accept that. Leave its input unconnected until it has been added, and set it so that it doesn't [come up with its input on](bk-8500.md#read-this-first). An ITECH also needs a check at its panel before the first turn-on. Its limits and its timer work as the OWON's.

Describe what's connected to each channel, or what you'll connect. For a supply, check the proposed limits against the wiring and load. On a Keithley, a requested voltage cap also restricts the front panel. **Read every value in Claude Code's `bench_file_edit` prompt before approving.** An approval in chat doesn't count.

As soon as the first instrument is added, Claude offers to allow `bench_safe` and that instrument's off tool, if it has one, so that Claude Code doesn't stop to ask before a turn-off. It offers each later instrument's off tool when that one is added. It shows you the lines, and changes your settings only if you say yes. The other unmarked tools come at the end. [Step 6](#6-choose-which-unmarked-tools-to-allow) says what they can do.

If the last edit's prompt shows `restart: true`, Beamfind restarts by itself once the edit is saved, if the bench is idle. Otherwise Claude calls `bench_restart` when it's idle. Either loads every waiting change and briefly disconnects every session. Claude then checks `bench_status` after reconnecting. In each Claude Code session, type `/mcp`, pick `beamfind` and choose **Reconnect**, since the tool list stays the old one until then. Ask Claude to show the instrument's status, and compare it with the display. **Then type `/clear`, or start a new session, before the first real work.** Reconnect brings the new tools, but only a fresh conversation gets Beamfind's notes on the new instruments, where it has any.

To set up by hand instead, start from the small example for each instrument you have: [Keithley supply](../deploy/examples/supply.toml), [Rigol supply](../deploy/examples/supply-rigol.toml), [scope](../deploy/examples/scope.toml), [meter](../deploy/examples/meter.toml), [generator](../deploy/examples/generator.toml) or [load](../deploy/examples/load.toml). Copy them into one bench file using the [hand-edit steps](bench-file.md#editing-the-file-by-hand). Replace the serials and wiring, and choose safe limits for every supply and generator channel and for a load. For a 2220, a DP822 or a DP821, remove CH3 from both tables. A DP822's CH2 takes at most 5 V. With two supplies, give each its own name in place of `supply`.

[The full example](../deploy/bench.example.toml) shows five instruments wired to each other. If you adapt it, remove the instruments you don't have. **It leaves supply CH2 without a voltage or current limit below its rating** and requests a hardware cap only on CH3.

## 6. Choose which unmarked tools to allow

Claude Code would otherwise ask before every Beamfind call. On the lab machine, print the allow rules for your bench file:

```sh
~/.local/bin/beamfindd --print-permissions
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
~/.local/bin/beamfind restart && ~/.local/bin/beamfind doctor
```

`install.sh` builds the new commit beside the running release and leaves it pending. Its last lines give you the other two commands. `beamfind restart` switches to it only when the bench is idle. That requires no lease, arming grant or pending timer, no call running and every switchable output it can read confirmed off. After an ordinary panel hand-back, the idle check reads the outputs again. If you took the panel back, the check leaves it alone and treats unconfirmed outputs as unknown. An unknown output on an instrument Beamfind can reach keeps the bench busy.

**Then reconnect every Claude Code session that was open:** type `/mcp`, pick `beamfind` and choose **Reconnect**. An open session keeps the old bridge, and with it the old rules for [a call that waits](safety.md#the-trust-boundary-claude-codes-approval-prompt).

**An instrument that's switched off or unplugged** doesn't block a restart by itself. `restart`, `beamfind status --idle` and `bench_restart` name it, with why Beamfind couldn't reach it. Any outputs it has are unknown and may be on, so look at the instrument. It blocks the restart if an output there last read on, if Beamfind began to turn one on or change it live and has no reading since, or if a timer is pending. To restart without it, make sure at the instrument that its outputs are off, then follow the whole-bench checks for [forcing a restart](#forcing-a-restart).

Beamfind notices that an instrument has gone, or is back, only when it next talks to it. This check reads the outputs of each supply, generator and load again, unless somebody holds it, it's busy or set aside after a fault, or Beamfind already couldn't reach it. A generator's panel stays usable meanwhile.

**With a load on the bench,** the idle check reads its input if nobody holds it. `beamfind status --idle` and `bench_restart` do the same. That [interrupts its panel](load.md#the-loads-panel) for under a second. If the load blocks the restart, [follow the line for its state](load.md#if-the-load-doesnt-answer-or-blocks-a-restart).

**If an update or a new driver adds an instrument,** your installed udev rule may not cover it yet. `sh deploy/install.sh` leaves that rule alone. After the restart, plug the instrument in and run `~/.local/bin/beamfind doctor`, which gives the lines for a new rule if you need one.

### If nothing answers after an update

A new version that keeps crashing as it starts can use up the number of starts systemd allows, and then the old version can't start either. `beamfind status` says it can't reach the service. Check at the instruments what's on, since Beamfind can't turn anything off meanwhile. Then, on the lab machine:

```sh
systemctl --user reset-failed beamfind.socket beamfind.service
systemctl --user start beamfind.socket
~/.local/bin/beamfind status
```

If it still doesn't answer, `journalctl --user -u beamfind.service` says why. **If it says that this version can't start with your bench file or a driver of yours, and a newer one is waiting,** as `install.sh` told you, switch to that one. `--force` skips the checks for outputs that are on, so look at the instruments first:

```sh
systemctl --user reset-failed beamfind.socket beamfind.service
~/.local/bin/beamfind restart --force
```

Without the first line systemd may still refuse every start. **If no newer one is waiting, or it can't read the file either,** correct the file or the driver until `~/.local/bin/beamfindd --check` accepts it. Then run the first three lines again.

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
| `/etc/udev/rules.d/70-beamfind-<account>.rules` | The udev rule for your account, or `70-beamfind.rules` for a group. You install it with `sudo`. `beamfind udev-rule` writes it first, beside `current` |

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
    psu["Keithley 2220/2230<br/>Rigol DP800"]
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
- **`beamfind-bridge`** relays newline-delimited JSON-RPC between its standard input and output (ssh's, when Claude Code is remote) and the service's Unix socket, `$XDG_RUNTIME_DIR/beamfind/mcp.sock`. It uses only Python's standard library. If the service restarts, the bridge reconnects with the same session token, so the session keeps its leases (an arming grant ends with the restart) and Claude Code never sees the restart. A call in flight at that moment is answered "may or may not have run: check `bench_status`". A call made while the service is away waits for it, up to 15 seconds. After that it's answered as not sent, and it never runs. `bench_safe` and the off tools are passed on however late.
- **`beamfind.socket`** is a systemd user socket (mode 0600, in a 0700 directory). The first connection starts **`beamfindd`**, the service, which then keeps running. With lingering on, it runs with nobody logged in.
- **Inside `beamfindd`:** the MCP server, the tool registry, leases, arming grants, the intent journal and audit log, and one worker thread and queue per instrument. Each worker runs whole sequences through its instrument's driver.
- **The scope, supply and generator drivers** speak SCPI (Standard Commands for Programmable Instruments, the text command language most bench instruments use, such as `VOLT 5` or `MEAS:CURR? CH1`) through the kernel's `usbtmc` driver. The instrument is found by USB vendor and product ID and serial number through sysfs on every open, since device numbers change when devices re-enumerate.
- **The meter driver** finds the cable by its USB IDs and serial on each open, then checks the meter over RS-232. It sends one command per line and reads through the meter's prompt.
- **The load driver** finds the load by its USB IDs and the USB port it's plugged in to. It sends nothing but `*IDN?` until the model and the load's own serial number match. A BK 8500 or ITECH IT8500+ doesn't know `*IDN?`, so it gets its makers' own question for the same in its place.
- **The catalog** for each instrument family (`catalogs/keithley2230.json`, `catalogs/rigol_dp800.json`, `catalogs/tek_mso2000.json`, `catalogs/tek_afg.json`, `catalogs/fluke45.json` or `catalogs/owon_oel.json`) is written by hand: every command form with its effect class, arguments, ranges and whether the bench verified it. An index of the manual's command headers (header, group and page) beside it lets `command_search` say a command exists even when it isn't in the catalog.
- **Drivers** are Python modules: the built-in ones, drop-in files in `~/.config/beamfind/instruments/` (the `instruments` folder beside the bench file), or packages that declare a `beamfind.instruments` entry point.
- **The `beamfind` command line** on the lab machine talks to the same socket:
  - `beamfind status [--json]`: the bench's status; `beamfind status --idle` says whether it's idle (exit 0 idle, 3 busy, 4 no answer) and names any instrument it couldn't reach.
  - `beamfind safe [--json]` runs `bench_safe`, skipping the meter. It exits 0 only when Beamfind confirms that every switchable output is off. **Success does not mean electrical isolation.** The summary lists the generator's Trigger Out, which keeps pulsing unless the generator is in DC mode.
  - `beamfind log [-n N] [--json]`: the newest audit records.
  - `beamfind restart [--force]`: promote a pending release, or restart the current one, only when the bench is idle.
  - `beamfind doctor`: whether the service can open what's plugged in, and what to paste if it can't. It exits 0 only if nothing is left to fix.
  - `beamfind udev-rule [--out FILE] [--cable PORT ...] [--group NAME]`: the udev rule that gives your account, or a group, the instruments. It installs nothing.

## Limitations

- **Not on PyPI.** It deploys from a git clone.
