# Changelog

## Unreleased

- Use single-line tmux session names. staymux now reads one session per line and no longer resets inherited Bash options.
- staymux now waits for tmux to finish loading your configuration. Press Ctrl-C to interrupt startup if it hangs.
- Starting a server no longer lists processes left in `staymux.slice` by a previous server.
- staymux no longer tries to bring back a tmux server whose socket file was deleted, or reports other tmux servers bound to the same socket. If you delete `staymux.sock` by hand, end the old server yourself (`pgrep -u "$USER" -a tmux`).
- A shell whose `$TMUX` names the staymux socket counts as inside staymux whenever that server answers, without checking that the shell descends from it.

## 1.0.0

First release.
