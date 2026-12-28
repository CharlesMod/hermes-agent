"""Interactive Claude-CLI-style arrow-key session picker for ``hermes -r`` / ``/resume``.

Features:
- Arrow-key navigation (Up/Down, PgUp/PgDn, Home/End, Ctrl-P/Ctrl-N)
- Live fuzzy/substring filtering as you type (matches title, cwd, git branch, model, session ID)
- Tab / Ctrl-A toggle between Current Workspace and All Sessions
- Bottom preview pane showing full path, git branch, and last user/assistant exchange
- Safe both standalone (before CLI starts, via ``hermes -r``) and inside a live
  prompt_toolkit CLI session (``/resume`` via ``in_terminal()`` on the app event loop)
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class PickerSession:
    session_id: str
    title: str
    source: str
    model: str
    cwd: str
    git_branch: str
    git_repo_root: str
    message_count: int
    last_ts: float
    in_workspace: bool


def _db_path() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "state.db"


def _norm_path(path: str | None) -> str:
    if not path:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(path.strip()))
    except Exception:
        return path.strip()


def _shorten_path(path: str) -> str:
    if not path:
        return ""
    try:
        home_real = os.path.realpath(os.path.expanduser("~"))
        p_real = os.path.realpath(path)
        if p_real == home_real:
            return "~"
        if p_real.startswith(home_real + os.sep):
            return "~/" + p_real[len(home_real) + 1 :]
    except Exception:
        pass
    return path


def _format_age(ts: float, now: Optional[float] = None) -> str:
    if not ts or ts <= 0:
        return "?"
    cur = now if now is not None else time.time()
    delta = max(0, int(cur - ts))
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    days = delta // 86400
    if days == 1:
        return "yesterday"
    if days < 30:
        return f"{days}d ago"
    return f"{days // 30}mo ago"


def _collapse_ws(text: str, limit: int = 140) -> str:
    clean = " ".join((text or "").split())
    if len(clean) > limit:
        return clean[: limit - 1] + "…"
    return clean


def _matches_workspace(cwd: str, repo_root: str, workspace_key: str) -> bool:
    if not workspace_key:
        return False
    ws = _norm_path(workspace_key)
    if not ws:
        return False
    c = _norm_path(cwd)
    r = _norm_path(repo_root)
    if r and r == ws:
        return True
    if c and (c == ws or c.startswith(ws + os.sep)):
        return True
    return False


def _project_lineage_tip(con: sqlite3.Connection, session_id: str) -> str:
    """Follow parent_session_id forward to the newest non-hidden tip if compressed."""
    cur = session_id
    seen = {cur}
    for _ in range(32):
        row = con.execute(
            "SELECT id FROM sessions WHERE parent_session_id = ? "
            "AND COALESCE(hidden, 0) = 0 "
            "ORDER BY COALESCE(last_activity_at, ended_at, started_at) DESC LIMIT 1",
            (cur,),
        ).fetchone()
        if not row or not row[0] or row[0] in seen:
            break
        cur = row[0]
        seen.add(cur)
    return cur


def load_picker_sessions(
    workspace_key: str = "",
    *,
    limit: int = 120,
) -> list[PickerSession]:
    """Load recent interactive sessions from state.db, deduplicated to live lineage tips."""
    db_file = _db_path()
    if not db_file.exists():
        return []

    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=3.0)
    try:
        rows = con.execute(
            """
            SELECT s.id, s.source, s.title, s.model, s.cwd, s.git_branch, s.git_repo_root,
                   COALESCE(s.message_count, 0),
                   COALESCE(s.last_activity_at, s.ended_at, s.started_at, 0) AS last_ts
            FROM sessions s
            WHERE COALESCE(s.hidden, 0) = 0
              AND COALESCE(s.archived, 0) = 0
              AND COALESCE(s.message_count, 0) > 0
              AND s.source IN ('cli', 'local', 'tui', 'tool')
              AND NOT EXISTS (
                  SELECT 1 FROM sessions child
                  WHERE child.parent_session_id = s.id
                    AND COALESCE(child.hidden, 0) = 0
                    AND COALESCE(child.message_count, 0) > 0
              )
            ORDER BY last_ts DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        results: list[PickerSession] = []
        seen_ids: set[str] = set()
        for row in rows:
            sid, source, title, model, cwd, branch, repo_root, msg_count, last_ts = row
            if not sid or sid in seen_ids:
                continue
            seen_ids.add(sid)
            label = (title or "").strip()
            if not label:
                # Fall back to first user message snippet.
                first_msg = con.execute(
                    "SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
                    "AND content IS NOT NULL AND length(trim(content)) > 0 "
                    "ORDER BY id ASC LIMIT 1",
                    (sid,),
                ).fetchone()
                label = _collapse_ws(first_msg[0], 72) if first_msg and first_msg[0] else sid[:22]
            results.append(
                PickerSession(
                    session_id=sid,
                    title=label,
                    source=str(source or "cli"),
                    model=str(model or ""),
                    cwd=str(cwd or ""),
                    git_branch=str(branch or ""),
                    git_repo_root=str(repo_root or ""),
                    message_count=int(msg_count or 0),
                    last_ts=float(last_ts or 0.0),
                    in_workspace=_matches_workspace(str(cwd or ""), str(repo_root or ""), workspace_key),
                )
            )
        return results
    finally:
        con.close()


def find_sessions_by_query(
    query: str,
    *,
    workspace_key: str = "",
    limit: int = 50,
) -> list[PickerSession]:
    """Case-insensitive substring search over recent sessions (title, id, cwd, branch, model)."""
    q = (query or "").strip().lower()
    sessions = load_picker_sessions(workspace_key=workspace_key, limit=200)
    if not q:
        return sessions[:limit]
    terms = [t for t in q.split() if t]
    matched: list[PickerSession] = []
    for s in sessions:
        hay = " ".join([s.title, s.session_id, s.cwd, s.git_branch, s.model]).lower()
        if all(t in hay for t in terms):
            matched.append(s)
            if len(matched) >= limit:
                break
    return matched


def _load_preview(session_id: str) -> tuple[str, str]:
    """Return (last_user_snippet, last_assistant_snippet) for a session."""
    db_file = _db_path()
    if not db_file.exists():
        return "", ""
    try:
        con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=2.0)
        try:
            u_row = con.execute(
                "SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
                "AND content IS NOT NULL AND length(trim(content)) > 0 "
                "AND content NOT LIKE '[CONTEXT COMPACTION%' "
                "ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            a_row = con.execute(
                "SELECT content FROM messages WHERE session_id = ? AND role = 'assistant' "
                "AND content IS NOT NULL AND length(trim(content)) > 0 "
                "AND content NOT LIKE '[CONTEXT COMPACTION%' "
                "ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            u_txt = _collapse_ws(u_row[0], 130) if u_row and u_row[0] else ""
            a_txt = _collapse_ws(a_row[0], 130) if a_row and a_row[0] else ""
            return u_txt, a_txt
        finally:
            con.close()
    except Exception:
        return "", ""


def _build_picker_app(
    sessions: list[PickerSession],
    *,
    workspace_key: str = "",
    initial_query: str = "",
    current_session_id: str = "",
):
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style

    has_ws = any(s.in_workspace for s in sessions)
    state: dict[str, Any] = {
        "query": initial_query.strip(),
        "only_workspace": has_ws and not initial_query.strip(),
        "cursor": 0,
        "scroll": 0,
        "result": None,
    }
    preview_cache: dict[str, tuple[str, str]] = {}

    def filtered() -> list[PickerSession]:
        pool = [s for s in sessions if s.in_workspace] if state["only_workspace"] else sessions
        q = state["query"].strip().lower()
        if not q:
            return pool
        terms = [t for t in q.split() if t]
        out: list[PickerSession] = []
        for s in pool:
            hay = " ".join([s.title, s.session_id, s.cwd, s.git_branch, s.model]).lower()
            if all(t in hay for t in terms):
                out.append(s)
        return out

    def clamp_cursor(items: list[PickerSession], visible_rows: int) -> None:
        if not items:
            state["cursor"] = 0
            state["scroll"] = 0
            return
        state["cursor"] = max(0, min(state["cursor"], len(items) - 1))
        if state["cursor"] < state["scroll"]:
            state["scroll"] = state["cursor"]
        elif state["cursor"] >= state["scroll"] + visible_rows:
            state["scroll"] = state["cursor"] - visible_rows + 1
        state["scroll"] = max(0, min(state["scroll"], max(0, len(items) - visible_rows)))

    def get_cols_rows() -> tuple[int, int]:
        try:
            sz = app.output.get_size()
            return max(50, sz.columns), max(14, sz.rows)
        except Exception:
            return 100, 28

    def render_header():
        cols, _ = get_cols_rows()
        ws_count = sum(1 for s in sessions if s.in_workspace)
        all_count = len(sessions)
        ws_label = _shorten_path(workspace_key) if workspace_key else "this dir"
        frags: list[tuple[str, str]] = [
            ("class:title", " Resume Session "),
            ("class:dim", "  "),
        ]
        if state["only_workspace"]:
            frags.append(("class:pill-active", f" {ws_label} ({ws_count}) "))
            frags.append(("class:dim", " "))
            frags.append(("class:pill", f" All ({all_count}) "))
        else:
            if ws_count:
                frags.append(("class:pill", f" {ws_label} ({ws_count}) "))
                frags.append(("class:dim", " "))
            frags.append(("class:pill-active", f" All ({all_count}) "))
        frags.append(("", "\n"))
        q = state["query"]
        frags.append(("class:prompt", " Filter: "))
        if q:
            frags.append(("class:query", q))
            frags.append(("class:cursor-block", " "))
        else:
            frags.append(("class:dim", "type to search title, dir, branch, model, or ID…"))
        frags.append(("", "\n"))
        frags.append(("class:rule", "─" * min(cols, 200)))
        return frags

    def render_list():
        cols, rows = get_cols_rows()
        visible_rows = max(4, rows - 10)
        items = filtered()
        clamp_cursor(items, visible_rows)
        if not items:
            hint = "Press Tab to show all sessions." if state["only_workspace"] else "Clear filter with Backspace/Ctrl-U."
            return [("class:dim", f"\n  No matching sessions. {hint}\n")]

        now = time.time()
        start = state["scroll"]
        end = min(len(items), start + visible_rows)
        frags: list[tuple[str, str]] = []
        for idx in range(start, end):
            s = items[idx]
            selected = idx == state["cursor"]
            age = _format_age(s.last_ts, now)
            msgs = f"{s.message_count}m"
            loc = s.git_branch or _shorten_path(s.cwd) or ""
            if len(loc) > 22:
                loc = "…" + loc[-21:]
            meta_parts = [age, msgs]
            if s.model:
                meta_parts.append(s.model[:14])
            if loc:
                meta_parts.append(loc)
            meta = " · ".join(meta_parts)
            badge = " [current]" if current_session_id and s.session_id == current_session_id else ""
            # Budget title width cleanly to fit one line without wrapping.
            avail_title = max(16, cols - len(meta) - len(badge) - 8)
            title = s.title
            if len(title) > avail_title:
                title = title[: avail_title - 1] + "…"
            pad = " " * max(2, cols - len(title) - len(badge) - len(meta) - 5)

            prefix = " ❯ " if selected else "   "
            row_cls = "class:row-selected" if selected else "class:row"
            meta_cls = "class:meta-selected" if selected else "class:meta"
            frags.append((row_cls, prefix + title))
            if badge:
                frags.append(("class:badge", badge))
            frags.append((row_cls, pad))
            frags.append((meta_cls, meta + " "))
            if idx < end - 1:
                frags.append(("", "\n"))
        return frags

    def render_preview():
        cols, _ = get_cols_rows()
        items = filtered()
        frags: list[tuple[str, str]] = [("class:rule", "─" * min(cols, 200) + "\n")]
        if items and 0 <= state["cursor"] < len(items):
            s = items[state["cursor"]]
            if s.session_id not in preview_cache:
                preview_cache[s.session_id] = _load_preview(s.session_id)
            u_txt, a_txt = preview_cache[s.session_id]
            loc_str = _shorten_path(s.cwd) or "(no dir)"
            if s.git_branch:
                loc_str += f" ({s.git_branch})"
            frags.append(("class:dim", f" {s.session_id[:22]}  ·  {loc_str}\n"))
            max_line = max(24, cols - 10)
            if u_txt:
                frags.append(("class:preview-label", " You: "))
                frags.append(("class:preview-text", _collapse_ws(u_txt, max_line) + "\n"))
            else:
                frags.append(("class:dim", " You: (empty)\n"))
            if a_txt:
                frags.append(("class:preview-label", " Bot: "))
                frags.append(("class:dim", _collapse_ws(a_txt, max_line) + "\n"))
            else:
                frags.append(("class:dim", " Bot: (no reply yet)\n"))
        else:
            frags.append(("class:dim", " \n \n \n"))
        frags.append((
            "class:footer",
            " ↑/↓ move · type filter · Tab dir/all · Enter resume · Esc cancel ",
        ))
        return frags

    kb = KeyBindings()

    @kb.add("up")
    @kb.add("c-p")
    def _up(event):
        items = filtered()
        if items:
            state["cursor"] = (state["cursor"] - 1) % len(items)

    @kb.add("down")
    @kb.add("c-n")
    def _down(event):
        items = filtered()
        if items:
            state["cursor"] = (state["cursor"] + 1) % len(items)

    @kb.add("pageup")
    def _pgup(event):
        _, rows = get_cols_rows()
        step = max(4, rows - 11)
        state["cursor"] = max(0, state["cursor"] - step)

    @kb.add("pagedown")
    def _pgdn(event):
        items = filtered()
        _, rows = get_cols_rows()
        step = max(4, rows - 11)
        if items:
            state["cursor"] = min(len(items) - 1, state["cursor"] + step)

    @kb.add("home")
    def _home(event):
        state["cursor"] = 0

    @kb.add("end")
    def _end(event):
        items = filtered()
        if items:
            state["cursor"] = len(items) - 1

    @kb.add("tab")
    @kb.add("c-a")
    def _toggle_scope(event):
        state["only_workspace"] = not state["only_workspace"]
        state["cursor"] = 0
        state["scroll"] = 0

    @kb.add("enter")
    def _accept(event):
        items = filtered()
        if items and 0 <= state["cursor"] < len(items):
            state["result"] = items[state["cursor"]].session_id
        event.app.exit(result=state["result"])

    @kb.add("escape")
    @kb.add("c-c")
    @kb.add("c-d")
    def _cancel(event):
        state["result"] = None
        event.app.exit(result=None)

    @kb.add("backspace")
    @kb.add("c-h")
    def _bs(event):
        if state["query"]:
            state["query"] = state["query"][:-1]
            state["cursor"] = 0
            state["scroll"] = 0

    @kb.add("c-u")
    def _clear(event):
        state["query"] = ""
        state["cursor"] = 0
        state["scroll"] = 0

    @kb.add("<any>")
    def _type(event):
        ch = event.data
        if ch and len(ch) == 1 and ch.isprintable():
            state["query"] += ch
            state["cursor"] = 0
            state["scroll"] = 0

    layout = Layout(
        HSplit([
            Window(content=FormattedTextControl(render_header), height=3, dont_extend_height=True),
            Window(content=FormattedTextControl(render_list), dont_extend_height=False),
            Window(content=FormattedTextControl(render_preview), height=5, dont_extend_height=True),
        ])
    )
    style = Style.from_dict({
        "title": "bold ansicyan",
        "pill-active": "bold bg:ansicyan ansiblack",
        "pill": "ansibrightblack",
        "prompt": "bold ansiyellow",
        "query": "bold ansiwhite",
        "cursor-block": "reverse",
        "rule": "ansibrightblack",
        "row": "",
        "row-selected": "bold bg:#1f3a4d ansiwhite",
        "meta": "ansibrightblack",
        "meta-selected": "bg:#1f3a4d ansicyan",
        "badge": "bold ansigreen",
        "preview-label": "bold ansiyellow",
        "preview-text": "ansiwhite",
        "dim": "ansibrightblack",
        "footer": "reverse",
    })
    app = Application(
        layout=layout,
        key_bindings=kb,
        style=style,
        full_screen=False,
        erase_when_done=True,
        mouse_support=False,
    )
    return app


def pick_session_interactive(
    *,
    workspace_key: str = "",
    initial_query: str = "",
    current_session_id: str = "",
) -> Optional[str]:
    """Open the standalone arrow-key session picker (for ``hermes -r``)."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    sessions = load_picker_sessions(workspace_key=workspace_key)
    if not sessions:
        print("No previous sessions found. Start a new one with `hermes`.", file=sys.stderr)
        return None
    app = _build_picker_app(
        sessions,
        workspace_key=workspace_key,
        initial_query=initial_query,
        current_session_id=current_session_id,
    )
    try:
        return app.run()
    except (KeyboardInterrupt, EOFError):
        return None


def pick_session_from_live_cli(
    cli: Any,
    *,
    workspace_key: str = "",
    initial_query: str = "",
    current_session_id: str = "",
) -> Optional[str]:
    """Open the arrow-key session picker cleanly inside a running HermesCLI (``/resume``)."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    sessions = load_picker_sessions(workspace_key=workspace_key)
    if not sessions:
        return None
    app = _build_picker_app(
        sessions,
        workspace_key=workspace_key,
        initial_query=initial_query,
        current_session_id=current_session_id,
    )
    outer_app = getattr(cli, "_app", None)
    outer_loop = getattr(outer_app, "loop", None) if outer_app is not None else None

    if outer_app is not None and outer_loop is not None and outer_loop.is_running():
        from prompt_toolkit.application import in_terminal

        async def _run_in_term():
            async with in_terminal():
                return await app.run_async()

        if threading.current_thread() is threading.main_thread():
            return None
        fut = asyncio.run_coroutine_threadsafe(_run_in_term(), outer_loop)
        try:
            return fut.result()
        except (KeyboardInterrupt, EOFError, Exception):
            return None
        finally:
            try:
                outer_app.invalidate()
            except Exception:
                pass
    try:
        return app.run()
    except (KeyboardInterrupt, EOFError):
        return None
