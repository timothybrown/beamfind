# benchtop

A web page for your bench. It shows what each instrument last read, in a display like its own, and has a Stop for everything. Claude can put plots and pictures on its whiteboard. It's for a screen beside the bench, a tablet or a phone.

benchtop is an extra for [Beamfind](../README.md), which it needs on the same computer. It sees the bench through [Beamfind's door](../guide/door.md), so it can look, have the instruments read and stop them, and can't turn anything on.

**Its Stop is an extra.** [Know the stop at the panel](../guide/safety.md#bench-safety-rules) before you turn anything on.

## Install it

On the lab machine, in the Beamfind folder, once Beamfind runs:

```sh
sh benchtop/install.sh
```

Then open <http://localhost:8137>. To update benchtop, run the same line again after `git pull`. `sh benchtop/install.sh --remove` takes it away.

**On some systems, such as Ubuntu 26.04, the page's process isn't closed off.** It could then reach Beamfind's main socket, so a fault in it could do more than look, read and stop. `install.sh` says so if yours is one.

To see what it finds, run `~/.local/share/benchtop/venv/bin/benchtop --check`.

## Open it from a phone

At first only the lab machine itself can open the page. To change that, edit `~/.config/benchtop/benchtop.toml`:

```toml
listen = "0.0.0.0"
names = ["bench.example.net"]   # only for a name that the page says it doesn't know
```

Then run `systemctl --user restart benchtop`, and open `http://` with the lab machine's name or address and `:8137`.

**With `0.0.0.0`, everybody on every network that this computer is on can see the bench and the whiteboard, and read and stop the bench.** There's no login. Nobody there can turn anything on.

## Let Claude use the whiteboard

Claude needs one more line for that. With Claude Code on the lab machine:

```sh
claude mcp add --scope user benchtop -- "$HOME/.local/share/benchtop/venv/bin/benchtop-mcp"
```

With Claude Code on another computer, with the lab machine's name from your ssh settings in place of `lab-host`:

```sh
claude mcp add --scope user benchtop -- ssh -T -o BatchMode=yes -o ServerAliveInterval=15 lab-host .local/share/benchtop/venv/bin/benchtop-mcp
```

Then ask Claude to show you its last capture.

- **Recordings and scope pictures** come from Beamfind, and the page says when they were taken. They always work.
- **Plots and pictures that Claude made** come straight from Claude's computer, and nobody has checked them. The page says so. If that's another computer, the page must listen on `0.0.0.0`, as for a phone.
- **Each sheet keeps its own copy,** so it's still there when Beamfind has deleted the recording. The newest 50 stay, in `~/.local/state/benchtop`.
- **Claude can't see the page,** or anything that you do on it.

## What it shows

- **It asks an instrument only if you press Read now.** Otherwise it shows what Claude last read, and how long ago. A value goes as soon as anything changes on its instrument. After Claude turns an output on or changes its settings, you see what it's set to, such as "set 1 A", until somebody reads again. After a restart of Beamfind the rack is nearly empty until then.
- **"Was off"** means that it read off. It never says just "off", since somebody may have used the panel since, and benchtop doesn't notice that.
- **"Not counted, may be live"** names outputs that Beamfind can't read or switch off, such as a generator's Trigger Out. Stop doesn't reach them either.
- **Tap an instrument** for what it's wired to, who turned it on, and how to stop it at its panel.
- **Across the room** is the same in big letters. It's yellow while something is on.
- **When it's grey,** the page has lost its server or Beamfind, and nothing on it counts.

## Read now

One press reads every instrument that's free, and tries the ones that were off. After that the page reads them again every 5 seconds, for 5 minutes or until you end it, close the page or press Stop.

- **It changes no setting and turns nothing on.** Connecting to an instrument that was off can set a voltage cap, if your bench file asks for one. It can also free a locked panel, and stop a DMM4020 from printing readings by itself.
- **Claude comes first.** An instrument that a session is using is left alone. So is everything on a GPIB bus where a session called one in the last minute, such as during a log.
- **A Keithley 2220 or 2230 and a load are read once for each press.** Reading them takes their panel for a moment.
- **Behind a GPIB adapter** they take turns, so the last one can take a minute. Of an HP 3456A or 5335A Beamfind only listens for the next reading, so its panel stays yours. The 3456A's has no unit, since it doesn't say what it measures. They're read once for each press.
- **Scopes, the relay switch and the other meters** are only tried if they were off. Claude alone reads them.

## What Stop does

It does what `bench_safe` does: it sends every output that can be switched a stop, and ends every session's approvals. If Beamfind isn't running, it's started first. benchtop sends the stop again until Beamfind has answered, for up to two minutes, and shows every output as unknown until then. Afterwards the bar says what didn't read off.

Stop holds nothing. Claude can still ask you to turn things on again.

## Change the look

- **The colors and sizes** are at the top of [`page.css`](src/benchtop/page/page.css).
- **One instrument's display:** `[looks]` in `benchtop.toml`.
- **The words** are in [`words.py`](src/benchtop/words.py), with their tests in `tests/test_words.py`. Run them with `cd benchtop && uv run pytest`.

The fonts are [DSEG](https://github.com/keshikan/DSEG), [Archivo](https://github.com/Omnibus-Type/Archivo) and [Doto](https://github.com/oliverlalan/Doto), all under the SIL Open Font License, with their licenses beside them.
