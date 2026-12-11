# Changelog

## Unreleased

- staymux no longer tries to bring back a tmux server whose socket file was deleted, or reports other tmux servers bound to the same socket. If you delete `staymux.sock` by hand, end the old server yourself (`pgrep -u "$USER" -a tmux`).
- A shell whose `$TMUX` names the staymux socket counts as inside staymux whenever that server answers, without checking that the shell descends from it.

## 1.0.0

First release.
