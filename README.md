# Claude Session Monitor

See **every Claude Code session running on a machine** — which directory each one
is in, whether it's active or idle, its renamed title, and exactly which tmux
pane to jump to it — in your terminal **or** a self-hosted browser dashboard.
Zero dependencies: one Python file, standard library only.

It exists because once you run more than a couple of `claude` sessions across
tmux panes, it's easy to lose track of which is which and where.

![Claude Session Monitor dashboard](docs/screenshot.png)

*(Screenshot uses built-in demo data — run `claude-sessions --serve --demo` to
see it yourself.)*

---

## What it shows

- **All sessions, active and inactive.** Active = a `claude` process is running
  (busy or idle). Inactive = a past session that has a transcript but no live
  process.
- **Name** — the title you set with `/rename`, for both live and past sessions.
- **Directory** each session is working in.
- **tmux target** (`session:window.pane`) for live sessions — click to copy the
  `tmux attach …` command and jump straight to it.
- **Last active** time and the opening **topic** of each session.
- A **file tree** of the working root with collapsible folders (web) marking
  which directories have active sessions.
- Filter by status / directory / tmux session (web).

## Requirements

- **Linux** (reads `/proc`).
- **Python 3.8+** — standard library only, nothing to `pip install`.
- **[Claude Code](https://claude.com/claude-code)** — the sessions you want to
  see. Their transcripts live under `~/.claude` (or `$CLAUDE_CONFIG_DIR`).
- **tmux** *(optional)* — needed for the tmux/jump columns; everything else
  works without it.

## Install

```bash
git clone https://github.com/jayeshkaithwas/claude-session-monitor.git ~/.local/share/claude-session-monitor
mkdir -p ~/.local/bin
ln -sf ~/.local/share/claude-session-monitor/claude-sessions.py ~/.local/bin/claude-sessions
chmod +x ~/.local/share/claude-session-monitor/claude-sessions.py
# make sure ~/.local/bin is on PATH, then:
claude-sessions
```

> The web dashboard serves `web/index.html` from next to the script, so keep the
> repo intact and symlink the script (the symlink is resolved with `realpath`).

### Installing with an AI assistant (Claude Code, Cursor, …)

Most people will just tell their coding agent *“install this on our machine.”*
Paste the block below to the agent — it is deterministic and self-verifying:

````text
Install the "claude-session-monitor" tool from
https://github.com/jayeshkaithwas/claude-session-monitor on this machine.

Steps:
1. Confirm prerequisites: Linux, `python3 --version` >= 3.8, and `git`. tmux is
   optional (only needed for the tmux/jump columns).
2. Clone the repo to ~/.local/share/claude-session-monitor (or /opt if installing
   system-wide).
3. Symlink the script onto PATH as `claude-sessions`:
     ln -sf <repo>/claude-sessions.py ~/.local/bin/claude-sessions
   Ensure ~/.local/bin is on PATH (add it to the shell profile if not).
4. There is nothing to pip-install — it is Python standard library only.
5. Verify the terminal view:
     claude-sessions
   It should print a table of Claude Code sessions (or "no running sessions").
6. For the browser dashboard, run:
     claude-sessions --serve
   then open http://localhost:8787 . To preview with fake data:
     claude-sessions --serve --demo
7. Do NOT expose `--serve` on a public interface without `--token` (see Security).
   It reveals working directories, session names and topics.
````

## Usage

```bash
claude-sessions              # one-shot snapshot in the terminal
claude-sessions -w           # live terminal view, refresh every 3s
claude-sessions -w 5         # …every 5s
claude-sessions --jump 1234  # print the tmux command to reach session PID 1234
claude-sessions --root ~/code   # show a different directory in the tree
claude-sessions --no-color   # plain output (pipes, logs)
```

### Browser dashboard

```bash
claude-sessions --serve                 # http://127.0.0.1:8787 (localhost only)
claude-sessions --serve 0.0.0.0:8787 --token "$(openssl rand -hex 16)"
claude-sessions --serve --demo          # synthetic data, for screenshots/trying it
```

The page auto-refreshes every 5s, has a resizable collapsible file-tree sidebar,
and lets you filter and copy attach-commands.

### Always-on (optional)

Sample `systemd` units are in [`systemd/`](systemd/):

- `claude-sessions-web.service` — keep the dashboard running.
- `claude-sessions-json.service` — instead of serving, write a JSON snapshot on
  an interval (`--json-loop`) so you can embed the data in your own app/frontend.

```bash
claude-sessions --json                      # one JSON snapshot to stdout
claude-sessions --json-loop 5 --out /tmp/sessions.json   # refresh a file every 5s
```

## Security

`--serve` binds to `127.0.0.1` by default — only reachable from the same
machine. The data (directories, session names, topics) is sensitive, so if you
bind to `0.0.0.0` to reach it from elsewhere, **always** add `--token` and/or put
it behind an authenticating reverse proxy or an SSH tunnel:

```bash
ssh -L 8787:127.0.0.1:8787 you@host    # then browse http://localhost:8787
```

## How it works

No database, no agent injected into Claude — it just reads what's already on the
box:

| Signal | Source |
|---|---|
| Running sessions | `/proc` scan for `claude` processes |
| Working directory | `/proc/<pid>/cwd` |
| Session id · name · busy/idle | `~/.claude/sessions/<pid>.json` |
| PID-reuse validation | `procStart` vs `/proc/<pid>/stat` field 22 |
| Inactive sessions · topics · renames | transcripts in `~/.claude/projects/` (mtime-cached) |
| tmux pane | join the process tty to `tmux list-panes` |

## License

[MIT](LICENSE)
