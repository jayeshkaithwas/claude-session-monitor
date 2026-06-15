#!/usr/bin/env python3
"""
claude-sessions — a dashboard of every running Claude Code session on this box,
which directory each one lives in, and which tmux pane to jump to it, plus a
tree of /root marked with where sessions are active.

Usage:
    claude-sessions               one-shot snapshot
    claude-sessions -w            live view, refresh every 3s (Ctrl-C to quit)
    claude-sessions -w 5          live view, refresh every 5s
    claude-sessions --tree-depth 3
    claude-sessions --no-tree     just the session table
    claude-sessions --files       include files (not just dirs) in the tree
    claude-sessions --jump PID    print the tmux command to reach that session
    claude-sessions --no-color

No dependencies beyond the Python 3 standard library.
"""
from __future__ import annotations
import argparse
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

# Claude Code stores per-project transcripts and per-pid session metadata under
# ~/.claude (override with CLAUDE_CONFIG_DIR). ROOT is the directory shown in the
# file tree; default to $HOME, override with --root.
HOME = os.path.expanduser("~")
CLAUDE_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
ROOT = HOME
PROJECTS_DIR = os.path.join(CLAUDE_DIR, "projects")

# Directories we never want to descend into for the tree view.
TREE_SKIP = {
    "node_modules", ".git", "__pycache__", ".cache", ".venv", "venv",
    "dist", "build", ".next", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "site-packages", ".npm", ".cargo", ".rustup", "ms-playwright",
}

# ---------------------------------------------------------------- colour ----
class C:
    enabled = True
    @classmethod
    def wrap(cls, s, code):
        return f"\033[{code}m{s}\033[0m" if cls.enabled else s
    @classmethod
    def bold(cls, s):   return cls.wrap(s, "1")
    @classmethod
    def dim(cls, s):    return cls.wrap(s, "2")
    @classmethod
    def green(cls, s):  return cls.wrap(s, "32")
    @classmethod
    def yellow(cls, s): return cls.wrap(s, "33")
    @classmethod
    def blue(cls, s):   return cls.wrap(s, "34")
    @classmethod
    def cyan(cls, s):   return cls.wrap(s, "36")
    @classmethod
    def red(cls, s):    return cls.wrap(s, "31")
    @classmethod
    def magenta(cls, s):return cls.wrap(s, "35")


# ---------------------------------------------------------------- helpers ---
def sh(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return ""


def read_cmdline(pid: str) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [a for a in f.read().split(b"\0") if a]  # bytes list
    except OSError:
        return []


def proc_cwd(pid: str) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def hum_dur(secs: int) -> str:
    if secs < 0:
        secs = 0
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m, _ = divmod(r, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m"
    return f"{secs}s"


def encode_project(path: str) -> str:
    """Replicate Claude Code's project-dir encoding: non-alnum -> '-'."""
    return re.sub(r"[^a-zA-Z0-9]", "-", path)


# ------------------------------------------------------------ discovery -----
def discover_sessions() -> list[dict]:
    """Return one dict per live Claude Code session process."""
    sessions = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        argv = read_cmdline(pid)
        if not argv:
            continue
        argv0 = argv[0].decode("utf-8", "replace")
        args = " ".join(a.decode("utf-8", "replace") for a in argv[1:])
        base = os.path.basename(argv0)

        is_session = False
        if base == "claude":
            is_session = True
        elif "/share/claude/versions/" in argv0 and "--session-id" in args:
            is_session = True
        if not is_session:
            continue
        # Exclude the background daemon / pty host helpers — not real sessions.
        if "daemon" in args or "bg-pty-host" in args or "--bg-pty-host" in args:
            continue
        if base == "bash":
            continue

        cwd = proc_cwd(pid)
        if cwd is None:
            continue  # vanished or not ours

        m = re.search(r"--session-id\s+([0-9a-fA-F-]+)", args)
        sid = m.group(1) if m else None

        sessions.append({"pid": pid, "cwd": cwd, "args": args, "sid": sid})

    # Enrich with ps fields (tty, uptime, rss) in one batch call.
    if sessions:
        pids = ",".join(s["pid"] for s in sessions)
        out = sh(["ps", "-o", "pid=,tty=,etimes=,rss=", "-p", pids])
        info = {}
        for line in out.splitlines():
            parts = line.split(None, 3)
            if len(parts) >= 4:
                info[parts[0]] = (parts[1], int(parts[2]), int(parts[3]))
        for s in sessions:
            tty, etimes, rss = info.get(s["pid"], ("?", 0, 0))
            s["tty"] = tty
            s["uptime"] = etimes
            s["rss_mb"] = rss // 1024
    return sessions


def discover_tmux() -> dict[str, dict]:
    """Map controlling tty (e.g. 'pts/4') -> tmux pane info."""
    fmt = "|".join([
        "#{pane_tty}", "#{session_name}", "#{window_index}",
        "#{pane_index}", "#{window_name}", "#{pane_active}",
        "#{session_attached}",
    ])
    out = sh(["tmux", "list-panes", "-a", "-F", fmt])
    panes = {}
    for line in out.splitlines():
        p = line.split("|")
        if len(p) < 7:
            continue
        tty = p[0].replace("/dev/", "")
        panes[tty] = {
            "session": p[1], "window": p[2], "pane": p[3],
            "wname": p[4], "active": p[5] == "1", "attached": p[6] != "0",
        }
    return panes


def _read_transcript(path: str) -> dict:
    """Parse a transcript file for its start time and opening human topic."""
    import json
    info = {"path": path, "start": None, "topic": None,
            "mtime": None, "sid": os.path.basename(path)[:-6]}
    try:
        info["mtime"] = os.path.getmtime(path)
    except OSError:
        pass
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                ts = d.get("timestamp")
                if ts and info["start"] is None:
                    info["start"] = ts
                if info["topic"] is None and d.get("type") == "user":
                    msg = d.get("message", {})
                    content = msg.get("content")
                    text = None
                    if isinstance(content, str):
                        text = content
                    elif isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "text":
                                text = c.get("text"); break
                    if text and not text.startswith("<"):
                        info["topic"] = " ".join(text.split())[:60]
                if info["start"] and info["topic"]:
                    break
    except OSError:
        pass
    return info


def attach_transcripts(sessions: list[dict], now: float) -> None:
    """Attribute a distinct transcript to each session in a directory.

    Within one directory we sort sessions by start time and transcripts by
    their first timestamp, then pair them up — so three sessions sharing a
    folder each get their own topic instead of all showing the newest one.
    When we know a session's exact id we honour that first.
    """
    by_dir: dict[str, list[dict]] = {}
    for s in sessions:
        s["meta"] = {"last": None, "topic": None, "sid": s.get("sid"), "approx": False}
        by_dir.setdefault(s["cwd"], []).append(s)

    for cwd, group in by_dir.items():
        proj = os.path.join(PROJECTS_DIR, encode_project(cwd))
        if not os.path.isdir(proj):
            continue
        transcripts = [_read_transcript(os.path.join(proj, f))
                       for f in os.listdir(proj) if f.endswith(".jsonl")]
        taken: set[str] = set()

        # 1) Exact session-id matches win.
        for s in group:
            if s.get("sid"):
                t = next((t for t in transcripts if t["sid"] == s["sid"]), None)
                if t:
                    s["meta"].update(last=t["mtime"], topic=t["topic"], sid=t["sid"])
                    taken.add(t["path"])

        # 2) Remaining sessions <-> remaining transcripts, paired by start time.
        rest_s = [s for s in group if s["meta"]["topic"] is None]
        rest_t = sorted([t for t in transcripts if t["path"] not in taken],
                        key=lambda t: t["start"] or "")
        rest_s.sort(key=lambda s: now - s["uptime"])  # oldest process first
        for s, t in zip(rest_s, rest_t):
            s["meta"].update(last=t["mtime"], topic=t["topic"], sid=t["sid"])
            taken.add(t["path"])
        # 3) Any session still unmatched (more sessions than transcripts):
        #    fall back to the newest transcript, flagged approximate.
        leftover = [s for s in group if s["meta"]["topic"] is None]
        if leftover and transcripts:
            newest = max(transcripts, key=lambda t: t["mtime"] or 0)
            for s in leftover:
                s["meta"].update(last=newest["mtime"], topic=newest["topic"],
                                 sid=newest["sid"], approx=True)


# ------------------------------------------------------------- rendering ----
def render_sessions(sessions, panes, now) -> str:
    lines = []
    if not sessions:
        return C.dim("  (no running Claude Code sessions found)")
    # Sort by tmux session then directory.
    def keyf(s):
        pane = panes.get(s["tty"], {})
        return (pane.get("session", "~"), s["cwd"], s["uptime"])
    sessions = sorted(sessions, key=keyf)

    header = f"  {'PID':<7} {'DIRECTORY':<22} {'UPTIME':<7} {'TMUX (attach target)':<24} TOPIC"
    lines.append(C.bold(header))
    for s in sessions:
        pane = panes.get(s["tty"])
        if pane:
            loc = f"{pane['session']}:{pane['window']}.{pane['pane']}"
            if pane["active"] and pane["attached"]:
                loc += "*"
            tmux_s = loc
        else:
            tmux_s = f"{s['tty']} (detached)"

        meta = s["meta"]
        topic = meta["topic"] or ""
        if meta["approx"] and topic:
            topic = "~" + topic  # >1 session in this dir; topic is best-effort

        cwd_disp = s["cwd"].replace(HOME, "~") or "~"
        up = hum_dur(s["uptime"])
        up_col = C.dim(f"{up:<7}") if s["uptime"] > 3 * 86400 else f"{up:<7}"

        row = (f"  {C.cyan(s['pid']):<7} {cwd_disp:<22} "
               f"{up_col} "
               f"{C.magenta(tmux_s):<24} {C.dim(topic)}")
        lines.append(row)
    lines.append("")
    lines.append(C.dim("  * = the pane you're attached to now.   ~topic = best-effort (dir has >1 session)."))
    lines.append(C.dim("  dim uptime = running >3 days (likely safe to close).   detached = no tmux pane."))
    lines.append(C.dim("  Jump to one:   claude-sessions --jump <PID>   |   tmux attach -t <session>"))
    return "\n".join(lines)


def build_tree(root, active_dirs, depth, show_files):
    """Yield printable tree lines for `root`, marking active-session dirs."""
    counts = {}
    for d in active_dirs:
        counts[d] = counts.get(d, 0) + 1
    out = []

    def walk(path, prefix, level):
        try:
            entries = sorted(os.scandir(path), key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            return
        entries = [e for e in entries if not e.name.startswith(".")]
        if not show_files:
            entries = [e for e in entries if e.is_dir()]
        # Always keep going into dirs that contain an active session even past depth.
        for i, e in enumerate(entries):
            last = i == len(entries) - 1
            conn = "└─ " if last else "├─ "
            full = e.path
            n = counts.get(full, 0)
            name = e.name
            if e.is_dir():
                if n:
                    label = C.green("● ") + C.bold(name) + C.green(f"  [{n} session{'s' if n>1 else ''}]")
                else:
                    label = C.blue(name)
            else:
                label = name
            out.append(prefix + conn + label)
            if e.is_dir() and e.name not in TREE_SKIP:
                deeper = level + 1 < depth or any(a == full or a.startswith(full + "/") for a in active_dirs)
                if deeper:
                    ext = "   " if last else "│  "
                    walk(full, prefix + ext, level + 1)

    out.append(C.bold(root) + ("  " + C.green("● = active session") if active_dirs else ""))
    walk(root, "", 0)
    return "\n".join(out)


# --------------------------------------------------- all-sessions model -----
SESSIONS_META_DIR = os.path.join(CLAUDE_DIR, "sessions")
_TRANSCRIPT_CACHE: dict = {}   # path -> (mtime, parsed dict)
_TREE_CACHE: dict = {"t": 0, "dirs": None, "data": None}


def proc_starttime(pid) -> str | None:
    """Field 22 (starttime) of /proc/<pid>/stat — matches sessions meta procStart."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read()
        after = data[data.rfind(b")") + 2:].split()  # skip pid + (comm)
        return after[19].decode()  # field 22 overall == index 19 after comm
    except (OSError, IndexError):
        return None


def iso_to_epoch(ts: str) -> int | None:
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
    except (ValueError, AttributeError):
        return None


def read_session_metas() -> dict:
    """sessionId -> session meta from ~/.claude/sessions/<pid>.json (alive flagged)."""
    import json
    metas: dict = {}
    try:
        files = os.listdir(SESSIONS_META_DIR)
    except OSError:
        return metas
    for fn in files:
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(SESSIONS_META_DIR, fn)) as f:
                m = json.load(f)
        except (OSError, ValueError):
            continue
        pid, sid = m.get("pid"), m.get("sessionId")
        if not pid or not sid:
            continue
        m["_alive"] = proc_starttime(pid) == str(m.get("procStart"))
        prev = metas.get(sid)
        if prev is None or (m["_alive"] and not prev.get("_alive")):
            metas[sid] = m
    return metas


def parse_transcript(path: str) -> dict:
    """Pull cwd, latest custom name, opening topic and first timestamp."""
    import json
    cwd = name = topic = None
    first_epoch = None
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                t = d.get("type")
                if t == "custom-title" and d.get("customTitle"):
                    name = d["customTitle"]        # keep the most recent rename
                if cwd is None and d.get("cwd"):
                    cwd = d["cwd"]
                if first_epoch is None and d.get("timestamp"):
                    first_epoch = iso_to_epoch(d["timestamp"])
                if topic is None and t == "user":
                    msg = d.get("message", {})
                    content = msg.get("content") if isinstance(msg, dict) else None
                    text = None
                    if isinstance(content, str):
                        text = content
                    elif isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "text":
                                text = c.get("text"); break
                    if text and not text.startswith("<"):
                        topic = " ".join(text.split())[:80]
    except OSError:
        pass
    return {"cwd": cwd, "name": name, "topic": topic, "first_epoch": first_epoch}


def parse_transcript_cached(path: str):
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    hit = _TRANSCRIPT_CACHE.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    parsed = parse_transcript(path)
    _TRANSCRIPT_CACHE[path] = (mt, parsed)
    return parsed


def build_tree_data(root, active_dirs, max_depth=6, max_children=400):
    """Full /root tree (dirs + files), noise dirs pruned, active dirs counted."""
    counts: dict = {}
    for d in active_dirs:
        if d:
            counts[d] = counts.get(d, 0) + 1

    def node(path, level, is_dir):
        item = {"name": os.path.basename(path) or path, "path": path,
                "dir": is_dir, "sessions": counts.get(path, 0), "children": []}
        if not is_dir or os.path.basename(path) in TREE_SKIP or level >= max_depth:
            return item
        try:
            entries = sorted(os.scandir(path),
                             key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            return item
        entries = [e for e in entries if not e.name.startswith(".")]
        for e in entries[:max_children]:
            item["children"].append(node(e.path, level + 1, e.is_dir()))
        return item

    return node(root, 0, True)


def get_tree(active_dirs, now):
    """Cache the file tree ~30s — structure changes rarely; markers when dirs do."""
    key = sorted(set(d for d in active_dirs if d))
    if (_TREE_CACHE["data"] is None or now - _TREE_CACHE["t"] > 30
            or _TREE_CACHE["dirs"] != key):
        _TREE_CACHE.update(t=now, dirs=key, data=build_tree_data(ROOT, active_dirs))
    return _TREE_CACHE["data"]


def _tmux_for_tty(tty, panes):
    pane = panes.get(tty)
    if not pane:
        return None
    return {"session": pane["session"], "window": pane["window"],
            "pane": pane["pane"], "wname": pane["wname"],
            "target": f"{pane['session']}:{pane['window']}.{pane['pane']}",
            "active": pane["active"], "attached": pane["attached"]}


def collect(now, tree_depth=2):
    """Every session — active (running) and inactive (transcript only)."""
    procs = {int(s["pid"]): s for s in discover_sessions()}
    panes = discover_tmux()
    metas = read_session_metas()

    rows = []
    seen = set()

    def make_row(sid, cwd, name, topic, meta, last, started):
        active = bool(meta and meta.get("_alive"))
        pid = meta.get("pid") if active else None
        proc = procs.get(pid) if pid else None
        return {
            "session_id": sid,
            "name": name,
            "dir": cwd,
            "dir_display": (cwd.replace(HOME, "~") if cwd else None) or "?",
            "active": active,
            "live_status": meta.get("status") if active else None,  # busy/idle
            "pid": pid,
            "uptime_secs": proc["uptime"] if proc else None,
            "uptime_human": hum_dur(proc["uptime"]) if proc else None,
            "tmux": _tmux_for_tty(proc["tty"], panes) if proc else None,
            "last_active_epoch": int(last) if last else None,
            "last_active_human": hum_dur(int(now - last)) if last else None,
            "topic": topic,
            "started_epoch": int(started) if started else None,
        }

    for proj in sorted(os.listdir(PROJECTS_DIR)):
        pdir = os.path.join(PROJECTS_DIR, proj)
        if not os.path.isdir(pdir):
            continue
        for fn in os.listdir(pdir):
            if not fn.endswith(".jsonl"):
                continue
            sid = fn[:-6]
            path = os.path.join(pdir, fn)
            parsed = parse_transcript_cached(path)
            if not parsed or (parsed["topic"] is None and parsed["cwd"] is None):
                continue  # empty / meta-only file
            try:
                last = os.path.getmtime(path)
            except OSError:
                last = None
            meta = metas.get(sid)
            cwd = (meta.get("cwd") if meta else None) or parsed["cwd"]
            name = (meta.get("name") if meta else None) or parsed["name"]
            rows.append(make_row(sid, cwd, name, parsed["topic"], meta, last,
                                 parsed["first_epoch"]))
            seen.add(sid)

    # Alive sessions whose transcript hasn't materialised yet.
    for sid, meta in metas.items():
        if sid in seen or not meta.get("_alive"):
            continue
        started = meta.get("startedAt")
        rows.append(make_row(sid, meta.get("cwd"), meta.get("name"), None, meta,
                             (meta.get("updatedAt") or 0) / 1000 or None,
                             started / 1000 if started else None))

    rows.sort(key=lambda r: (not r["active"], -(r["last_active_epoch"] or 0)))
    active_dirs = [r["dir"] for r in rows if r["active"]]

    return {
        "generated_epoch": int(now),
        "generated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "host": os.uname().nodename,
        "session_count": len(rows),
        "active_count": sum(1 for r in rows if r["active"]),
        "sessions": rows,
        "tree": get_tree(active_dirs, now),
    }


def write_json(data, out_path):
    """Atomically write JSON to out_path (temp file + rename in same dir)."""
    import json
    tmp = out_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, out_path)


def demo_data(now):
    """Synthetic, privacy-safe dashboard data — for screenshots and trying the
    UI without any real sessions (claude-sessions --serve --demo)."""
    def s(sid, name, d, active, live, up, tmux, last, topic):
        return {
            "session_id": sid, "name": name, "dir": d,
            "dir_display": d.replace("/home/dev", "~"),
            "active": active, "live_status": live,
            "pid": 1000 + hash(sid) % 9000 if active else None,
            "uptime_secs": up, "uptime_human": hum_dur(up) if up else None,
            "tmux": tmux, "last_active_epoch": int(now - last),
            "last_active_human": hum_dur(last), "topic": topic,
            "started_epoch": int(now - (up or last)),
        }

    def tm(sess, w, p, you=False):
        return {"session": sess, "window": str(w), "pane": str(p), "wname": "claude",
                "target": f"{sess}:{w}.{p}", "active": you, "attached": you}

    sessions = [
        s("a1b2c3d4-1111-2222-3333-444455556666", "checkout-500-fix",
          "/home/dev/shop-api", True, "busy", 3 * 3600 + 600, tm("dev", 0, 1), 40,
          "Checkout returns 500 when an expired coupon is applied — trace and fix"),
        s("b2c3d4e5-2222-3333-4444-555566667777", "auth-refactor",
          "/home/dev/shop-web", True, "idle", 28 * 3600, tm("dev", 0, 2), 31 * 60,
          "Migrate the login flow onto the new session API"),
        s("c3d4e5f6-3333-4444-5555-666677778888", "docs-quickstart",
          "/home/dev/shop-web", True, "busy", 22 * 60, tm("dev", 0, 3, you=True), 12,
          "Rewrite the README and add a 60-second quickstart"),
        s("d4e5f6a7-4444-5555-6666-777788889999", None,
          "/home/dev/infra", True, "idle", 6 * 3600, tm("ops", 0, 0), 51 * 60,
          "terraform plan shows drift on staging — reconcile"),
        s("e5f6a7b8-5555-6666-7777-888899990000", "release-2.4",
          "/home/dev/shop-api", False, None, None, None, 2 * 3600,
          "Cut the 2.4 release: tag, changelog, publish"),
        s("f6a7b8c9-6666-7777-8888-999900001111", None,
          "/home/dev/shop-api", False, None, None, None, 5 * 3600,
          "Investigate the flaky payment integration test"),
        s("a7b8c9d0-7777-8888-9999-000011112222", "search-spike",
          "/home/dev/shop-web", False, None, None, None, 26 * 3600,
          "Prototype fuzzy search across the product catalogue"),
        s("b8c9d0e1-8888-9999-0000-111122223333", "db-index-audit",
          "/home/dev/infra", False, None, None, None, 3 * 86400,
          "Audit slow queries and add the missing indexes"),
        s("c9d0e1f2-9999-0000-1111-222233334444", None,
          "/home/dev/scripts", False, None, None, None, 8 * 86400,
          "One-off backfill script for legacy orders"),
    ]

    def node(name, path, is_dir, sess=0, children=()):
        return {"name": name, "path": path, "dir": is_dir,
                "sessions": sess, "children": list(children)}
    tree = node("/home/dev", "/home/dev", True, 0, [
        node("shop-api", "/home/dev/shop-api", True, 1, [
            node("src", "/home/dev/shop-api/src", True),
            node("Dockerfile", "/home/dev/shop-api/Dockerfile", False),
            node("README.md", "/home/dev/shop-api/README.md", False)]),
        node("shop-web", "/home/dev/shop-web", True, 2, [
            node("app", "/home/dev/shop-web/app", True),
            node("package.json", "/home/dev/shop-web/package.json", False)]),
        node("infra", "/home/dev/infra", True, 1, [
            node("main.tf", "/home/dev/infra/main.tf", False)]),
        node("scripts", "/home/dev/scripts", True, 0, [
            node("backfill.py", "/home/dev/scripts/backfill.py", False)]),
        node("notes.md", "/home/dev/notes.md", False),
    ])
    return {
        "generated_epoch": int(now),
        "generated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "host": "workstation", "session_count": len(sessions),
        "active_count": sum(1 for x in sessions if x["active"]),
        "sessions": sessions, "tree": tree,
    }


def serve(args):
    """Self-contained web dashboard — zero deps, Python stdlib http.server.

    Serves web/index.html and a /api/sessions JSON endpoint. Binds to localhost
    by default; pass --serve 0.0.0.0:PORT to expose and --token to gate it.
    """
    import http.server
    import socketserver
    import threading
    import urllib.parse
    import json
    import time as _time

    spec = args.serve if isinstance(args.serve, str) else "127.0.0.1:8787"
    host, _, port = spec.partition(":")
    host = host or "127.0.0.1"
    port = int(port or "8787")
    token = args.token
    # realpath so we follow a PATH symlink back to the repo's web/ dir.
    web_index = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                             "web", "index.html")

    state = {"t": 0.0, "data": None}
    lock = threading.Lock()

    def cached_collect():
        with lock:
            now = _time.time()
            if state["data"] is None or now - state["t"] > 2:
                state["t"] = now
                state["data"] = (demo_data(now) if getattr(args, "demo", False)
                                 else collect(now, args.tree_depth))
            return state["data"]

    def authed(qs):
        return not token or qs.get("token", [None])[0] == token

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass  # quiet

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            if not authed(qs):
                return self._send(403, b"forbidden", "text/plain")
            if u.path in ("/", "/index.html"):
                try:
                    with open(web_index, "rb") as f:
                        body = f.read()
                except OSError:
                    body = b"<h1>web/index.html not found next to claude-sessions.py</h1>"
                return self._send(200, body, "text/html; charset=utf-8")
            if u.path == "/api/sessions":
                body = json.dumps(cached_collect()).encode()
                return self._send(200, body, "application/json")
            return self._send(404, b"not found", "text/plain")

    socketserver.ThreadingTCPServer.allow_reuse_address = True
    httpd = socketserver.ThreadingTCPServer((host, port), Handler)
    httpd.daemon_threads = True
    shown = f"http://{host}:{port}/" + (f"?token={token}" if token else "")
    sys.stderr.write(f"claude-session-monitor: serving dashboard at {shown}\n")
    if host in ("0.0.0.0", "::") and not token:
        sys.stderr.write("  WARNING: bound to all interfaces with no --token. "
                          "Anyone who can reach this port sees your sessions.\n")
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


def render(sessions, panes, args, now):
    attach_transcripts(sessions, now)
    blocks = []
    host = os.uname().nodename
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    n = len(sessions)
    blocks.append(C.bold(f"Claude sessions on {host}") + C.dim(f"   {ts}   ({n} running)"))
    blocks.append("")
    blocks.append(render_sessions(sessions, panes, now))
    if not args.no_tree:
        blocks.append("")
        active_dirs = [s["cwd"] for s in sessions]
        blocks.append(C.bold(f"{ROOT} tree"))
        blocks.append(build_tree(ROOT, active_dirs, args.tree_depth, args.files))
    return "\n".join(blocks)


# ------------------------------------------------------------------ main ----
def main():
    ap = argparse.ArgumentParser(description="Dashboard of running Claude Code sessions.")
    ap.add_argument("-w", "--watch", nargs="?", const=3, type=float, default=None,
                    metavar="SECS", help="live refresh every SECS seconds (default 3)")
    ap.add_argument("--tree-depth", type=int, default=2, help="directory tree depth (default 2)")
    ap.add_argument("--root", metavar="PATH", help="directory to show in the tree (default $HOME)")
    ap.add_argument("--no-tree", action="store_true", help="hide the file tree")
    ap.add_argument("--files", action="store_true", help="include files in the tree")
    ap.add_argument("--no-color", action="store_true", help="disable ANSI colour")
    ap.add_argument("--jump", metavar="PID", help="print the tmux command to reach a session PID")
    ap.add_argument("--json", action="store_true", help="print dashboard state as JSON and exit")
    ap.add_argument("--json-loop", type=float, metavar="SECS",
                    help="write JSON to --out every SECS seconds (for the web dashboard)")
    ap.add_argument("--out", metavar="PATH", help="output path for --json-loop")
    ap.add_argument("--serve", nargs="?", const="127.0.0.1:8787", metavar="HOST:PORT",
                    help="run the browser dashboard (default 127.0.0.1:8787)")
    ap.add_argument("--token", metavar="SECRET",
                    help="require ?token=SECRET to view the --serve dashboard")
    ap.add_argument("--demo", action="store_true",
                    help="serve synthetic demo data (for screenshots / trying the UI)")
    args = ap.parse_args()

    if args.root:
        global ROOT
        ROOT = os.path.abspath(os.path.expanduser(args.root))

    C.enabled = (not args.no_color) and sys.stdout.isatty()

    if args.serve is not None:
        serve(args)
        return

    if args.json:
        import json
        print(json.dumps(collect(time.time(), args.tree_depth), indent=2))
        return

    if args.json_loop:
        if not args.out:
            print("--json-loop requires --out PATH", file=sys.stderr)
            sys.exit(2)
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        while True:
            try:
                write_json(collect(time.time(), args.tree_depth), args.out)
            except Exception as e:  # keep the loop alive across transient errors
                sys.stderr.write(f"collect error: {e}\n"); sys.stderr.flush()
            time.sleep(args.json_loop)

    if args.jump:
        panes = discover_tmux()
        sessions = discover_sessions()
        s = next((x for x in sessions if x["pid"] == str(args.jump)), None)
        if not s:
            print(f"No running Claude session with PID {args.jump}", file=sys.stderr)
            sys.exit(1)
        pane = panes.get(s["tty"])
        if not pane:
            print(f"Session {args.jump} is on {s['tty']} but not in a tmux pane.", file=sys.stderr)
            sys.exit(1)
        target = f"{pane['session']}:{pane['window']}.{pane['pane']}"
        print(f"# {s['cwd']}")
        if os.environ.get("TMUX"):
            print(f"tmux switch-client -t {pane['session']} \\; select-window -t {pane['window']} \\; select-pane -t {pane['pane']}")
        else:
            print(f"tmux attach -t {pane['session']} \\; select-window -t {pane['window']} \\; select-pane -t {pane['pane']}")
        return

    if args.watch:
        try:
            while True:
                sessions = discover_sessions()
                panes = discover_tmux()
                out = render(sessions, panes, args, time.time())
                sys.stdout.write("\033[2J\033[H")  # clear + home
                print(out)
                print(C.dim(f"\n  refreshing every {args.watch:g}s — Ctrl-C to quit"))
                time.sleep(args.watch)
        except KeyboardInterrupt:
            print()
            return

    sessions = discover_sessions()
    panes = discover_tmux()
    print(render(sessions, panes, args, time.time()))


if __name__ == "__main__":
    main()
