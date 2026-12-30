import json
import os
import secrets
import subprocess
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field


@dataclass
class KonsoleTab:
    service: str
    session_id: int
    window_path: str
    title: str
    command: str


@dataclass
class KonsoleWindow:
    service: str
    window_path: str
    pid: str
    tabs: list[KonsoleTab] = field(default_factory=list)


def _run(args: list[str], timeout: float = 2.0) -> str:
    """Run a command and return stripped stdout, or empty string on failure."""
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout
        )
        return result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""


def _query(args: list[str], timeout: float = 2.0) -> str | None:
    """Run a command and return its exact output, or None if it failed.

    Unlike _run, this tells a failed call from one that returned an empty
    string, for values that get written back afterwards.
    """
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.removesuffix("\n")


def list_konsole_services() -> list[str]:
    output = _run(["qdbus6"])
    if not output:
        return []
    return [
        line.strip()
        for line in output.splitlines()
        if line.strip().startswith("org.kde.konsole-")
    ]


def _list_object_paths(service: str) -> list[str]:
    output = _run(["qdbus6", service])
    if not output:
        return []
    return [line.strip() for line in output.splitlines()]


def list_windows(service: str) -> list[str]:
    paths = _list_object_paths(service)
    return [p for p in paths if p.startswith("/Windows/")]


def list_sessions_for_window(service: str, window_path: str) -> list[int]:
    output = _run([
        "qdbus6", service, window_path,
        "org.kde.konsole.Window.sessionList",
    ])
    if not output:
        return []
    result = []
    for line in output.splitlines():
        line = line.strip()
        if line.isdigit():
            result.append(int(line))
    return result


def get_session_title(service: str, session_id: int) -> str:
    return _run([
        "qdbus6", service, f"/Sessions/{session_id}",
        "org.kde.konsole.Session.title", "1",
    ])


def get_foreground_pid(service: str, session_id: int) -> int:
    output = _run([
        "qdbus6", service, f"/Sessions/{session_id}",
        "org.kde.konsole.Session.foregroundProcessId",
    ])
    try:
        return int(output)
    except ValueError:
        return -1



def _get_all_commands(pids: list[int]) -> dict[int, str]:
    """Batch-fetch commands for all PIDs in one ps call."""
    valid = [p for p in pids if p > 0]
    if not valid:
        return {}
    pid_args = ",".join(str(p) for p in valid)
    output = _run(["ps", "-p", pid_args, "-o", "pid=,args="])
    result = {}
    for line in output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            try:
                result[int(parts[0])] = parts[1]
            except ValueError:
                pass
    return result


def _fetch_session_info(service: str, session_id: int) -> tuple[int, str, int]:
    """Fetch title and fg PID for a single session (runs in thread pool)."""
    title = get_session_title(service, session_id)
    fg_pid = get_foreground_pid(service, session_id)
    return session_id, title, fg_pid


def get_all_tabs() -> list[KonsoleWindow]:
    windows = []
    # Collect the structure first (few calls)
    session_jobs: list[tuple[str, str, list[int]]] = []
    for service in list_konsole_services():
        for win_path in list_windows(service):
            session_ids = list_sessions_for_window(service, win_path)
            session_jobs.append((service, win_path, session_ids))

    # Fetch all session titles + fg PIDs in parallel
    all_results: dict[tuple[str, int], tuple[str, int]] = {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = {}
        for service, _, session_ids in session_jobs:
            for sid in session_ids:
                key = (service, sid)
                futures[pool.submit(_fetch_session_info, service, sid)] = key
        for future in futures:
            sid, title, fg_pid = future.result()
            key = futures[future]
            all_results[key] = (title, fg_pid)

    # Batch-fetch all commands in one ps call
    all_pids = [fg_pid for title, fg_pid in all_results.values()]
    commands = _get_all_commands(all_pids)

    # Build the result
    for service, win_path, session_ids in session_jobs:
        pid = service.removeprefix("org.kde.konsole-")
        win = KonsoleWindow(service=service, window_path=win_path, pid=pid)
        for sid in session_ids:
            title, fg_pid = all_results.get((service, sid), ("", -1))
            win.tabs.append(KonsoleTab(
                service=service,
                session_id=sid,
                window_path=win_path,
                title=title,
                command=commands.get(fg_pid, ""),
            ))
        windows.append(win)
    return windows


def set_current_session(service: str, window_path: str, session_id: int) -> None:
    _run([
        "qdbus6", service, window_path,
        "org.kde.konsole.Window.setCurrentSession", str(session_id),
    ])


def _run_kwin_script(js: str, name: str) -> None:
    """Load, run, and clean up a KWin script."""
    _run([
        "qdbus6", "org.kde.KWin", "/Scripting",
        "org.kde.kwin.Scripting.unloadScript", name,
    ])

    with tempfile.NamedTemporaryFile(mode="w", suffix=".js", delete=False) as f:
        f.write(js)
        script_path = f.name

    try:
        script_id = _run([
            "qdbus6", "org.kde.KWin", "/Scripting",
            "org.kde.kwin.Scripting.loadScript", script_path, name,
        ])
        if script_id and script_id != "-1":
            _run([
                "qdbus6", "org.kde.KWin", f"/Scripting/Script{script_id}",
                "org.kde.kwin.Script.run",
            ])
            _run([
                "qdbus6", "org.kde.KWin", f"/Scripting/Script{script_id}",
                "org.kde.kwin.Script.stop",
            ])
        _run([
            "qdbus6", "org.kde.KWin", "/Scripting",
            "org.kde.kwin.Scripting.unloadScript", name,
        ])
    finally:
        os.unlink(script_path)


def raise_window(pid: int, title: str) -> None:
    """Raise the window of Konsole process `pid` that is titled `title`.

    All windows of a Konsole process share one pid, and Wayland gives a
    script no window id to go by, so the caption is the only thing that
    tells them apart. Qt builds it as "<title> — <application name>". The
    title has to match in full: a substring test would also accept the
    caption "puppet : bash (remote) — Konsole" for the title "puppet : bash".

    Falls back to the pid's only window when nothing matches, and raises
    nothing when the pid owns several: better than raising the wrong one.
    """
    _run_kwin_script(f"""\
var title = {json.dumps(title)};
var sep = " \\u2014 ";
function titled(w) {{
    var c = w.caption;
    if (c === title) return true;
    // The title, then exactly one more " — " part: the application name.
    return c.indexOf(title + sep) === 0
        && c.indexOf(sep, title.length + sep.length) === -1;
}}
var mine = workspace.windowList().filter(function (w) {{ return w.pid === {pid}; }});
var hits = mine.filter(titled);
var target = hits.length > 0 ? hits[0] : (mine.length === 1 ? mine[0] : null);
if (target) workspace.activeWindow = target;
""", "FocusKonsole")


def _shown_title(service: str, window_path: str) -> tuple[int | None, str]:
    """Return the session a window is titled after, and that title.

    Konsole titles a window after the session that last had keyboard focus
    in it, and currentSession() reports that same session. Neither follows
    setCurrentSession() until the window gets focus, so on an unfocused
    window the two stay in step with the caption KWin has.
    """
    try:
        session_id = int(_run([
            "qdbus6", service, window_path,
            "org.kde.konsole.Window.currentSession",
        ]))
    except ValueError:
        return None, ""
    # title(1) is the displayed title, the one that ends up in the caption.
    # Konsole only uses title(0) (the NameRole, often a constant such as
    # "claude" shared by many tabs) when there is no displayed title.
    title = get_session_title(service, session_id) or _run([
        "qdbus6", service, f"/Sessions/{session_id}",
        "org.kde.konsole.Session.title", "0",
    ])
    return session_id, title


@contextmanager
def _unique_title(service: str, session_id: int) -> Iterator[str | None]:
    """Give a session a title no other window has, for the length of the block.

    When two windows of one process show the same title, their captions are
    identical and nothing in KWin tells them apart. Renaming the session one
    of them is titled after changes that window's caption at once, even
    while it is unfocused, which makes it the only match.

    Yields the temporary title, or None (having changed nothing) when the
    session's title and formats could not be read back first.
    """
    path = f"/Sessions/{session_id}"
    title = _query(["qdbus6", service, path, "org.kde.konsole.Session.title", "1"])
    formats = [
        _query(["qdbus6", service, path, "org.kde.konsole.Session.tabTitleFormat", str(context)])
        for context in (0, 1)
    ]
    if title is None or None in formats:
        yield None
        return

    marked = f"{title} <konsole-tray {secrets.token_hex(4)}>".strip()
    _run(["qdbus6", service, path, "org.kde.konsole.Session.setTitle", "1", marked])
    try:
        yield marked
    finally:
        # setTitle(1, ...) also replaces both tab title formats (local and
        # remote) with the literal title, which would freeze the tab's name.
        # So the title goes back first and the formats after it.
        _run(["qdbus6", service, path, "org.kde.konsole.Session.setTitle", "1", title])
        for context, fmt in enumerate(formats):
            _run([
                "qdbus6", service, path,
                "org.kde.konsole.Session.setTabTitleFormat", str(context), fmt,
            ])


def activate_tab(tab: KonsoleTab) -> None:
    """Raise the Konsole window that holds the tab, then switch to the tab.

    The window is found by the title it shows right now, which is the title
    of whichever session it is currently titled after, not the target's.
    If another window of the same process shows that same title, the
    session is renamed for a moment so that the caption identifies the
    window.
    """
    try:
        pid = int(tab.service.removeprefix("org.kde.konsole-"))
    except ValueError:
        return

    windows = list_windows(tab.service)
    with ThreadPoolExecutor(max_workers=16) as pool:
        shown = dict(zip(
            windows,
            pool.map(lambda path: _shown_title(tab.service, path), windows),
        ))
    current_sid, title = shown.get(tab.window_path, (None, ""))
    elsewhere = [t for path, (_, t) in shown.items() if path != tab.window_path]

    if current_sid is not None and (not title or title in elsewhere):
        with _unique_title(tab.service, current_sid) as marked:
            raise_window(pid, marked or title)
    else:
        raise_window(pid, title)
    set_current_session(tab.service, tab.window_path, tab.session_id)
