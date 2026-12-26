"""frog TUI -- zero-dependency curses control room over board_snapshot.

Feature parity with `frog board` (header + ASCII frog, 7 colored
columns with counts, priority colors, ready/agent/blocker glyphs,
recent-event strip, event-driven refresh) PLUS interactive UX the
board can't have: per-column scrolling, a selected-task inspector
pane, keyboard claim/finish/next, a help overlay, resize-safety.

Pure navigation/scroll/detail logic lives in `TuiState` (unit-tested);
the curses shell is the thin untested renderer.
"""

from __future__ import annotations

import os

from ragbaz_frog import store
from ragbaz_frog.runtime_status import runtime_lines

_RUNTIME_BINDING = ("x", "runtime / URLs / signing")

from .board_lanes import LANES
_COLS = [(key, title) for key, title, _ in LANES]
_COL_C = {key: color for key, _, color in LANES}
_PRIO_C = {
    "p0": 196,
    "critical": 196,
    "urgent": 196,
    "p1": 208,
    "high": 208,
    "p2": 214,
    "medium": 214,
    "normal": 214,
    "p3": 245,
    "low": 245,
}
_ACCENT, _FROG_C, _DIM = 208, 78, 245
_READY_C, _AGENT_C, _BLOCK_C = 220, 39, 203  # match frog board

_THEMES = {"ragbaz": True, "mono": False}  # mono => no color
_TIME_STATUSES = {
    "done",
    "finished",
    "in_progress",
    "in-progress",
    "doing",
    "wip",
    "active",
}
_DONE_STATUSES = {"done", "finished"}
_STARTED_STATUSES = {"in_progress", "in-progress", "doing", "wip", "active"}
_SORT_KEYS = ("priority", "created", "started", "completed", "alpha")
_PRIO_RANK = {
    "p0": 0,
    "critical": 0,
    "urgent": 0,
    "p1": 1,
    "high": 1,
    "p2": 2,
    "medium": 2,
    "normal": 2,
    "p3": 3,
    "low": 3,
}


class TuiState:
    """Column-major navigable grid + per-column scroll + selection.
    No curses here -- fully unit-testable."""

    def __init__(self, snapshot: dict, agent: str):
        self.agent = agent
        self.col = 0
        self.row = 0
        self.offset = [0] * len(_COLS)
        self.sort_key = "priority"
        self.sort_desc = False
        self.load(snapshot)

    def load(self, snapshot: dict) -> None:
        selected_slug = None
        if hasattr(self, "grid"):
            selected = self.selected()
            selected_slug = selected["slug"] if selected else None
        self.snapshot = snapshot
        self.grid = [self._sorted(snapshot["columns"].get(key, [])) for key, _ in _COLS]
        self.col = max(0, min(self.col, len(_COLS) - 1))
        self._restore_selection(selected_slug)

    def _sort_value(self, tk: dict):
        if self.sort_key == "priority":
            return _PRIO_RANK.get(str(tk.get("priority") or "p3").lower(), 99)
        if self.sort_key == "alpha":
            return str(tk.get("slug") or "").lower()
        if self.sort_key == "created":
            return tk.get("created_at") or ""
        status = (tk.get("workflow_status") or "").lower()
        if self.sort_key == "started":
            return (
                tk.get("status_confidence_at") or ""
                if status in _STARTED_STATUSES
                else ""
            )
        if self.sort_key == "completed":
            return (
                tk.get("status_confidence_at") or "" if status in _DONE_STATUSES else ""
            )
        return ""

    def _sorted(self, items: list[dict]) -> list[dict]:
        present = []
        missing = []
        for tk in items:
            value = self._sort_value(tk)
            (present if value != "" else missing).append((value, tk))
        present.sort(
            key=lambda item: (item[0], str(item[1].get("slug") or "").lower()),
            reverse=self.sort_desc,
        )
        missing.sort(key=lambda item: str(item[1].get("slug") or "").lower())
        return [tk for _, tk in present + missing]

    def _restore_selection(self, slug: str | None = None) -> None:
        if slug:
            for ci, items in enumerate(self.grid):
                for ri, tk in enumerate(items):
                    if tk["slug"] == slug:
                        self.col, self.row = ci, ri
                        self.offset[self.col] = min(self.offset[self.col], ri)
                        self._clamp_row()
                        return
        self._clamp_row()

    def cycle_sort(self) -> None:
        idx = _SORT_KEYS.index(self.sort_key)
        self.sort_key = _SORT_KEYS[(idx + 1) % len(_SORT_KEYS)]
        selected = self.selected()
        self.grid = [self._sorted(items) for items in self.grid]
        self.offset = [0] * len(_COLS)
        self._restore_selection(selected["slug"] if selected else None)

    def toggle_sort_direction(self) -> None:
        self.sort_desc = not self.sort_desc
        selected = self.selected()
        self.grid = [self._sorted(items) for items in self.grid]
        self.offset = [0] * len(_COLS)
        self._restore_selection(selected["slug"] if selected else None)

    def sort_label(self) -> str:
        arrow = "desc" if self.sort_desc else "asc"
        return f"{self.sort_key} {arrow}"

    def _clamp_row(self) -> None:
        n = len(self.grid[self.col])
        self.row = 0 if n == 0 else max(0, min(self.row, n - 1))

    def counts(self) -> list[int]:
        return [len(c) for c in self.grid]

    def move(self, dcol: int, drow: int) -> None:
        if dcol:
            self.col = (self.col + dcol) % len(_COLS)
            self.row = 0
            self.offset[self.col] = 0
        if drow:
            n = len(self.grid[self.col])
            if n:
                self.row = (self.row + drow) % n
        self._clamp_row()

    def to_edge(self, top: bool) -> None:
        n = len(self.grid[self.col])
        self.row = 0 if (top or not n) else n - 1
        self._clamp_row()

    def scroll(self, body_h: int) -> tuple[int, int, bool, bool]:
        """Keep the selected row inside a body_h window; return
        (start, end, more_above, more_below) for the active column."""
        body_h = max(1, body_h)
        off = self.offset[self.col]
        if self.row < off:
            off = self.row
        elif self.row >= off + body_h:
            off = self.row - body_h + 1
        n = len(self.grid[self.col])
        off = max(0, min(off, max(0, n - body_h)))
        self.offset[self.col] = off
        return off, min(n, off + body_h), off > 0, off + body_h < n

    def window(self, ci: int, body_h: int) -> tuple[int, list]:
        """(start_index, slice) for column ci honoring its scroll offset."""
        body_h = max(1, body_h)
        items = self.grid[ci]
        if ci == self.col:
            off, end, _, _ = self.scroll(body_h)
        else:
            off = min(self.offset[ci], max(0, len(items) - body_h))
            end = min(len(items), off + body_h)
        return off, items[off:end]

    def selected(self) -> dict | None:
        items = self.grid[self.col]
        return items[self.row] if items else None

    def detail(self) -> dict | None:
        tk = self.selected()
        if not tk:
            return None
        return {
            "slug": tk["slug"],
            "title": tk.get("title") or "",
            "priority": tk.get("priority") or "p?",
            "status": tk.get("workflow_status") or "?",
            "agent": tk.get("assigned_agent"),
            "blockers": list(tk.get("unmet_deps") or []),
            "ready": tk["slug"] in self.snapshot.get("ready", []),
        }

    def jump_to_next(self) -> None:
        ready = self.snapshot.get("ready", [])
        if not ready:
            return
        target = ready[0]
        for ci, _ in enumerate(_COLS):
            for ri, tk in enumerate(self.grid[ci]):
                if tk["slug"] == target:
                    self.col, self.row = ci, ri
                    return

    def action(self, key: str):
        tk = self.selected()
        if not tk:
            return None
        if key in ("c", "C"):
            return ("claim", tk["slug"])
        if key in ("f", "F"):
            return ("finish", tk["slug"])
        if key in ("e", "E"):
            return ("edit", tk["slug"])
        return None


_REPO_C, _UNIT_C, _DIR_C, _ACTION_C = 78, 245, 39, 208
_BOX_C = 220


class RepoView:
    """Curses-free state for the repo view: a flat repo list (folded by
    default, expand -> units + actions) that can be switched to a
    foldable directory tree. Fully unit-tested; the shell only renders
    ``visible_rows()`` and forwards keys."""

    def __init__(self, snapshot: dict):
        self.load(snapshot)
        self.tree = False
        self.box_mode = False
        self.expanded: set[str] = set()
        self.sel = 0

    def load(self, snapshot: dict) -> None:
        self.snapshot = snapshot or {
            "repos": [],
            "tree": {"dirs": [], "repos": [], "path": "/"},
        }

    # ---- row model -------------------------------------------------
    def _repo_rows(self, repo: dict, depth: int, key_prefix: str = "") -> list[dict]:
        rp = repo["repo_path"]
        k = key_prefix + rp
        exp = k in self.expanded
        label = repo["name"]
        if repo.get("remote"):
            label += "  (remote)"
        out = [
            {
                "kind": "repo",
                "key": k,
                "depth": depth,
                "text": label,
                "repo": repo,
                "expanded": exp,
                "foldable": True,
            }
        ]
        if exp:
            if repo.get("remote"):
                out.append(
                    {
                        "kind": "unit",
                        "key": k + "::@at",
                        "depth": depth + 1,
                        "foldable": False,
                        "text": "@ " + rp + " (units known on that box only)",
                    }
                )
            for u in repo["units"]:
                out.append(
                    {
                        "kind": "unit",
                        "key": k + "::" + u,
                        "depth": depth + 1,
                        "text": u,
                        "foldable": False,
                    }
                )
            out.append(
                {
                    "kind": "actions",
                    "key": k + "::@actions",
                    "depth": depth + 1,
                    "text": "actions: " + " ".join(repo["actions"]),
                    "foldable": False,
                }
            )
        return out

    def _walk_tree(self, node: dict, depth: int) -> list[dict]:
        out = []
        for d in node["dirs"]:
            exp = d["path"] in self.expanded
            out.append(
                {
                    "kind": "dir",
                    "key": d["path"],
                    "depth": depth,
                    "text": d["name"] + "/",
                    "expanded": exp,
                    "foldable": True,
                }
            )
            if exp:
                out.extend(self._walk_tree(d, depth + 1))
        for r in node["repos"]:
            out.extend(self._repo_rows(r, depth))
        return out

    def _box_rows(self) -> list[dict]:
        out = []
        for b in self.snapshot.get("boxes", []):
            key = "box::" + b["box_id"]
            exp = key in self.expanded
            tag = "local" if b.get("is_local") else "peer"
            label = (
                f"{b['box_id']} ({b.get('hostname') or '?'}) "
                f"[{tag}]  {len(b['repos'])} repo(s)"
            )
            out.append(
                {
                    "kind": "box",
                    "key": key,
                    "depth": 0,
                    "text": label,
                    "expanded": exp,
                    "foldable": True,
                    "box": b,
                }
            )
            if exp:
                for r in b["repos"]:
                    out.extend(self._repo_rows(r, 1, key_prefix=b["box_id"] + "::"))
        return out

    def visible_rows(self) -> list[dict]:
        if self.box_mode:
            return self._box_rows()
        if self.tree:
            return self._walk_tree(self.snapshot["tree"], 0)
        rows = []
        for r in self.snapshot["repos"]:
            rows.extend(self._repo_rows(r, 0))
        return rows

    # ---- navigation ------------------------------------------------
    def _clamp(self) -> None:
        n = len(self.visible_rows())
        self.sel = 0 if n == 0 else max(0, min(self.sel, n - 1))

    def move(self, d: int) -> None:
        n = len(self.visible_rows())
        if n:
            self.sel = (self.sel + d) % n

    def to_edge(self, top: bool) -> None:
        self.sel = 0 if top else max(0, len(self.visible_rows()) - 1)

    def selected(self) -> dict | None:
        rows = self.visible_rows()
        return rows[self.sel] if rows else None

    def toggle(self) -> None:
        row = self.selected()
        if not row or not row.get("foldable"):
            return
        k = row["key"]
        if k in self.expanded:
            self.expanded.discard(k)
        else:
            self.expanded.add(k)
        self._clamp()

    def toggle_tree(self) -> None:
        self.tree = not self.tree
        self.sel = 0

    def toggle_boxes(self) -> None:
        self.box_mode = not self.box_mode
        self.sel = 0


def _use_color() -> bool:
    return not os.environ.get("NO_COLOR") and _THEMES.get(
        os.environ.get("FROG_THEME", "ragbaz"), True
    )


def priority_color(priority: object) -> int:
    return _PRIO_C.get(str(priority or "p3").lower(), _PRIO_C["p3"])


def task_segments(tk: dict, ready: set | list) -> list[tuple[str, int]]:
    """[(text, xterm256_code)] for one task row, colour-coded exactly like
    `frog board`: base=priority, ★=220, ◆agent=39."""
    prio = tk.get("priority") or "p?"
    timestamp = task_time(tk)
    prefix = f"{timestamp} " if timestamp else ""
    segs = [(f"{prefix}{prio} {tk['slug']}", priority_color(prio))]
    if tk["slug"] in (ready or ()):
        segs.append((" ★", _READY_C))
    if tk.get("assigned_agent"):
        segs.append((f" ◆{tk['assigned_agent']}", _AGENT_C))
    return segs


def task_time(tk: dict) -> str:
    status = (tk.get("workflow_status") or "").lower()
    if status not in _TIME_STATUSES:
        return ""
    stamp = (
        tk.get("status_confidence_at")
        or tk.get("updated_at")
        or tk.get("created_at")
        or ""
    )
    return stamp[11:16] if len(stamp) >= 16 else ""


def task_lines(tk: dict, ready: set | list) -> list[list[tuple[str, int]]]:
    lines = [task_segments(tk, ready)]
    if tk.get("unmet_deps"):
        for dep in tk["unmet_deps"]:
            lines.append([(f"  └─ ⛓ {dep}", _BLOCK_C)])
    return lines


def help_overlay_lines(sort_label: str) -> list[str]:
    content = [
        "KEYS",
        "←/→ or Tab  switch column",
        "↑/↓         move selection (scrolls)",
        "g / G       top / bottom of column",
        "s           cycle sort key",
        "S           toggle sort direction",
        f"sort now    {sort_label}",
        "c           claim selected task",
        "e           edit selected title/priority",
        "f           finish selected task",
        "n           jump to scheduler's next pick",
        "r           force refresh   q  quit",
        f"{_RUNTIME_BINDING[0]}           {_RUNTIME_BINDING[1]}",
    ]
    inner = max(len(line) for line in content) + 4
    width = inner + 2
    rows = ["┌" + "─" * inner + "┐"]
    rows.extend("│  " + line.ljust(inner - 4) + "  │" for line in content)
    rows.append("└" + "─" * inner + "┘")
    assert all(len(row) == width for row in rows)
    return rows


def run(conn, *, agent: str) -> int:  # pragma: no cover - curses shell
    import curses
    import time
    from .model_backend import Backend
    from . import store as legacy_store
    store = conn if isinstance(conn, Backend) else legacy_store
    model_mode = isinstance(conn, Backend)

    from ragbaz_frog.main_cli import _FROG_ART, _conn_db_path, _db_fingerprint

    db_path = None if model_mode else _conn_db_path(conn)
    want_color = _use_color()

    def _loop(scr):
        curses.curs_set(0)
        scr.nodelay(True)
        scr.keypad(True)
        pairs: dict[int, int] = {}
        have_color = want_color and curses.has_colors()
        if have_color:
            curses.start_color()
            curses.use_default_colors()

        def C(code, *, bold=False, rev=False):
            a = 0
            if have_color:
                if code not in pairs and len(pairs) < 240:
                    idx = len(pairs) + 1
                    fg = code if curses.COLORS >= 256 else (code % 8)
                    try:
                        curses.init_pair(idx, fg, -1)
                        pairs[code] = idx
                    except curses.error:
                        pairs[code] = 0
                a = curses.color_pair(pairs.get(code, 0))
            if bold:
                a |= curses.A_BOLD
            if rev:
                a |= curses.A_REVERSE
            return a

        def put(y, x, s, attr=0, maxw=None):
            try:
                scr.addnstr(y, x, s, maxw if maxw is not None else max(1, len(s)), attr)
            except curses.error:
                pass

        st = TuiState(store.board_snapshot(conn), agent)
        rv = RepoView(store.repo_tree_snapshot(conn))
        view = "board"  # board | repos
        last_fp = None
        status = "claimed nothing yet"
        show_help = False
        runtime = runtime_lines()
        runtime_offset = 0

        while True:
            fp = (int(time.monotonic() / 2),) if model_mode else _db_fingerprint(db_path)
            if fp != last_fp:
                try:
                    snapshot = store.board_snapshot(conn)
                    repositories = store.repo_tree_snapshot(conn)
                    st.load(snapshot)
                    rv.load(repositories)
                except Exception as error:
                    if not model_mode:
                        raise
                    status = f'model refresh failed (display is stale): {error}'
                last_fp = fp
            scr.erase()
            h, w = scr.getmaxyx()

            # ---- header: RAGBAZ/frog + ASCII frog + TASK BOARD ----
            put(0, 2, "RAGBAZ", C(_ACCENT, bold=True))
            put(0, 8, "/frog", C(39, bold=True))
            _rlabel = (
                "  REPOS (boxes)"
                if rv.box_mode
                else "  REPOS (tree)"
                if rv.tree
                else "  REPOS"
            )
            put(
                0,
                14,
                f"  TASK BOARD  sort={st.sort_label()}" if view == "board" else _rlabel,
                C(_DIM),
            )
            for i, ln in enumerate(_FROG_ART):
                put(1 + i, 2, ln, C(_FROG_C))
            top = 1 + len(_FROG_ART) + 1

            if view == "runtime":
                put(top, 1, "RUNTIME / URLS / HUMAN WORKFLOWS", maxw=max(1, w - 2))
                for i, line in enumerate(
                    runtime[runtime_offset : runtime_offset + max(0, h - top - 3)]
                ):
                    put(top + 1 + i, 1, line, maxw=max(1, w - 2))
                put(
                    h - 1,
                    1,
                    f"{_RUNTIME_BINDING[0]} back  up/down scroll  r refresh  q quit",
                    maxw=max(1, w - 2),
                )
            elif view == "board":
                # ---- columns ----
                ncol = len(_COLS)
                visible_cols = max(1, min(ncol, w // 18))
                first = min(max(0, st.col - visible_cols // 2), ncol - visible_cols)
                colw = w // visible_cols
                detail_h = 4
                body_h = max(1, h - top - detail_h - 2)
                for ci, (key, label) in enumerate(_COLS):
                    if not first <= ci < first + visible_cols:
                        continue
                    x = (ci - first) * colw
                    items = st.grid[ci]
                    put(
                        top,
                        x,
                        f"{label} ({len(items)})".ljust(colw - 1),
                        C(_COL_C[key], bold=True),
                        colw - 1,
                    )
                    start, vis = st.window(ci, body_h)
                    if start > 0:
                        put(top + 1, x + colw - 3, "▲", C(_DIM))
                    gy = top + 2
                    for r, tk in enumerate(vis):
                        idx = start + r
                        sel = ci == st.col and idx == st.row
                        for line_index, segments in enumerate(
                            task_lines(tk, st.snapshot.get("ready", []))
                        ):
                            if gy >= top + 2 + body_h:
                                break
                            avail = colw - 2
                            cx = 0
                            line_sel = sel and line_index == 0
                            for stext, scode in segments:
                                if cx >= avail:
                                    break
                                chunk = stext[: avail - cx]
                                put(
                                    gy,
                                    x + cx,
                                    chunk,
                                    C(scode, bold=line_sel, rev=line_sel),
                                    len(chunk),
                                )
                                cx += len(chunk)
                            if cx < avail and line_sel:
                                put(
                                    gy,
                                    x + cx,
                                    " " * (avail - cx),
                                    C(priority_color(tk.get("priority")), rev=True),
                                    avail - cx,
                                )
                            gy += 1
                        if gy >= top + 2 + body_h:
                            break
                    if start + len(vis) < len(items):
                        put(top + 1 + body_h, x + colw - 3, "▼", C(_DIM))

                # ---- inspector for the selected task ----
                d = st.detail()
                iy = h - detail_h - 1
                put(iy, 0, "─" * (w - 1), C(_DIM))
                if d:
                    put(
                        iy + 1,
                        1,
                        f"{d['priority']} {d['slug']}  {d['title']}"[: w - 2],
                        C(priority_color(d["priority"]), bold=True),
                    )
                    meta = f"status={d['status']}  agent={d['agent'] or '-'}"
                    if d["ready"]:
                        meta += "  ★ ready"
                    put(iy + 2, 1, meta[: w - 2], C(_DIM))
                    bl = (
                        "blocked on: " + ", ".join(d["blockers"])
                        if d["blockers"]
                        else "no unmet dependencies"
                    )
                    put(iy + 3, 1, bl[: w - 2], C(203 if d["blockers"] else _FROG_C))
                # ---- recent strip + help/status ----
                rec = st.snapshot.get("recent", [])
                if rec:
                    e = rec[-1]
                    put(
                        h - 2,
                        1,
                        f"recent: {e['created_at'][11:19]} {e['kind']} {e['summary']}"[
                            : w - 2
                        ],
                        C(_DIM),
                    )
                hint = "?: help  " if not show_help else ""
                put(
                    h - 1,
                    1,
                    f"{hint}{_RUNTIME_BINDING[0]} runtime  q quit  ←/→ col  ↑/↓ task  s sort  S dir  c claim  e edit  f finish  n next  r refresh   | {status}"[
                        : w - 2
                    ],
                    C(_DIM),
                )
                if show_help:
                    lines = help_overlay_lines(st.sort_label())
                    hx = max(1, min(w - len(lines[0]) - 1, w // 2 - len(lines[0]) // 2))
                    hy = top + 2
                    for i, ln in enumerate(lines):
                        put(
                            hy + i, hx, ln, C(_ACCENT, bold=(i == 1), rev=True), len(ln)
                        )
            else:
                rows = rv.visible_rows()
                vis_h = max(1, h - top - 3)
                off = max(0, min(getattr(rv, "_off", 0), max(0, len(rows) - vis_h)))
                if rv.sel < off:
                    off = rv.sel
                elif rv.sel >= off + vis_h:
                    off = rv.sel - vis_h + 1
                rv._off = off
                _kc = {
                    "repo": _REPO_C,
                    "unit": _UNIT_C,
                    "dir": _DIR_C,
                    "actions": _ACTION_C,
                    "box": _BOX_C,
                }
                if not rows:
                    put(
                        top,
                        2,
                        "no registered repos (frog repo register <path>)",
                        C(_DIM),
                    )
                for i, row in enumerate(rows[off : off + vis_h]):
                    gy = top + i
                    idx = off + i
                    sel = idx == rv.sel
                    marker = ""
                    if row.get("foldable"):
                        marker = "v " if row.get("expanded") else "> "
                    line = ("  " * row["depth"]) + marker + row["text"]
                    put(
                        gy,
                        2,
                        line[: w - 4],
                        C(_kc.get(row["kind"], _DIM), bold=sel, rev=sel),
                        w - 4,
                    )
                d = rv.selected()
                iy = h - 2
                put(iy, 0, "-" * (w - 1), C(_DIM))
                if d and d["kind"] == "repo":
                    r = d["repo"]
                    put(
                        iy + 1,
                        1,
                        (
                            r["name"]
                            + "  "
                            + r["repo_path"]
                            + "  ["
                            + str(r.get("status") or "-")
                            + "]  "
                            + str(len(r["units"]))
                            + " unit(s)"
                        )[: w - 2],
                        C(_REPO_C),
                    )
                elif d:
                    put(iy + 1, 1, d["text"][: w - 2], C(_DIM))
                put(
                    h - 1,
                    1,
                    (
                        "q quit  v board  t tree  b boxes  up/dn move  "
                        "enter/space fold  g/G ends  r refresh"
                        "   | " + status
                    )[: w - 2],
                    C(_DIM),
                )
            scr.refresh()

            try:
                ch = scr.getch()
            except curses.error:
                ch = -1
            if ch == -1:
                curses.napms(150)
                continue
            c = chr(ch) if 0 <= ch < 256 else ""
            if c in ("q", "Q") or ch == 3:  # 3 = Ctrl-C (ETX)
                return 0
            if c == _RUNTIME_BINDING[0]:
                view = "board" if view == "runtime" else "runtime"
                runtime = runtime_lines()
                runtime_offset = 0
                continue
            if view == "runtime":
                if c == "r":
                    runtime = runtime_lines()
                elif ch == curses.KEY_DOWN:
                    runtime_offset = min(max(0, len(runtime) - 1), runtime_offset + 1)
                elif ch == curses.KEY_UP:
                    runtime_offset = max(0, runtime_offset - 1)
                continue
            if c in ("v", "V"):
                view = "repos" if view == "board" else "board"
                continue
            if view == "repos":
                if c in ("t", "T"):
                    rv.toggle_tree()
                elif c in ("b", "B"):
                    rv.toggle_boxes()
                elif ch == curses.KEY_UP:
                    rv.move(-1)
                elif ch == curses.KEY_DOWN:
                    rv.move(1)
                elif ch in (10, 13, curses.KEY_ENTER, 32):
                    rv.toggle()
                elif c == "g":
                    rv.to_edge(True)
                elif c == "G":
                    rv.to_edge(False)
                elif c in ("r", "R"):
                    last_fp = None
                continue
            if c == "?":
                show_help = not show_help
            elif ch in (curses.KEY_LEFT,) or ch == curses.KEY_BTAB:
                st.move(-1, 0)
            elif ch in (curses.KEY_RIGHT, 9):  # 9 = Tab
                st.move(1, 0)
            elif ch == curses.KEY_UP:
                st.move(0, -1)
            elif ch == curses.KEY_DOWN:
                st.move(0, 1)
            elif c == "g":
                st.to_edge(True)
            elif c == "G":
                st.to_edge(False)
            elif c in ("r", "R"):
                last_fp = None
            elif c in ("n", "N"):
                st.jump_to_next()
            elif c == "s":
                st.cycle_sort()
                status = f"sort={st.sort_label()}"
            elif c == "S":
                st.toggle_sort_direction()
                status = f"sort={st.sort_label()}"
            else:
                act = st.action(c)
                if act:
                    verb, slug = act
                    try:
                        if verb == "claim":
                            result = store.task_claim(conn, slug=slug, agent=agent)
                            status = f"claimed {slug}" if result.get('ok') else result.get('error', 'claim failed')
                        elif verb == "finish":
                            result = store.task_finish(
                                conn, slug=slug, agent=agent, verify=False
                            )
                            status = f"finished {slug}" if result.get('ok') else result.get('error', 'finish failed')
                        else:
                            tk = st.selected() or {}
                            old_title = tk.get("title") or ""
                            old_priority = tk.get("priority") or "p3"
                            scr.nodelay(False)
                            curses.echo()
                            try:
                                curses.curs_set(1)
                            except curses.error:
                                pass
                            y = max(2, h - 7)
                            put(
                                y,
                                1,
                                "Edit title (blank keeps current):".ljust(w - 2),
                                C(_ACCENT, bold=True),
                            )
                            put(y + 1, 1, old_title[: w - 2], C(_DIM))
                            title_raw = (
                                scr.getstr(y + 2, 1, max(1, w - 3))
                                .decode("utf-8", "replace")
                                .strip()
                            )
                            put(
                                y + 3,
                                1,
                                f"Edit priority p0/p1/p2/p3 (blank keeps {old_priority}):".ljust(
                                    w - 2
                                ),
                                C(_ACCENT, bold=True),
                            )
                            prio_raw = (
                                scr.getstr(y + 4, 1, 8)
                                .decode("utf-8", "replace")
                                .strip()
                            )
                            curses.noecho()
                            try:
                                curses.curs_set(0)
                            except curses.error:
                                pass
                            scr.nodelay(True)
                            r = store.task_edit(
                                conn,
                                slug,
                                title=title_raw or None,
                                priority=prio_raw or None,
                                actor=agent,
                            )
                            status = (
                                f"edited {slug}"
                                if r.get("ok")
                                else r.get("error", f"edit {slug} failed")
                            )
                    except Exception as e:
                        status = f"{verb} {slug} failed: {e}"
                        try:
                            curses.noecho()
                            curses.curs_set(0)
                            scr.nodelay(True)
                        except curses.error:
                            pass
                    last_fp = None

    try:
        return curses.wrapper(_loop)
    except KeyboardInterrupt:
        return 0
