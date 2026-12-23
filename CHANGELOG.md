# Changelog

## Unreleased

staymux is rewritten around one unprivileged user on a systemd host. The commands in the README, their options and exit statuses stay the same, and sessions started by 1.0.0 carry over.

New:

- When bash is logged out for being idle (`TMOUT`) in a staymux window, the window and its output stay. Once no other pane of the session has a shell or program running, staymux detaches from the terminal, as if the session had ended. `staymux NAME` then starts a fresh shell below the old output. A shell ended with `exit` still closes its window. This works for windows opened by this version, and where bash prints its message in English; `TMOUT` itself is never changed.

Changed:

- `staymux -l`, and `staymux` with several sessions, print tmux's own session list.
- `staymux -k all` stops `staymux.slice` through systemd without asking tmux, and no longer counts the sessions it ended.
- staymux now waits for tmux to finish loading your configuration, however long it takes. Press Ctrl-C to interrupt it.
- Use single-line tmux session names. staymux now reads one session per line.
- A shell whose `$TMUX` names the staymux socket counts as inside staymux whenever that server answers, without checking that the shell descends from it.
- `--` before a session name is no longer accepted.

Removed:

- Time limits for a tmux server that doesn't answer. Press Ctrl-C; `staymux -k all` still works.
- The check that a running server is in `staymux.slice`, and the warnings when it isn't or when lingering is off for a session that already runs.
- Waiting for an earlier `staymux -k all` to finish. If a session can't start yet, try again.
- The pause that kept a warning on screen before attaching.
- Repairing `HOME`, `USER` and the `XDG_*` folders after `su -m` or `sudo -E`, and resetting inherited Bash options.
- Support for running inside another PID or cgroup namespace.
- Bringing back a tmux server whose socket file was deleted, reporting other tmux servers bound to the same socket, and listing processes left in `staymux.slice`. If you delete `staymux.sock` by hand, end the old server yourself (`pgrep -u "$USER" -a tmux`).

## 1.0.0

First release.
