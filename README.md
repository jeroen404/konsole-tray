# konsole-tray

A small KDE system tray app that gives you a spotlight-style search window
for finding and jumping to any open Konsole tab across all your Konsole
windows. Search by tab title or by the command currently running in that
tab (so `ssh foo` tabs are easy to spot). Clicking a result raises the
containing Konsole window and switches to that tab.

## Compatibility

Only works on KDE Plasma with KWin. Used daily on Wayland (Plasma 6). On
X11 (Plasma 6, `kwin_x11`) listing, searching and raising tabs were
checked in a headless test session, the tray icon was not. Nothing has
been checked on Plasma 5.

## Install

Prebuilt packages are published to an apt repository on GitHub Pages:

    echo 'deb [trusted=yes] https://jeroen404.github.io/konsole-tray ./' \
      | sudo tee /etc/apt/sources.list.d/konsole-tray.list
    sudo apt update && sudo apt install konsole-tray

The repository is unsigned; `[trusted=yes]` tells apt to accept it without a
GPG signature.

## Build a .deb

```
dpkg-buildpackage -us -uc -b
```

## Making remote tab titles useful

The tray search shows each tab's title and its currently-running command.
For local tabs Konsole produces titles like `404.eu: nvtop` out of the
box. For remote (SSH) sessions you need to help it along by having the
remote shell emit the tab title via escape sequences.

### Remote `~/.bashrc`

```bash
case $TERM in
    xterm*|rxvt*|konsole*)
        PROMPT_COMMAND='printf "\033]0;%s: bash\007" "${HOSTNAME%%.*}"'
        trap 'printf "\033]0;%s: %s\007" "${HOSTNAME%%.*}" "${BASH_COMMAND%% *}"' DEBUG
        ;;
esac
```

`PROMPT_COMMAND` resets the title to `host: bash` when the prompt
returns; the `DEBUG` trap updates it to `host: <cmd>` each time a command
runs. `${BASH_COMMAND%% *}` strips arguments — drop that suffix if you
want the whole command line in the title.

### Konsole profile

Settings → Edit Current Profile → Tabs → **Remote Tab Title Format**: set
it to `%w`. That tells Konsole to display whatever title the remote shell
set via escape sequence, instead of its default `(%u) %H` format.

You don't need a separate remote profile — Konsole auto-switches between
"local" and "remote" tab title formats within the same profile based on
whether it's receiving title escape sequences.

## How it works

Everything happens through D-Bus — it doesn't link against any KDE
libraries, it just shells out to `qdbus6`.

### Enumerating tabs

1. List bus names starting with `org.kde.konsole-` — each running
   Konsole process registers one, with its pid as a suffix.
2. For each service, enumerate object paths and keep the ones matching
   `/Windows/N` — one path per Konsole window.
3. For each window, call `org.kde.konsole.Window.sessionList` to get the
   session ids of its tabs.
4. For each session, fetch `Session.title(1)` (the tab title) and
   `Session.foregroundProcessId` in parallel across a thread pool.
5. Finally, one batched `ps -p <all pids> -o pid=,args=` resolves every
   foreground PID to a command line — this is what lets you search tabs
   by the command running in them, and turns the slow per-session `ps`
   into a single call.

### Activating a tab

A handful of D-Bus calls, one KWin script:

1. `Window.currentSession()` on every window of the target's Konsole
   process, and that session's `title(1)` — the title each window shows
   right now. (`title(0)` is only used when `title(1)` is empty.)
2. Run a KWin script via `org.kde.KWin /Scripting` that walks
   `workspace.windowList()`, filters by `window.pid`, and sets
   `workspace.activeWindow` to the window whose caption is exactly
   `<title> — Konsole` for the target window's title. The script has a
   fallback: if no caption matches and the pid owns exactly one window,
   raise that one — otherwise do nothing (better than picking the wrong
   window).
3. Once the window is active, call `Window.setCurrentSession(targetId)`
   to switch to the desired tab.

The KWin script itself is written to a temp file, loaded via
`Scripting.loadScript`, run, stopped, and unloaded — that's the only
interface KWin gives scripts from outside.

### Why the caption, and why the current tab's title

All windows of a Konsole process share one pid, and on Wayland neither
Konsole's D-Bus interface nor KWin's scripting API exposes an id that
links a `/Windows/N` object to a KWin window. The caption is the only
thing both sides know.

Konsole titles a window after the session that last had keyboard focus
in it, and `currentSession()` reports that same session. Neither follows
`setCurrentSession` until the window gets focus. So the window is found
by the title of whatever it shows *now*, not by the target tab's title,
and the tab switch comes last.

### When two windows show the same title

If another window of the same process shows the same title (two windows
both on a `puppet : bash` tab), their captions are identical. Step 1
detects that, and the session the target window is titled after is then
renamed for the duration of step 2: `Session.setTitle(1, "<title>
<konsole-tray 1a2b3c4d>")`. Konsole pushes the new caption to KWin at
once, even for an unfocused window, so the script has exactly one match.

`setTitle(1, …)` also overwrites the session's local and remote tab
title formats with the literal title, so afterwards the title is put
back first and both formats (read beforehand with `tabTitleFormat`)
after it. You may see the suffix flash in the tab for a fraction of a
second. If konsole-tray is killed in that window the tab keeps the
suffixed name; rename the tab to get its format back.

To never need this, put `%#` (the session number) in the tab title
format: every title is then unique.
