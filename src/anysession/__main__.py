#!/usr/bin/env python3
"""anysession — cross-tool session browser: Claude Code, Codex, OpenCode,
Hermes, Command Code, Antigravity (CLI + desktop). Lists every resumable
session in one fzf picker, live-searchable across full conversation content
(not just titles); Enter execs the right resume command.

Reads only. No daemon, no background process — everything below runs once
per invocation (or once per keystroke for search) and exits. The only state
written to disk is a small on-demand cache at ~/.cache/agent-sessions/, which
is fully rebuilt on every top-level launch.
"""
import base64
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
CACHE_DIR = HOME / ".cache/agent-sessions"
CACHE_FILE = CACHE_DIR / "index.json"
CONTENT_CHARS = 6000

USAGE = """usage: anysession [provider ...]

Open the session picker. With one or more provider names, open it isolated to
those providers — the same thing ctrl-t cycles through inside the picker, and
the same thing an `@provider` token does in the search box.

  anysession                 every provider
  anysession claude          Claude Code sessions only
  anysession codex opencode  those two

providers: claude, codex, opencode, hermes, cmd, antigravity, antigravity-gui
"""

# Exec allow-list: the only programs anysession will ever exec, mapped to the
# exact flag they must be followed by and a strict pattern the session ID must
# match. resume_argv built anywhere else in this file must stay consistent
# with this table — resume() enforces it at exec time.
RESUME_POLICY = {
    "claude":      ("--resume",      re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")),
    "cmd":         ("--resume",      re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")),
    "codex":       ("resume",        re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")),
    "opencode":    ("--session",     re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")),
    "hermes":      ("--resume",      re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")),
    "agy":         ("--conversation", re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")),
}

# tokyo-night-ish accents; bg left transparent so it respects the terminal theme
TOOL_STYLE = {
    "claude":          ("38;5;209", "●"),
    "codex":           ("38;5;114", "●"),
    "opencode":        ("38;5;141", "●"),
    "hermes":          ("38;5;222", "●"),
    "cmd":             ("38;5;75",  "●"),
    "antigravity":     ("38;5;213", "▲"),
    "antigravity-gui": ("38;5;244", "▲"),
}
# Provider isolation. TOOL_ORDER is the cycle order of the ctrl-t hotkey and
# the canonical name accepted as `anysession <provider>` or an `@provider`
# search token; TOOL_ALIASES maps the other names people actually type.
TOOL_ORDER = ["claude", "codex", "opencode", "hermes", "cmd",
              "antigravity", "antigravity-gui"]
TOOL_ALIASES = {
    "claude-code": "claude", "cc": "claude",
    "commandcode": "cmd", "command-code": "cmd",
    "agy": "antigravity", "antigravity-cli": "antigravity",
    "antigravity-desktop": "antigravity-gui", "antigravity-app": "antigravity-gui",
}

DIM = "38;5;245"
BOLD_ACCENT = "1;38;5;153"
MATCH_HL = "1;38;5;203"


def ansi(code, text):
    return f"\x1b[{code}m{text}\x1b[0m"


def badge(tool):
    color, glyph = TOOL_STYLE.get(tool, ("37", "●"))
    label = f"{glyph} {tool}".ljust(20)
    return ansi(color, label)


def shorten(path):
    if not path:
        return ""
    p = str(path)
    h = str(HOME)
    return "~" + p[len(h):] if p.startswith(h) else p


def squash(text, n=72):
    if not text:
        return "(untitled)"
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def time_ago(ts):
    if not ts:
        return "?"
    d = time.time() - ts
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{int(d // 60)}m ago"
    if d < 86400:
        return f"{int(d // 3600)}h ago"
    if d < 86400 * 30:
        return f"{int(d // 86400)}d ago"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def sqlite_ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


# ---- shared jsonl transcript parsing (Claude Code + Command Code shape) --

def iter_transcript_texts(path, max_lines=4000):
    """Yield (role, text) for every real user/assistant text turn in a
    Claude-Code-shaped or Command-Code-shaped jsonl transcript."""
    try:
        with open(path, "r", errors="ignore") as f:
            for i, line in enumerate(f):
                if i > max_lines:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("type") not in ("user", "assistant", "message") or obj.get("isMeta"):
                    continue
                msg = obj.get("message") or {}
                role = msg.get("role")
                if role not in ("user", "assistant"):
                    continue
                content = msg.get("content")
                text = None
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    parts = [b.get("text") for b in content
                             if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
                    text = " ".join(parts) if parts else None
                if not text:
                    continue
                text = text.strip()
                if text.startswith("<local-command-caveat>") or text.startswith("<command-"):
                    continue
                yield role, text
    except OSError:
        return


def find_cwd(path, max_lines=20):
    try:
        with open(path, "r", errors="ignore") as f:
            for i, line in enumerate(f):
                if i > max_lines:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                cwd = obj.get("cwd")
                if cwd:
                    return cwd
    except OSError:
        pass
    return None


def transcript_title_and_content(path):
    title = None
    chunks = []
    total = 0
    for role, text in iter_transcript_texts(path):
        if title is None and role == "user":
            title = text
        if total < CONTENT_CHARS:
            chunks.append(text)
            total += len(text)
    return title, " ".join(chunks)[:CONTENT_CHARS]


# ---- per-tool collectors -----------------------------------------------

def claude_sessions():
    out = []
    for path in glob.glob(str(HOME / ".claude/projects/*/*.jsonl")):
        sid = Path(path).stem
        cwd = find_cwd(path)
        ts = os.path.getmtime(path)
        title, content = transcript_title_and_content(path)
        out.append(dict(
            tool="claude", id=sid, title=title, cwd=cwd, ts=ts, content=content,
            resumable=True, resume_argv=["claude", "--resume", sid],
        ))
    return out


def commandcode_sessions():
    out = []
    for path in glob.glob(str(HOME / ".commandcode/projects/*/*.jsonl")):
        if path.endswith(".checkpoints.jsonl"):
            continue
        sid = Path(path).stem
        cwd = find_cwd(path)
        ts = os.path.getmtime(path)
        title, content = transcript_title_and_content(path)
        out.append(dict(
            tool="cmd", id=sid, title=title, cwd=cwd, ts=ts, content=content,
            resumable=True, resume_argv=["cmd", "--resume", sid],
        ))
    return out


def codex_sessions():
    out = []
    index = HOME / ".codex/session_index.jsonl"
    if not index.exists():
        return out
    # id -> (cwd, path), built once from each rollout file's first line
    meta_by_id = {}
    for path in glob.glob(str(HOME / ".codex/sessions/**/*.jsonl"), recursive=True):
        try:
            with open(path, "r", errors="ignore") as f:
                first = json.loads(f.readline() or "{}")
            payload = first.get("payload") or {}
            sid = payload.get("session_id") or payload.get("id")
            if sid:
                meta_by_id[sid] = (payload.get("cwd"), path)
        except (OSError, ValueError):
            continue

    def codex_content(path):
        chunks, total = [], 0
        try:
            with open(path, "r", errors="ignore") as f:
                for line in f:
                    if total >= CONTENT_CHARS:
                        break
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if obj.get("type") != "response_item":
                        continue
                    payload = obj.get("payload") or {}
                    if payload.get("type") != "message" or payload.get("role") not in ("user", "assistant"):
                        continue
                    for block in payload.get("content") or []:
                        t = block.get("text") if isinstance(block, dict) else None
                        if t:
                            chunks.append(t)
                            total += len(t)
        except OSError:
            pass
        return " ".join(chunks)[:CONTENT_CHARS]

    with open(index, "r", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            sid = obj.get("id")
            if not sid:
                continue
            ts = None
            updated = obj.get("updated_at")
            if updated:
                try:
                    ts = time.mktime(time.strptime(updated[:19], "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    ts = None
            cwd, path = meta_by_id.get(sid, (None, None))
            content = codex_content(path) if path else ""
            out.append(dict(
                tool="codex", id=sid, title=obj.get("thread_name"),
                cwd=cwd, ts=ts, content=content,
                resumable=True, resume_argv=["codex", "resume", sid],
            ))
    return out


def opencode_sessions():
    out = []
    db = HOME / ".local/share/opencode/opencode.db"
    if not db.exists():
        return out
    try:
        con = sqlite_ro(db)
        rows = con.execute(
            "select id, title, directory, time_updated from session "
            "order by time_updated desc limit 300"
        ).fetchall()
        for sid, title, directory, time_updated in rows:
            ts = (time_updated or 0) / 1000.0
            content = ""
            try:
                parts = con.execute(
                    "select part.data from part join message on part.message_id = message.id "
                    "where part.session_id = ? order by part.time_created limit 200",
                    (sid,),
                ).fetchall()
                chunks, total = [], 0
                for (data,) in parts:
                    if total >= CONTENT_CHARS:
                        break
                    try:
                        d = json.loads(data)
                    except ValueError:
                        continue
                    if d.get("type") == "text" and d.get("text"):
                        chunks.append(d["text"])
                        total += len(d["text"])
                content = " ".join(chunks)[:CONTENT_CHARS]
            except sqlite3.Error:
                pass
            out.append(dict(
                tool="opencode", id=sid, title=title, cwd=directory, ts=ts, content=content,
                resumable=True, resume_argv=["opencode", "--session", sid],
            ))
        con.close()
    except sqlite3.Error:
        return out
    return out


def hermes_sessions():
    out = []
    db = HOME / ".hermes/state.db"
    if not db.exists():
        return out
    try:
        con = sqlite_ro(db)
        rows = con.execute(
            "select id, display_name, cwd, started_at, ended_at from sessions "
            "order by started_at desc limit 300"
        ).fetchall()
        for sid, display_name, cwd, started_at, ended_at in rows:
            content_row = con.execute(
                "select group_concat(content, ' ') from messages where session_id=?", (sid,)
            ).fetchone()
            content = (content_row[0] or "")[:CONTENT_CHARS] if content_row else ""
            title = display_name
            if not title:
                r = con.execute(
                    "select content from messages where session_id=? and role='user' "
                    "order by rowid limit 1", (sid,)
                ).fetchone()
                title = r[0] if r else None
            ts = ended_at or started_at
            out.append(dict(
                tool="hermes", id=sid, title=title, cwd=cwd, ts=ts, content=content,
                resumable=True, resume_argv=["hermes", "--resume", sid],
            ))
        con.close()
    except sqlite3.Error:
        return out
    return out


def antigravity_cli_sessions():
    out = []
    path = HOME / ".gemini/antigravity-cli/history.jsonl"
    if not path.exists():
        return out
    by_id = {}
    try:
        with open(path, "r", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                cid = obj.get("conversationId")
                if not cid:
                    continue
                ts_ms = obj.get("timestamp") or 0
                entry = by_id.setdefault(cid, {"first": obj, "last_ts": 0,
                                                "workspace": obj.get("workspace"), "all": []})
                if obj.get("display"):
                    entry["all"].append(obj["display"])
                if ts_ms and ts_ms < (entry["first"].get("timestamp") or float("inf")):
                    entry["first"] = obj
                if ts_ms and ts_ms > entry["last_ts"]:
                    entry["last_ts"] = ts_ms
    except OSError:
        return out
    for cid, entry in by_id.items():
        out.append(dict(
            tool="antigravity", id=cid, title=entry["first"].get("display"),
            cwd=entry["workspace"], ts=(entry["last_ts"] or 0) / 1000.0,
            content=" ".join(entry["all"])[:CONTENT_CHARS],
            resumable=True, resume_argv=["agy", "--conversation", cid],
        ))
    return out


def antigravity_gui_sessions():
    out = []
    for path in glob.glob(str(HOME / ".gemini/antigravity/conversations/*.db")):
        cid = Path(path).stem
        ts = os.path.getmtime(path)
        out.append(dict(
            tool="antigravity-gui", id=cid, title="(desktop session — open in Antigravity app)",
            cwd=None, ts=ts, content="", resumable=False, resume_argv=None,
        ))
    return out


COLLECTORS = [
    claude_sessions, codex_sessions, opencode_sessions, hermes_sessions,
    commandcode_sessions, antigravity_cli_sessions, antigravity_gui_sessions,
]


def collect_all():
    entries = []
    for fn in COLLECTORS:
        try:
            entries.extend(fn())
        except Exception as e:
            print(f"warning: {fn.__name__} failed: {e}", file=sys.stderr)
    for e in entries:
        e["key"] = f"{e['tool']}:{e['id']}"
    entries.sort(key=lambda e: e.get("ts") or 0, reverse=True)
    return entries


def write_cache(entries):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries))
    tmp.replace(CACHE_FILE)


def load_cache():
    try:
        return json.loads(CACHE_FILE.read_text())
    except (OSError, ValueError):
        return []


# ---- rendering ------------------------------------------------------------

def encode(entry):
    payload = json.dumps({
        "tool": entry["tool"], "id": entry["id"], "cwd": entry.get("cwd"),
        "title": squash(entry.get("title")), "ts": entry.get("ts"),
        "resumable": entry.get("resumable"), "resume_argv": entry.get("resume_argv"),
    })
    return base64.urlsafe_b64encode(payload.encode()).decode()


def format_row(entry):
    row = "\t".join([
        badge(entry["tool"]),
        ansi(DIM, time_ago(entry.get("ts")).ljust(9)),
        squash(entry.get("title")).ljust(72),
        ansi(DIM, shorten(entry.get("cwd")) or "-"),
        encode(entry),
    ])
    return row


def render_rows(entries):
    return "\n".join(format_row(e) for e in entries)


# ---- search ---------------------------------------------------------------

def resolve_tool(name):
    """Canonical tool key for a user-typed provider name, or None if unknown."""
    name = (name or "").strip().lower().lstrip("@")
    name = TOOL_ALIASES.get(name, name)
    return name if name in TOOL_ORDER else None


def split_query(query):
    """Split a raw query into (tools, words).

    An `@provider` token isolates that provider instead of searching for text;
    several of them union. An `@token` naming no known provider is treated as
    an ordinary search word so a typo degrades to a search, not to zero rows.
    """
    tools, words = [], []
    for token in (query or "").lower().split():
        if token.startswith("@"):
            tool = resolve_tool(token)
            if tool:
                if tool not in tools:
                    tools.append(tool)
                continue
            token = token.lstrip("@")
        if token:
            words.append(token)
    return tools, words


def cycle_tool(query, step=1):
    """Rotate the `@provider` token in a query: all → first → … → last → all.

    Only providers that actually have sessions in the cache join the ring, so
    the hotkey never stops on an empty list. Free-text words are preserved.
    """
    present = {e.get("tool") for e in load_cache()}
    ring = [None] + [t for t in TOOL_ORDER if t in present]
    tools, words = split_query(query)
    current = tools[0] if tools and tools[0] in ring else None
    nxt = ring[(ring.index(current) + step) % len(ring)]
    return " ".join(([f"@{nxt}"] if nxt else []) + words)


def score_entry(entry, words):
    haystack = " ".join([
        entry.get("title") or "", entry.get("cwd") or "",
        entry["tool"], entry.get("content") or "",
    ]).lower()
    score = 0
    for w in words:
        n = haystack.count(w)
        if n == 0:
            return None
        score += n
    return score


def filter_entries(query):
    entries = load_cache()
    tools, words = split_query(query)
    if tools:
        entries = [e for e in entries if e.get("tool") in tools]
    if not words:
        entries.sort(key=lambda e: e.get("ts") or 0, reverse=True)
        return entries
    scored = []
    for e in entries:
        s = score_entry(e, words)
        if s is not None:
            scored.append((s, e))
    scored.sort(key=lambda t: (t[0], t[1].get("ts") or 0), reverse=True)
    return [e for _, e in scored]


# ---- preview ---------------------------------------------------------------

def excerpt_around(content, words, radius=280):
    if not content:
        return None
    low = content.lower()
    pos = -1
    for w in words:
        p = low.find(w)
        if p != -1 and (pos == -1 or p < pos):
            pos = p
    if pos == -1:
        return content[:radius * 2]
    start = max(0, pos - radius)
    end = min(len(content), pos + radius)
    snippet = content[start:end]
    for w in words:
        snippet = re.sub(f"(?i)({re.escape(w)})", ansi(MATCH_HL, r"\1"), snippet)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    return prefix + snippet + suffix


def show(blob, query=""):
    data = json.loads(base64.urlsafe_b64decode(blob.encode()))
    color, glyph = TOOL_STYLE.get(data["tool"], ("37", "●"))
    resume = " ".join(data["resume_argv"]) if data.get("resumable") else "open in the app — not resumable from CLI"

    head = ansi(color, f"{glyph} {data['tool']}")
    head += ansi(DIM, "  ·  ") + time_ago(data.get("ts"))
    head += ansi(DIM, "  ·  ") + (shorten(data.get("cwd")) or "(unknown cwd)")
    head += ansi(DIM, "  ·  ") + resume
    print(head)
    print(ansi(BOLD_ACCENT, data["title"]))

    key = f"{data['tool']}:{data['id']}"
    cache = load_cache()
    entry = next((e for e in cache if e.get("key") == key), None)
    _, words = split_query(query)
    if entry and entry.get("content"):
        excerpt = excerpt_around(entry["content"], words) if words else entry["content"][:480]
        if excerpt:
            print(ansi(DIM, "─" * 88))
            print(excerpt.strip())


# ---- main -------------------------------------------------------------

def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--show":
        blob = sys.argv[2] if len(sys.argv) > 2 else ""
        query = sys.argv[3] if len(sys.argv) > 3 else ""
        show(blob, query)
        return

    if len(sys.argv) >= 2 and sys.argv[1] == "--filter":
        query = sys.argv[2] if len(sys.argv) > 2 else ""
        print(render_rows(filter_entries(query)))
        return

    if len(sys.argv) >= 2 and sys.argv[1] == "--cycle-tool":
        print(cycle_tool(sys.argv[2] if len(sys.argv) > 2 else ""))
        return

    if len(sys.argv) >= 2 and sys.argv[1] in ("--help", "-h", "help"):
        print(USAGE)
        return

    if len(sys.argv) >= 2 and sys.argv[1] == "--version":
        try:
            from importlib.metadata import version
            print(f"anysession {version('anysession')}")
        except Exception:
            print("anysession (installed from source; no dist metadata)")
        return

    query = ""
    for arg in sys.argv[1:]:
        tool = resolve_tool(arg)
        if not tool:
            print(f"unknown provider: {arg!r}\n"
                  f"known providers: {', '.join(TOOL_ORDER)}", file=sys.stderr)
            sys.exit(2)
        query += f"@{tool} "
    query = query.strip()

    entries = collect_all()
    if not entries:
        print("No sessions found from any known agent.", file=sys.stderr)
        return
    write_cache(entries)

    if query:
        entries = filter_entries(query)
        if not entries:
            print(f"No sessions found for {query}.", file=sys.stderr)
            return

    fzf = shutil.which("fzf")
    if not fzf:
        print("fzf not found on PATH. Install it first:\n"
              "  brew install fzf        # macOS\n"
              "  https://github.com/junegunn/fzf/releases  # Linux", file=sys.stderr)
        sys.exit(1)

    self_cmd = f"{sys.executable} {os.path.abspath(__file__)}"
    color_theme = ",".join([
        "bg+:-1", "bg:-1", "fg:-1", "fg+:#ffffff",
        "hl:#7aa2f7", "hl+:#f7768e",
        "pointer:#f7768e", "marker:#9ece6a",
        "border:#3b4261", "label:#7aa2f7", "header:#565f89",
        "prompt:#e0af68", "info:#565f89", "spinner:#bb9af7",
    ])
    proc = subprocess.run(
        [
            fzf, "--ansi", "--disabled",
            "--delimiter", "\t", "--with-nth", "1,2,3,4",
            "--bind", f"change:reload({self_cmd} --filter {{q}})",
            "--bind", f"ctrl-t:transform-query({self_cmd} --cycle-tool {{q}})",
            "--query", query,
            "--preview", f"{self_cmd} --show {{5}} {{q}}",
            "--preview-window", "down,40%,border-rounded,wrap",
            "--border", "rounded",
            "--border-label", " anysession ",
            "--border-label-pos", "3",
            "--margin", "1,2",
            "--padding", "0,1",
            "--color", color_theme,
            "--prompt", "search » ",
            "--pointer", "▶",
            "--marker", "✓",
            "--header", "type to search titles, paths & full content · ctrl-t isolate provider · enter resume · esc cancel",
            "--layout=reverse",
        ],
        input=render_rows(entries), capture_output=True, text=True,
    )
    selected = proc.stdout.strip()
    if not selected:
        return

    blob = selected.split("\t")[4]
    data = json.loads(base64.urlsafe_b64decode(blob.encode()))
    if not data.get("resumable"):
        print(f"'{data['tool']}' sessions aren't resumable from the CLI.", file=sys.stderr)
        print("Open the Antigravity desktop app and find this conversation there.", file=sys.stderr)
        return

    resume(data)


def resume(data):
    """Exec the resume command for a selected session.

    Enforces RESUME_POLICY regardless of what's in the cache blob: the tool
    must be allow-listed, its argv must be exactly [tool, flag, id] with the
    policy's flag, the ID must match the policy pattern, and the executable
    must resolve on PATH via shutil.which (never PATH-walked by the shell).
    """
    tool = data.get("tool")
    policy = RESUME_POLICY.get(tool)
    if not policy:
        print(f"refusing to resume: '{tool}' is not an allow-listed tool", file=sys.stderr)
        sys.exit(1)
    flag, id_pattern = policy
    argv = data.get("resume_argv") or []
    sid = argv[2] if len(argv) == 3 else None
    if not sid or not id_pattern.fullmatch(sid):
        print(f"refusing to resume: session id {sid!r} failed validation", file=sys.stderr)
        sys.exit(1)
    if argv[0] != tool or argv[1] != flag:
        print(f"refusing to resume: malformed argv for '{tool}': {argv!r}", file=sys.stderr)
        sys.exit(1)
    exe = shutil.which(tool)
    if not exe:
        print(f"'{tool}' is not installed or not on PATH.", file=sys.stderr)
        sys.exit(1)

    cwd = data.get("cwd")
    if cwd and os.path.isdir(cwd):
        os.chdir(cwd)
    final_argv = [exe, flag, sid]
    print(f"→ {' '.join([tool, flag, sid])}  (in {shorten(os.getcwd())})", file=sys.stderr)
    os.execvp(exe, final_argv)


if __name__ == "__main__":
    main()
