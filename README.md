# Codex Auto-Activate

**Start your next Codex 5-hour window the instant the old one resets, so you never waste a window.**

Paid Codex (OpenAI) plans give you usage in a rolling **5-hour primary window**
(`P5h`), but the clock does not start until you use it. After a window resets it
simply waits, for as long as it takes, until your next request. So if a window
resets while you are asleep or away, it does not tick in the background: it just
sits there, and every hour it waits is an hour of usage you never get back. The
window is always waiting for *you*.

Flip that around and activate the instant each window resets, and your windows
run **back to back with no gaps**. That is the maximum number of 5-hour windows
your plan can fit into a day, and so the most total usage it can ever give you.

This is a tiny headless daemon that does exactly that. It watches the exact reset
timestamp for your account and runs one minimal `codex exec` prompt the moment
the window rolls over, so you are always in a fresh window instead of waiting to
open one.

> Single Python file, zero pip dependencies (standard library only), MIT.

It is the activation sibling of
[codex-usage-monitor](https://github.com/Corread8/codex-usage-monitor): that one
*shows* your usage, this one *acts* on the reset.

## How it works

A four-phase state machine, per account, looping forever:

```
POLL  ->  WAIT  ->  RAPID-POLL  ->  ACTIVATE  ->  (repeat)
```

1. **POLL.** Launches a local `codex app-server` and reads your account rate
   limits (`account/rateLimits/read`) to get the primary 5-hour window's reset
   time. A free plan exposes no `P5h` window, so it is detected and skipped.
2. **WAIT.** Sleeps until a few seconds before the reset, in 5-minute chunks,
   re-checking in case the window shifts server-side.
3. **RAPID-POLL.** Watches gently for the window to actually roll over.
4. **ACTIVATE.** Runs a tiny, sandboxed, read-only `codex exec` prompt to open
   the new window. The CLI exiting successfully *is* the activation; the
   follow-up usage check is best-effort confirmation only and never turns a
   successful run into a reported failure.

Everything it reads comes from your own signed-in Codex CLI. It reuses that
login (`auth.json` under your Codex home); it never asks for your password and
stores no credentials of its own.

## Requirements

- **Python 3.9+** (standard library only, no `pip install`).
- The **Codex CLI** (`codex`) on your `PATH`, signed in to a **paid** plan with
  a 5-hour window. Run `codex` once and sign in with your ChatGPT/OpenAI account.
- Linux with **systemd** for the background service (the daemon itself runs
  anywhere Python and `codex` do).

## Setup

```bash
git clone https://github.com/Corread8/codex-auto-activate
cd codex-auto-activate

# Confirm it can read your account and usage (no activation happens):
python3 codex_auto_activate.py --once
```

`--once` prints the primary (5h) and secondary (7d) windows for your account and
exits. When that looks right, install it as a background service:

```bash
python3 codex_auto_activate.py install
```

This writes a systemd **user** unit with absolute paths, `Restart=always`, and
your node directory on `PATH`, enables **linger** (so it keeps running across
logouts and reboots), and starts it. Check it:

```bash
systemctl --user status codex-auto-activate
journalctl --user -u codex-auto-activate -f
```

To remove it: `python3 codex_auto_activate.py uninstall`.

### Multiple accounts / a non-standard Codex home

The daemon watches `$CODEX_HOME` (default `~/.codex`). To watch a different home,
or several at once, pass comma-separated paths:

```bash
python3 codex_auto_activate.py --home ~/.codex,~/.codex-work --once
# or bake it into the service:
python3 codex_auto_activate.py --home ~/.codex-work install
# or set the AUTO_CODEX_HOMES environment variable.
```

## Usage

| Command | What it does |
| --- | --- |
| `python3 codex_auto_activate.py` | Run the daemon in the foreground. |
| `python3 codex_auto_activate.py --once` | Print current usage once and exit (no activation). |
| `python3 codex_auto_activate.py --home PATHS ...` | Watch specific Codex home(s) (comma-separated). |
| `python3 codex_auto_activate.py install` | Install + enable the systemd user service. |
| `python3 codex_auto_activate.py uninstall` | Stop and remove the service. |

Logs go to `~/.local/share/codex-auto-activate/daemon.log` (rotating, 1 MB x 3)
and to the systemd journal.

## Privacy and security

- **Local only.** It talks to a `codex app-server` it launches on your own
  machine and reuses your existing Codex login. No server of its own, no
  analytics, no phone-home.
- **No credentials of its own.** It reads the existing `auth.json`; it never
  writes or transmits your token.
- **Read-only activation.** The activation prompt runs with
  `--sandbox read-only --ask-for-approval never` in `/tmp`, on the lowest
  reasoning effort, and asks the model to reply with a single word.

## Limitations and notes

- `codex app-server` and its rate-limit method are internal Codex interfaces, so
  a future Codex release could change them. If activations stop, check for an
  update here.
- A **free** plan has no 5-hour window to activate; the daemon detects this and
  idles until the account changes.
- The activation reuses whatever model your Codex install exposes, preferring a
  small model on low reasoning effort to keep the cost negligible.

## License

MIT. See [LICENSE](LICENSE).

---

*Not affiliated with or endorsed by OpenAI. "Codex" is a product of OpenAI. This
is an independent, unofficial utility.*
