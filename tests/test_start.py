"""Check what staymux does before it starts or attaches, with systemd's commands stubbed on PATH."""

import os
import pty
import select
import shutil
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "staymux"
BASH = shutil.which("bash") or "/bin/bash"  # found here, so a test may give staymux a bare PATH


def stubbed_env(tmp_path, **stubs):
    """Install each stub as a command named after its keyword (with dashes for underscores).

    Return an environment that finds them first on PATH.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, text in stubs.items():
        command = bin_dir / name.replace("_", "-")
        command.write_text(text)
        command.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


def run_staymux(commands, env):
    """Source staymux, run the bash commands, and return the result and the seconds it took."""
    started = time.monotonic()
    result = subprocess.run(
        [BASH, "-c", f'source "$1"; {commands}', "staymux-test", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return result, time.monotonic() - started


# --- run as a command -----------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [["bash", str(SCRIPT), "-V"], ["bash", "-s", "--", "-V"], ["bash", SCRIPT.name, "-V"]],
    ids=["file", "stdin", "path-lookup"],
)
def test_version_as_a_command(command):
    # Given a name that isn't in the current folder, bash looks it up in PATH, as for `bash -x staymux`.
    version = subprocess.run(
        ["bash", "-c", 'source "$1"; printf %s "$VERSION"', "staymux-test", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout
    result = subprocess.run(
        command,
        input=SCRIPT.read_text() if "-s" in command else None,
        cwd="/",
        env={**os.environ, "PATH": f"{SCRIPT.parent}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"staymux {version}\n"


# --- the cgroup files --------------------------------------------------------


def test_staymux_reads_where_processes_run_from_the_kernel():
    # tests/host/staymux points CGROUP_FILES at files of its own, and in the sandbox's cgroup namespace the kernel's
    # files name no unit, as files that aren't there wouldn't, so no command test can tell /proc from a wrong folder.
    # This checks the value the command reads from.
    result, _ = run_staymux('printf %s "$CGROUP_FILES"', os.environ)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "/proc"


# --- waiting for a stopping staymux.slice --------------------------------------

# Stands in for `systemctl --user list-jobs [--no-legend] staymux.slice`: it lists a stop job of the slice
# for $STOP_US microseconds from its first call and, like systemctl, prints a legend unless told not to.
# The calls numbered in $FAIL cannot reach the manager, and those in $HANG never answer (leaving a mark).
STUB_SYSTEMCTL_JOBS = r"""#!/bin/bash
printf '%s\n' "$*" >>"$STUB_LOG"
call=$(wc -l <"$STUB_LOG")
now=${EPOCHREALTIME/./}
((call > 1)) || echo "$now" >"$STUB_LOG.start"
[[ " $FAIL " != *" $call "* ]] || { echo 'Failed to connect to bus: No such file or directory' >&2; exit 1; }
[[ " $HANG " != *" $call "* ]] || { : >"$STUB_LOG.hung"; exec sleep 60; }
args=" $* "
[[ $args == *' --user '* && $args == *' list-jobs '* && $args == *' staymux.slice '* ]] || exit 0
legend=1
[[ $args != *' --no-legend '* ]] || legend=0
if ((now < $(<"$STUB_LOG.start") + STOP_US)); then
    ((!legend)) || echo 'JOB UNIT          TYPE STATE'
    echo '  7 staymux.slice stop waiting'
    ((!legend)) || printf '\n1 jobs listed.\n'
elif ((legend)); then
    echo 'No jobs running.'
fi
"""


def wait_for_slice_stop(tmp_path, stop_for=0.0, fail="", hang="", give_up_after=None):
    """Run wait_for_slice_stop with a stop job listed for stop_for seconds.

    Return the result, the seconds it took, and whether a query hung.
    """
    env = stubbed_env(tmp_path, systemctl=STUB_SYSTEMCTL_JOBS)
    env.update(STUB_LOG=str(tmp_path / "systemctl.log"), STOP_US=str(int(stop_for * 1_000_000)), FAIL=fail, HANG=hang)
    shorter = f"SLICE_STOP_TIMEOUT={give_up_after}; " if give_up_after else ""
    result, took = run_staymux(f"{shorter}wait_for_slice_stop", env)
    return result, took, (tmp_path / "systemctl.log.hung").exists()


# "At once" allows for slow process start-up; a run that waited wrongly would take the full 30 s.


def test_wait_for_slice_stop_goes_on_at_once_when_no_stop_is_queued(tmp_path):
    result, took, _ = wait_for_slice_stop(tmp_path)
    assert (result.returncode, result.stderr) == (0, "")
    assert took < 5


def test_wait_for_slice_stop_waits_until_the_stop_has_finished(tmp_path):
    result, took, _ = wait_for_slice_stop(tmp_path, stop_for=1.5)
    assert result.returncode == 0, result.stderr
    assert result.stderr == "staymux: waiting for staymux.slice to finish stopping.\n"
    assert took >= 1.5


def test_wait_for_slice_stop_goes_on_when_the_manager_cannot_be_reached(tmp_path):
    # As before this check existed: without an answer there is no telling, and starting reports what is wrong.
    result, took, _ = wait_for_slice_stop(tmp_path, stop_for=60, fail="1")
    assert (result.returncode, result.stderr) == (0, "")
    assert took < 5


def test_wait_for_slice_stop_keeps_waiting_when_a_query_fails_during_the_stop(tmp_path):
    result, took, _ = wait_for_slice_stop(tmp_path, stop_for=1.5, fail="2")
    assert result.returncode == 0, result.stderr
    assert took >= 1.5


@pytest.mark.parametrize("hang", ["", "2"], ids=["queries-answer", "a-query-hangs"])
def test_wait_for_slice_stop_gives_up_after_its_timeout(tmp_path, hang):
    result, took, hung = wait_for_slice_stop(tmp_path, stop_for=60, hang=hang, give_up_after=1)
    assert result.returncode == 1
    assert "staymux: staymux.slice is still stopping after 1s." in result.stderr
    assert 1 <= took < 4
    assert hung == bool(hang)


def test_wait_for_slice_stop_bounds_a_first_query_that_hangs(tmp_path):
    # No answer before the time is up counts as no answer at all, so the run goes on, quietly.
    result, took, hung = wait_for_slice_stop(tmp_path, stop_for=60, hang="1", give_up_after=1)
    assert (result.returncode, result.stderr, hung) == (0, "", True)
    assert took < 4


# --- lingering -----------------------------------------------------------------

# Stands in for logind's lingering setting, which loginctl show-user reports: on while $LINGER_FILE holds our UID.
STUB_LOGINCTL_SHOW_LINGER = r"""#!/bin/bash
[[ " $* " == *' show-user '* ]] || exit 0
[[ -e $LINGER_FILE && $(<"$LINGER_FILE") == "$EUID" ]] && echo yes || echo no
"""


def test_ensure_linger_names_a_missing_busctl(tmp_path):
    env = stubbed_env(tmp_path, loginctl=STUB_LOGINCTL_SHOW_LINGER)
    env.update(PATH=str(tmp_path / "bin"), LINGER_FILE=str(tmp_path / "linger"))  # nothing else, so no busctl
    result, _ = run_staymux("ME=someone; ensure_linger", env)
    assert result.returncode == 1
    assert "busctl (part of systemd) is missing" in result.stderr, result.stderr


# --- pausing after a warning ---------------------------------------------------


def pause_before_attaching(before, terminal, enter_after=None):
    """Run the bash commands in before, then pause_after_warnings, with PAUSE_SECONDS=2.

    On a pseudo-terminal if asked, pressing Enter after enter_after seconds if it is still waiting then.
    Return the exit status, what it printed, the seconds it took, and whether it was still waiting at Enter.
    """
    main, side = pty.openpty()
    started = time.monotonic()
    run = subprocess.Popen(
        [
            "bash",
            "-c",
            f'source "$1"; PAUSE_SECONDS=2; {before} 2>/dev/null; pause_after_warnings',
            "staymux-test",
            str(SCRIPT),
        ],
        stdin=side if terminal else subprocess.DEVNULL,
        stderr=side if terminal else subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    os.close(side)
    waiting_at_enter = None
    try:
        if enter_after is not None:
            time.sleep(enter_after)
            waiting_at_enter = run.poll() is None
            os.write(main, b"\n")
        run.wait(timeout=10)
        took = time.monotonic() - started
        shown = b""
        while select.select([main], [], [], 0)[0]:
            try:
                chunk = os.read(main, 4096)
            except OSError:
                break
            if not chunk:
                break
            shown += chunk
    finally:
        os.close(main)
        if run.poll() is None:
            run.kill()
    return run.returncode, shown.decode(errors="replace"), took, waiting_at_enter


@pytest.mark.parametrize(
    ("before", "terminal"),
    [(":", True), ("warn something", False), ("note just so you know", True)],
    ids=["no-warning", "no-terminal", "only-a-note"],
)
def test_pause_after_warnings_goes_on_at_once_without_a_warning_at_a_terminal(before, terminal):
    returncode, _, took, _ = pause_before_attaching(before, terminal)
    assert returncode == 0
    assert took < 1.5


def test_pause_after_warnings_waits_at_a_terminal_until_enter():
    # tmux's screen covers what was printed just before it, so a warning gets a moment to be read.
    returncode, shown, took, waiting_at_enter = pause_before_attaching("warn something", True, enter_after=1)
    assert (returncode, waiting_at_enter) == (0, True)
    assert "press Enter" in shown, shown
    assert took < 1.8


def test_pause_after_warnings_goes_on_by_itself_after_its_pause(tmp_path):
    returncode, shown, took, _ = pause_before_attaching("warn something", True)
    assert returncode == 0
    assert "continuing in 2 s" in shown, shown
    assert 2 <= took < 4
