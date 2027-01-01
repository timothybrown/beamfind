# Install

**Before you connect anything,** read [Read this first](safety.md#read-this-first) and [how to stop your instrument](safety.md#bench-safety-rules). For a meter, [check the wiring](meter.md) first. **For a supply,** turn its outputs off, disconnect everything from them, and on a Keithley turn [Output Recall](supply.md#read-this-first) off, as in [the front page's steps](../README.md#connect-a-real-instrument).

Steps 1 to 3 run on the lab machine, as the user the service will run as. Steps 4 to 6 set up the bench with Claude Code, on the lab machine itself or on another computer.

## Requirements

**Lab machine:**
- Linux with systemd user services. For most instruments on USB, the kernel's `usbtmc` module.
- For one on a serial cable, the module of its USB-serial chip, which gives it a `/dev/ttyUSBn` node. An OWON load or SPE supply has a `ch341` chip inside, and the makers' adapters for a BK Precision 8500 or ITECH IT8500+ load need `pl2303`.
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

**A meter, a load, or a Korad, OWON or E3631A supply** has a serial port, `/dev/ttyUSBn` or `/dev/ttyACMn`. Beamfind can't tell what's on a cable, so the rule covers one only if you name it with `--cable`. `doctor` shows the line for each cable the service can't open. The rule finds the cable by its USB IDs and its USB serial number, so it still works if the port's number changes. A cable without a serial number is found by the USB port it's in, so keep it there. Another program, such as `brltty`, must not be using it.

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

For an instrument on a serial cable, trace the cable yourself. `bench_scan` lists cables under `serial_ports` without opening them. `can_open` reports read and write access, for USB instruments too. A null value means the node couldn't be inspected. If it's false, run [`beamfind doctor`](#3-give-your-account-access), then scan again. For a meter, have its RS-232 menu and [wiring details](meter.md#using-the-meter) handy.

**What's on a serial cable has to say who it is before you can add it.** Beamfind can't tell what's on a cable, so Claude asks you. Switch the instrument on, and make sure no other program uses the port. Claude then calls `bench_identify_port`, and Claude Code asks you each time. Check the port, driver, cable and line settings, and scroll up if the prompt says there are more lines. Opening a port can reset some boards, so say no if the cable might go to something else. If there's no answer, read the baud rate in the instrument's menu again, then close the menu: a meter doesn't answer while it's open. Each new try asks you again. If you haven't read a meter's speed in its menu, one approval can cover all the speeds the menu has. Beamfind opens the port once and tries them in the order the prompt gives, until one answers.

**Most drivers are written from the maker's manual.** Where nobody has confirmed yours on a real one, Claude says so and asks whether you accept that. Every instrument has [a page of its own](../README.md#is-my-instrument-supported): read its "Read this first" before the first turn-on. Have this ready:

| Instrument | What to connect, and to look at first |
|---|---|
| **Anything on GPIB** | An adapter that speaks VXI-11 and answers `*IDN?` itself. We've tried only our own, so we can't name one to buy. Tell Claude its IPv4 address, such as `192.0.2.10`, and the GPIB address set on the instrument. The scan shows nothing of it. [More](bench-file.md#an-instrument-behind-a-network-adapter). An HP 3488A or 34401A can be behind [an AR488](bench-file.md#an-instrument-behind-an-ar488) on USB, and these two and a TDS 540C, 754C or 784C behind [a UsbGpib](bench-file.md#an-instrument-behind-a-usbgpib). We've tried the AR488 with the 3488A alone, <!-- untested: ar488-switch --> and nobody has tried the UsbGpib yet <!-- untested: usbgpib-instruments --> |
| **Anything on its own network port** | Tell Claude its IPv4 address, from its network menu. [More](bench-file.md#an-instrument-on-its-own-network-port) |
| Rigol DS1000Z, DS1000Z-E, DHO800, DHO900, MSO5000, MHO900 and MHO98, Siglent SDS800X HD, 1000X HD, 2000X HD, 2000X Plus, SDS1000X-E and SDS1000X-U | USB, or its network port. For a DS1000Z's or DS1000Z-E's, unplug its USB cable first. An SDS1202X-E has only that port. Whether a recording is new is a best guess on these, and each result says so. Beamfind switches off the generator in a Rigol, not the one in a Siglent. Their pages: [DS1000Z](rigol-ds1000z.md), [DHO](rigol-dho800.md), [Siglent](siglent-sds800x-hd.md), [SDS1000X-E and X-U](siglent-sds1000x-e.md) |
| Keysight InfiniiVision 2000 X, 3000 X and 3000T | USB, or the network with its LAN/VGA module. [Its page](keysight-infiniivision.md) |
| Tektronix AFG2021, AFG3021B | Trace both CH1 and Trigger Out. Check the [load and peak limits](bench-file.md#generator-wiring-and-limits) before approving them |
| Siglent SDG2000X, SDG1000X | Its [network port](siglent-sdg.md#connect-it). USB works too, but owners have had trouble with it on Linux. <!-- untested: sdg-network-first --> Find its two Output keys |
| Rigol DG1000Z | Its [network port or USB](rigol-dg1000z.md#connect-it). Find its two Output keys and its Help key |
| Rigol DG800 or DG900 | [USB, or a USB network adapter](rigol-dg800.md#connect-it). Find its Output keys and its Help/Local key |
| Keysight 33210A or 33220A | [USB, its network port or GPIB](keysight33220a.md#connect-it). Find its Output key and its Local key. Its Sync socket is live from the factory |
| Rigol DP800 | USB, if you can. [What to switch off at its panel](rigol-dp800.md#before-the-first-turn-on) |
| HP or Agilent 66xx | GPIB. Under its **Address** key, `LANG` has to say `SCPI`. [What to watch with a battery](hp66xx.md#with-a-battery-on-it) |
| HP E3631A | A USB-serial cable and a null modem that crosses DTR and DSR too, for this supply alone, or GPIB. Choose which under its **I/O Config** key. Switch it off and on once, with nothing connected. [The steps](hp-e3631a.md#connect-it), and [what never to connect](hp-e3631a.md#before-you-connect-something) |
| Korad KA3005P and its kin | Its USB cable, or a USB-serial cable to its RS-232 port, for this supply alone. Tell Claude which one it is. Keep its power button in reach |
| OWON SPE, Kiprim DC310S | Its USB cable. Tell Claude that it's there: the scan shows only a USB-serial chip that many things have. [Two things to switch off at its panel](owon-spe.md#read-this-first) |
| Siglent SPD3303X, SPD3303X-E | USB. [What to watch with a battery](siglent-spd3303x.md#with-a-battery) |
| Siglent SPD1305X, SPD1168X | USB. [Look whether it's in 4-wire sense](siglent-spd1000x.md#4-wire-sense) |
| Keysight 34460A, 34461A, 34465A and 34470A | Its USB cable straight in, or its network port. A 34470A by its network port only, so far. Look which current jack holds a lead, front and rear, and what's on the rear VM Comp connector |
| Siglent SDM3045X, SDM3055, SDM3065X, SDM4055A, SDM4065A | Its [network port](siglent-sdm.md#connect-it), or USB, which works only for the USB IDs that we know, and not yet for the last two. <!-- untested: sdm-usb-ids --> Switch its second display (Dual) off first. Look what's in its amps jack and on the rear VM Comp connector |
| HP 34401A | GPIB, or a USB-serial cable and a null modem that crosses DTR and DSR too ([the steps](meter.md#its-rs-232-port)). **Never use its RS-232 port if the meter was changed to give pass/fail signals on it:** it can be damaged. Look what's on its amps jack and on the rear VM Comp connector. |
| Fluke 8845A, 8846A, Tektronix DMM4040, DMM4050 | A USB-serial cable and a null modem, or GPIB ([the steps](fluke-8846a.md#connect-it)). Not its network port. Switch its second display off. Look what's in both amps jacks, front and rear, and on the rear TRIG I/O connector |
| HP 3457A | GPIB. [Save its calibration first](meter.md#the-hp-3457a-behind-a-network-adapter), with a program made for that |
| HP 3478A | GPIB. Check that its CAL ENABLE switch is off, and look [what's on its A terminal](meter.md#the-hp-3478a-behind-a-network-adapter) |
| Keithley 2000 | GPIB, or a USB-serial cable and a straight cable, not a null modem ([the steps](keithley-2000.md#connect-it)). <!-- untested: k2000-cable --> Take the leads out of its AMPS jack, and look what's on the rear TRIGGER LINK connector <!-- untested: k2000-amps-jack --> |
| Keithley 197, 175, 195 and their A models | GPIB. A 197 or 175 has to run on line power, and a 197A's CALIBRATION switch belongs on DISABLED. In amps the leads [short what they touch](keithley-197-195.md#read-this-first) |
| OWON OEL load | A USB-C data cable from its **front** port to the USB port it will stay in, or three wires to its [rear port](load.md#its-rear-port), **never a ready-made RS-232 cable**. An OEL85 isn't supported: read the model on its front panel, and look for it [in the list](../INSTRUMENTS.md#owon-oel-owon_oel-driver). Check the [three bench limits](bench-file.md#load-limits-and-usb-port) against the source |
| BK Precision 8500, ITECH IT8500+ | **An ordinary RS-232 cable can damage it:** it needs [the maker's own adapter](bk-8500.md#connect-it). Leave its input unconnected until it has been added, and set it so that it doesn't [come up with its input on](bk-8500.md#read-this-first). An ITECH also needs a check at its panel before the first turn-on |

**For a generator, a load or any supply but a Keithley,** make sure [`doctor`](#3-give-your-account-access) says that the service keeps running after you log out. Their timer runs in it.

Describe what's connected to each channel, or what you'll connect. For a supply, check the proposed limits against the wiring and load. Claude suggests 0 V for an unused output. For a first try with nothing connected, ask for a low limit instead, such as 2 V and 0.5 A, or even 1 V needs an approved raise. On a Keithley, a requested voltage cap also restricts the front panel. **Read every value in Claude Code's `bench_file_edit` prompt before approving.** An approval in chat doesn't count.

As soon as the first instrument is added, Claude offers to allow `bench_safe` and that instrument's off tool, if it has one, so that Claude Code doesn't stop to ask before a turn-off. It offers each later instrument's off tool when that one is added. It shows you the lines, and changes your settings only if you say yes. The other unmarked tools come at the end. [Step 6](#6-choose-which-unmarked-tools-to-allow) says what they can do.

If the last edit's prompt shows `restart: true`, Beamfind restarts by itself once the edit is saved, if it has [nothing of its own under way](#updating). Otherwise Claude calls `bench_restart` later. Either loads every waiting change and briefly disconnects every session. Claude then checks `bench_status` after reconnecting. In each Claude Code session, type `/mcp`, pick `beamfind` and choose **Reconnect**, since the tool list stays the old one until then. Ask Claude to show the instrument's status, and compare it with the display. **Then type `/clear`, or start a new session, before the first real work.** Reconnect brings the new tools, but only a fresh conversation gets Beamfind's notes on the new instruments, where it has any.

To set up by hand instead, start from the small example for each instrument you have: [Keithley supply](../deploy/examples/supply.toml), [Rigol supply](../deploy/examples/supply-rigol.toml), [scope](../deploy/examples/scope.toml), [meter](../deploy/examples/meter.toml), [generator](../deploy/examples/generator.toml) or [load](../deploy/examples/load.toml). Copy them into one bench file using the [hand-edit steps](bench-file.md#editing-the-file-by-hand). Replace the serials and wiring, and choose safe limits for every supply and generator channel and for a load. For a 2220, a DP822 or a DP821, remove CH3 from both tables. A DP822's CH2 takes at most 5 V. With two supplies, give each its own name in place of `supply`.

[The full example](../deploy/bench.example.toml) shows five instruments wired to each other. If you adapt it, remove the instruments you don't have. **It leaves supply CH2 without a voltage or current limit below its rating** and requests a hardware cap only on CH3.

## 6. Choose which unmarked tools to allow

Claude Code would otherwise ask before every Beamfind call. On the lab machine, print the allow rules for your bench file:

```sh
~/.local/bin/beamfindd --print-permissions
```

**Review what these can do before you allow them.** They're ordinary settings, but they can act on a live circuit:

- **`afg_configure` and `afg_trigger`:** [live generator changes](generator.md#using-the-generator).
- **`meter_configure`, `meter_measure` and `command_set`:** the [meter's effects](meter.md#measure-current), such as passing current through the circuit or opening it.
- **`load_configure`:** [what a load's approval allows](load.md#what-a-loads-approval-allows).
- **`switch_select` and `switch_open_all`:** they [move relays](hp3488a.md#read-this-first), whatever is wired to them.

Then merge the tools you want from its `permissions.allow` list into `~/.claude/settings.json` on the machine where Claude Code runs. **Allow at least `bench_safe` and each instrument's off tool,** such as `supply_output_off`, `afg_output_off` or `load_input_off`, so that Claude Code doesn't stop to ask before a turn-off.

The list names every unmarked tool, one by one, never a wildcard. The marked tools aren't in it, and would prompt anyway. Tool names follow your instrument names, so regenerate it when you add or rename an instrument or upgrade to get new unmarked tools such as `supply_limits_lower`. `deploy/claude/permissions.json` shows the output for the supply alone. Run the command above for your own bench.

## Updating

```sh
git pull                 # in your clone on the lab machine
sh deploy/install.sh
~/.local/bin/beamfind restart && ~/.local/bin/beamfind doctor
```

`install.sh` builds the new commit beside the running release and leaves it pending. Its last lines give you the other two commands. `beamfind restart` switches to it only when Beamfind itself has nothing under way.

**A restart waits for what Beamfind itself is doing:** a call that runs, an approval or a reservation that stands, a timer, a stop under way, and an output that Beamfind turned on. An output that you turned on stays as it is, and an instrument that's switched off holds nothing up. The answer names both. An instrument that Beamfind set aside after a fault holds it up too, until a stop has read its outputs off.

**A restart takes the panel of a Keithley supply or a load for a moment,** so a value that you're typing in there can be lost.

**Then reconnect every Claude Code session that was open:** type `/mcp`, pick `beamfind` and choose **Reconnect**. An open session keeps the old bridge, and with it the old rules for [a call that waits](safety.md#the-trust-boundary-claude-codes-approval-prompt). **Then type `/compact` or `/clear`.** A session that had already used Beamfind's tools seems to keep their old descriptions until then.

**An instrument that's switched off or unplugged** doesn't block a restart, even if Beamfind had turned an output of it on. `restart`, `beamfind status --idle` and `bench_restart` name it, with why Beamfind couldn't reach it. Any outputs it has are unknown and may be on, so look at the instrument. If Beamfind had turned one on, the next start still says so, until that output has read off. Only a pending timer or a stop under way there blocks the restart. If the instrument is gone for good, have Claude [remove it](bench-file.md#changing-the-bench-with-claude), and it blocks nothing any more. To restart without it but keep it, make sure at the instrument that its outputs are off, then follow the whole-bench checks for [forcing a restart](#forcing-a-restart).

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
| `~/.local/state/beamfind/` | The journal, audit log, leases, limits record and bench-file history |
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
        cable["serial port<br/>/dev/ttyUSBn or /dev/ttyACMn"]
        kern["usbtmc kernel driver<br/>/dev/usbtmcN"]
    end
    usb["Supplies, scopes, generators<br/>and meters on USB"]
    ser["Meters, loads and supplies<br/>on a serial port"]
    net["Instruments on the network,<br/>or behind a GPIB adapter"]
    cc -->|"stdio over ssh"| bridge
    ccl -->|"stdio"| bridge
    bridge -->|"Unix socket"| sock
    cli -->|"Unix socket"| sock
    sock --> daemon
    daemon -->|"one worker per instrument"| kern
    kern -->|"USB"| usb
    daemon --> cable
    cable --> ser
    daemon -->|"VXI-11"| net
```

- **Claude Code** starts `beamfind-bridge` as a stdio MCP server. On the lab machine itself it runs `~/.local/bin/beamfind-bridge` directly. From another computer it runs it over ssh, as `ssh -T -o BatchMode=yes -o ServerAliveInterval=15 lab-host '~/.local/bin/beamfind-bridge'`.
- **`beamfind-bridge`** relays newline-delimited JSON-RPC between its standard input and output (ssh's, when Claude Code is remote) and the service's Unix socket, `$XDG_RUNTIME_DIR/beamfind/mcp.sock`. It uses only Python's standard library. If the service restarts, the bridge reconnects with the same session token, so the session keeps its leases (an arming grant ends with the restart) and Claude Code never sees the restart. A call in flight at that moment is answered "may or may not have run: check `bench_status`". One made while the service is away [waits for it](safety.md#the-trust-boundary-claude-codes-approval-prompt).
- **`beamfind.socket`** is a systemd user socket (mode 0600, in a 0700 directory). The first connection starts **`beamfindd`**, the service, which then keeps running. With lingering on, it runs with nobody logged in.
- **Inside `beamfindd`:** the MCP server, the tool registry, leases, arming grants, the intent journal and audit log, and one worker thread and queue per instrument. Each worker runs whole sequences through its instrument's driver.
- **The drivers** speak the instrument's own language, mostly SCPI, the text commands of most bench instruments, such as `VOLT 5`. Over USB that goes through the kernel's `usbtmc` driver or a serial port, and over a network by VXI-11. An instrument on USB is found by its USB IDs and its serial number or USB port on every open, since device numbers change. Who it is gets [checked before any setting](safety.md#identity-journal-and-crashes).
- **The catalog** for each instrument family (in `catalogs/`) is written by hand: every command form with its effect class, arguments, ranges and whether the bench verified it or which page of a manual it's from. An index of the manual's command headers (header, group and page) beside it lets `command_search` say a command exists even when it isn't in the catalog.
- **Drivers** are Python modules: the built-in ones, drop-in files in `~/.config/beamfind/instruments/` (the `instruments` folder beside the bench file), or packages that declare a `beamfind.instruments` entry point.
- **The `beamfind` command line** on the lab machine talks to the same socket:
  - `beamfind status [--json]`: the bench's status; `beamfind status --idle` says whether it's idle (exit 0 idle, 3 busy, 4 no answer) and names any instrument it couldn't reach and any output that you turned on.
  - `beamfind safe [--json]` runs `bench_safe`. It exits 0 only when Beamfind confirms that every switchable output is off. **Success does not mean electrical isolation.** The summary lists the generator's Trigger Out, which keeps pulsing unless the generator is in DC mode.
  - `beamfind log [-n N] [--json]`: the newest audit records.
  - `beamfind restart [--force]`: promote a pending release, or restart the current one, once Beamfind has [nothing of its own under way](#updating).
  - `beamfind doctor`: whether the service can open what's plugged in, and what to paste if it can't. It exits 0 only if nothing is left to fix.
  - `beamfind demo`: [a simulated bench](simulator.md), which Claude Code starts by itself in the `demo` folder.
  - `beamfind udev-rule [--out FILE] [--cable PORT ...] [--group NAME]`: the udev rule that gives your account, or a group, the instruments. It installs nothing.

## Limitations

- **Not on PyPI.** It deploys from a git clone.
