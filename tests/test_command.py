"""Run staymux as a command, as its user would, and check what they see: attaching, listing, the messages.

Each test gets a host of its own: a private /run/user/$UID, a home with a tmux.conf that pins what panes run, and
tests/host first on PATH, where stubs stand in for systemd and logind. tmux is real. The stubs keep their state in the
test's host folder: calls (every call), unexpected (calls staymux has no business making, which fail the test),
linger, policy, starting and run-fails, each described in the stub that reads it.
"""

import contextlib
import fcntl
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import termios
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="native tmux required")

HOST = Path(__file__).resolve().parent / "host"
STAYMUX = HOST.parent.parent / "staymux"
UID = os.getuid()
RUN = Path(f"/run/user/{UID}")  # where staymux always looks; the sandbox's /run is its own
SOCK = RUN / "staymux.sock"
STAYMUX_WAITS = 20  # how long a run may take to attach or end
POLL = 0.05  # how often to ask tmux, each time a client of its own
HOSTNAME = "testhost"  # bash keeps the one it is given, so no message names the machine running the tests
# What panes run, pinned: a first pane waits, and a command given to new-window runs in sh, not the login shell.
TMUX_CONF = "set -g default-shell /bin/sh\nset -g default-command 'exec sleep 3600'\n"


def wait_until(condition, timeout, step=0.02):
    """Call condition until it returns something true and return that, or its last answer after timeout seconds."""
    deadline = time.monotonic() + timeout
    while True:
        found = condition()
        if found or time.monotonic() > deadline:
            return found
        time.sleep(step)


def started_by(state):
    """The processes whose environment names state as their STAYMUX_TEST_HOST.

    That is whatever one test started, from staymux to the tmux server and its panes, and nothing else.
    """
    marker = f"STAYMUX_TEST_HOST={state}".encode()
    pids = []
    for entry in Path("/proc").iterdir():
        try:
            if (
                entry.name.isdigit()
                and int(entry.name) != os.getpid()
                and marker in (entry / "environ").read_bytes().split(b"\0")
            ):
                pids.append(int(entry.name))
        except OSError:  # gone meanwhile, or not ours
            pass
    return pids


def sweep(state):
    """End the processes one test started, and any they start meanwhile, and wait until they have gone."""
    for _ in range(50):
        pids = started_by(state)
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        wait_until(lambda pids=pids: not set(pids) & set(started_by(state)), 1)
    pytest.fail(f"processes of {state} kept starting: {started_by(state)}")


def gone_pid():
    """The PID of a process that has ended."""
    process = subprocess.Popen(["true"])
    process.wait()
    return process.pid


class Terminal:
    """A run of staymux on a terminal of its own, 80 columns by 24 lines, read as the user would see it."""

    def __init__(self, host, argv, env):
        self.host = host
        self.fd, side = os.openpty()
        self.tty = os.ttyname(side)
        fcntl.ioctl(side, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        self.pid = os.fork()
        if self.pid == 0:  # as pty.fork, which doesn't say which terminal it made
            try:
                os.setsid()
                os.close(self.fd)
                for fd in (0, 1, 2):
                    os.dup2(side, fd)
                os.close(side)
                os.close(os.open(self.tty, os.O_RDWR))  # the first terminal a session leader opens becomes its own
                os.execve(argv[0], argv, env)
            finally:
                os._exit(127)
        os.close(side)
        self.shown = bytearray()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.status = None

    def _read(self):
        while True:
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                return
            if not chunk:
                return
            self.shown += chunk

    def ended(self):
        if self.status is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.status = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
        return self.status is not None

    def session(self):
        """The session a tmux client shows on this terminal, or None while none does."""
        listed = self.host.tmux("list-clients", "-F", "#{client_tty} #{session_name}").stdout
        for line in listed.splitlines():
            tty, session = line.split(" ", 1)
            if tty == self.tty:
                return session
        return None

    def attached(self, timeout=STAYMUX_WAITS):
        """The session this run attached its terminal to, once it has, or None if it ended without attaching."""
        ended = object()
        found = wait_until(lambda: self.session() or (self.ended() and ended), timeout, step=POLL)
        assert found, f"staymux neither attached nor ended within {timeout}s:\n{self.text()}"
        return None if found is ended else found

    def finish(self, timeout=10):
        """Detach this run's client, if it has one, and return its exit status and what it showed."""
        if self.session():
            self.host.tmux("detach-client", "-t", self.tty)
        assert wait_until(self.ended, timeout), f"staymux did not end within {timeout}s:\n{self.text()}"
        self.reader.join(timeout)
        assert not self.reader.is_alive(), f"something still holds the terminal staymux ran on:\n{self.text()}"
        return self.status, self.text()

    def text(self):
        return self.shown.decode(errors="replace").replace("\r\n", "\n")

    def end(self):
        if not self.ended():
            os.kill(self.pid, signal.SIGKILL)
            wait_until(self.ended, 5)

    def close(self):
        """Close the terminal, once nothing holds its other side (see Host.close)."""
        self.reader.join(5)  # it ends once the terminal hangs up
        if not self.reader.is_alive():  # else leave the fd open, so it can't be reused under the reader
            os.close(self.fd)


class Host:
    """The host a test runs staymux on; see the module's docstring."""

    def __init__(self, tmp_path):
        self.state = tmp_path / "host"
        self.state.mkdir()
        (self.state / "linger").write_text(f"{UID}\n")
        self.home = tmp_path / "home"
        self.home.mkdir()
        (self.home / ".tmux.conf").write_text(TMUX_CONF)
        self.terminals = []
        self.panes = 0

    def env(self, **changes):
        """The environment of a login on this host, with the given changes; a change to None unsets a variable."""
        env = {name: value for name, value in os.environ.items() if not name.startswith(("TMUX", "XDG_"))}
        env.update(
            PATH=f"{HOST}{os.pathsep}{os.environ['PATH']}",
            HOME=str(self.home),
            HOSTNAME=HOSTNAME,
            TERM="xterm-256color",
            STAYMUX_TEST_HOST=str(self.state),
        )
        for name, value in changes.items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        return env

    def run(self, *args, **env_changes):
        """Run staymux without a terminal and return the result."""
        return subprocess.run(
            [str(STAYMUX), *args],
            env=self.env(**env_changes),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=STAYMUX_WAITS,
            check=False,
        )

    def terminal(self, *args, **env_changes):
        """Start staymux on a terminal of its own."""
        terminal = Terminal(self, [str(STAYMUX), *args], self.env(**env_changes))
        self.terminals.append(terminal)
        return terminal

    def tmux(self, *args):
        """Run a tmux command on staymux's socket, as the user would."""
        return subprocess.run(
            ["tmux", "-S", str(SOCK), *args], env=self.env(), capture_output=True, text=True, timeout=10, check=False
        )

    def sessions(self):
        return self.tmux("list-sessions", "-F", "#{session_name}").stdout.split()

    def server_pid(self):
        return int(self.tmux("display-message", "-p", "#{pid}").stdout)

    def started(self, name):
        """Start session name with staymux, as a user who has since detached from it."""
        terminal = self.terminal(name)
        assert terminal.attached() == name, terminal.text()
        status, shown = terminal.finish()
        assert status == 0, shown

    def in_pane(self, session, *args, ends_server=False):
        """Run staymux from a new window in session, as from a shell in one of its panes.

        Return its exit status, what it printed and what it printed as errors. With ends_server, staymux is to end
        the server and the pane with it, so its status is None if the pane has gone by then.
        """
        self.panes += 1
        out, err, status = (self.state / f"pane{self.panes}.{part}" for part in ("out", "err", "status"))
        staymux = " ".join(shlex.quote(word) for word in [str(STAYMUX), *args])
        command = f"{staymux} >{shlex.quote(str(out))} 2>{shlex.quote(str(err))}; echo $? >{shlex.quote(str(status))}"
        created = self.tmux("new-window", "-t", f"={session}:", command)
        assert created.returncode == 0, created.stderr

        def ended():
            if status.exists() and status.read_text().endswith("\n"):
                return True
            return ends_server and self.tmux("has-session").returncode != 0

        def read(path):
            return path.read_text() if path.exists() else ""  # a pane can go before its shell opens them

        if not wait_until(ended, STAYMUX_WAITS, step=POLL):
            pytest.fail(f"staymux did not end in the pane within {STAYMUX_WAITS}s:\n{read(out)}{read(err)}")
        code = read(status)
        return int(code) if code.endswith("\n") else None, read(out), read(err)

    def calls(self, command=None):
        """The calls staymux made to the stubbed commands, in order, each as the list of its arguments.

        Given a command, its calls only, without its name.
        """
        log = self.state / "calls"
        calls = [shlex.split(line) for line in log.read_text().splitlines()] if log.exists() else []
        return calls if command is None else [call[1:] for call in calls if call[0] == command]

    def close(self):
        """End what the test started and remove what host() made, even if a step fails."""
        try:
            for terminal in self.terminals:
                terminal.end()
            try:
                self.tmux("kill-server")  # even one whose title has overwritten its environment, on some builds
            except subprocess.TimeoutExpired:
                pass  # a stopped server, say, which the sweep ends
            sweep(self.state)
        finally:
            for terminal in self.terminals:
                terminal.close()
            for made in (RUN, Path("/run/systemd/system")):
                shutil.rmtree(made, ignore_errors=True)
            # host() made these too; remove them if nothing else is in them.
            for parent in ("/run/user", "/run/systemd"):
                with contextlib.suppress(OSError):
                    os.rmdir(parent)
        unexpected = self.state / "unexpected"
        assert not unexpected.exists(), "staymux made calls no stub expects:\n" + unexpected.read_text()


@pytest.fixture
def host(tmp_path):
    # A real /run belongs to root; the sandbox mounts one of its own, owned by whoever runs the tests and empty but
    # for what these tests make, which each removes again. So no test can empty a real runtime directory.
    if os.stat("/run").st_uid != UID:
        pytest.fail("/run belongs to someone else, so it is not the sandbox's own; run the tests with ./run-tests")
    if os.listdir("/run"):
        found = ", ".join(sorted(os.listdir("/run")))
        pytest.fail(f"/run holds {found}: a test before this one left it, or this is not the sandbox's own /run")
    host = Host(tmp_path)
    try:
        RUN.mkdir(mode=0o700, parents=True)
        Path("/run/systemd/system").mkdir(parents=True)
        yield host
    finally:
        host.close()


# --- a shell whose $TMUX names staymux's socket ---------------------------------------------------------------------


def test_a_shell_left_with_the_tmux_of_a_server_that_has_gone_attaches_to_a_new_one(host):
    # After a crash a shell outside staymux can still carry $TMUX naming its socket. With no server answering,
    # staymux acts as it would outside tmux, rather than list sessions to switch to from a pane that isn't there.
    terminal = host.terminal(TMUX=f"{SOCK},{gone_pid()},0", TMUX_PANE="%0")
    assert terminal.attached() == HOSTNAME, terminal.text()
    status, shown = terminal.finish()
    assert status == 0, shown
    assert f"[detached (from session {HOSTNAME})]" in shown


def test_a_shell_left_with_the_tmux_of_an_earlier_server_attaches_to_the_one_running_now(host):
    # $TMUX names a server that has gone, and another now answers: switch-client would act on no client of this
    # shell, so it counts as outside staymux, and plain staymux attaches to the one session.
    host.started("alpha")
    terminal = host.terminal(TMUX=f"{SOCK},{gone_pid()},0", TMUX_PANE="%0")
    assert terminal.attached() == "alpha", terminal.text()
    assert terminal.finish()[0] == 0


def test_staymux_in_a_pane_lists_the_sessions_and_switches_to_another(host):
    terminal = host.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    status, listed, errors = host.in_pane("alpha")
    assert (status, errors) == (0, "")
    assert listed.startswith("alpha: ") and "staymux NAME" in listed

    assert host.in_pane("alpha", "beta") == (0, "", "")
    assert (terminal.session(), host.sessions()) == ("beta", ["alpha", "beta"])
    status, shown = terminal.finish()
    assert status == 0, shown
    assert "[detached (from session beta)]" in shown


def test_staymux_refuses_to_run_inside_another_tmux(host):
    result = host.run(TMUX="/tmp/tmux-1000/default,4242,0", TMUX_PANE="%3")
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == (
        "staymux: this shell runs inside another tmux server (/tmp/tmux-1000/default); staymux does not nest tmux.\n"
        "  Detach from it first (prefix key, then d), or use a terminal outside tmux, then run staymux again.\n"
    )
    assert host.sessions() == []


# --- staymux and staymux NAME --------------------------------------------------------------------------------------


def test_staymux_starts_every_session_through_a_scope_of_staymux_slice(host):
    # The scope is what outlives logout, and any session may be the one that starts the server. SendSIGHUP: stopping
    # it also ends interactive shells, which ignore SIGTERM.
    terminal = host.terminal()
    assert terminal.attached() == HOSTNAME, terminal.text()
    assert terminal.finish()[0] == 0
    host.started("beta")
    runs = host.calls("systemd-run")
    assert len(runs) == 2
    for run, name in zip(runs, (HOSTNAME, "beta")):
        options, command = run[: run.index("tmux")], run[run.index("tmux") :]
        assert {"--user", "--scope", "--slice=staymux.slice", "--property=SendSIGHUP=yes"} <= set(options)
        assert command[:4] == ["tmux", "-S", str(SOCK), "new-session"]
        assert "-d" in command[4:] and command[command.index("-s") + 1] == name


@pytest.mark.parametrize("hostname", ["all", "my host"])
def test_staymux_names_its_first_session_main_where_the_hostname_cannot_be_a_name(host, hostname):
    terminal = host.terminal(HOSTNAME=hostname)
    assert terminal.attached() == "main", terminal.text()
    assert terminal.finish()[0] == 0


def test_several_terminals_starting_at_once_end_up_on_one_server(host):
    names = ["alpha", "beta", "alpha", "beta", "alpha"]
    terminals = [host.terminal(name) for name in names]
    assert [terminal.attached() for terminal in terminals] == names, [terminal.text() for terminal in terminals]
    assert sorted(host.sessions()) == ["alpha", "beta"]


def test_ctrl_c_interrupts_startup_and_explains_how_to_stop_a_stuck_server(host):
    (host.home / ".tmux.conf").write_text(
        """run-shell 'touch "$HOME/loading"; until test -e "$HOME/resume"; do sleep 0.1; done'\n"""
    )
    terminal = host.terminal("alpha")
    try:
        assert wait_until((host.home / "loading").exists, 5), terminal.text()
        os.write(terminal.fd, b"\x03")
        assert wait_until(terminal.ended, 5), terminal.text()
    finally:
        (host.home / "resume").touch()
    status, shown = terminal.finish()
    assert status == 130, shown
    assert "staymux -k all" in shown, shown


@pytest.mark.parametrize("args", [["beta"], ["--", "beta"]])
def test_staymux_name_creates_that_session_beside_the_others_and_attaches_to_it(host, args):
    host.started("alpha")
    server = host.server_pid()
    terminal = host.terminal(*args)
    assert terminal.attached() == "beta", terminal.text()
    assert (host.sessions(), host.server_pid()) == (["alpha", "beta"], server)
    assert terminal.finish()[0] == 0


def test_staymux_name_attaches_to_a_session_that_is_already_there(host):
    host.started("alpha")
    host.started("beta")
    terminal = host.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    assert host.sessions() == ["alpha", "beta"]
    assert terminal.finish()[0] == 0


def test_staymux_takes_a_name_that_reads_as_a_tmux_id_for_a_name(host):
    # To tmux "$0" is the first session, whatever it is called, even when another has that name.
    host.started("alpha")
    host.started("beta")
    host.tmux("rename-session", "-t", "=beta", "$0")
    terminal = host.terminal("$0")
    assert terminal.attached() == "$0", terminal.text()
    assert host.run("-k", "$0").returncode == 0
    assert host.sessions() == ["alpha"]


def test_attaching_never_starts_a_server(host):
    # tmux's own attach-session starts one if none answers, here in the login's scope. The hook ends the server at the
    # last moment before staymux attaches.
    host.started("alpha")
    host.tmux("set-hook", "-g", "after-set-option", "kill-server")
    terminal = host.terminal("alpha")
    assert terminal.attached() is None
    status, shown = terminal.finish()
    assert status == 1
    assert shown.splitlines()[-1].startswith("no server running on"), shown
    assert host.sessions() == []


def test_staymux_lists_several_sessions_rather_than_pick_one(host):
    host.started("alpha")
    host.started("beta")
    result = host.run()
    assert (result.returncode, result.stderr) == (0, "")
    assert [line.split(":")[0] for line in result.stdout.splitlines()[:2]] == ["alpha", "beta"]
    assert "staymux NAME" in result.stdout


def test_staymux_name_needs_a_terminal_to_attach_and_creates_nothing_without_one(host):
    result = host.run("alpha")
    assert (result.returncode, result.stdout) == (1, "")
    assert "standard input is not a terminal" in result.stderr
    assert host.sessions() == []


# tmux itself would take alpha:0 for a window of alpha.
@pytest.mark.parametrize("name", ["a.b", "alpha:0", "all", "x" * 65], ids=["dot", "colon", "reserved", "too-long"])
def test_staymux_name_refuses_a_name_it_cannot_create(host, name):
    host.started("alpha")
    result = host.run(name)
    assert (result.returncode, result.stdout) == (2, "")
    assert f"staymux: invalid session name '{name}'" in result.stderr
    assert host.sessions() == ["alpha"]


@pytest.mark.parametrize(
    "args", [["-x"], ["-K", "all"], ["-k"], ["-k", ""], ["-l", "alpha"], ["alpha", "beta"], [""], ["--", "-x"]]
)
def test_staymux_refuses_arguments_it_does_not_know(host, args):
    host.started("alpha")
    result = host.run(*args)
    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("staymux: ")
    assert host.sessions() == ["alpha"]


def test_staymux_finds_its_runtime_directory_whatever_it_inherited(host):
    # After `su`, both variables can name someone else's, and lead systemctl and the panes to the wrong manager.
    inherited = {"XDG_RUNTIME_DIR": "/run/user/0", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/0/bus"}
    terminal = host.terminal("alpha", **inherited)
    assert terminal.attached() == "alpha", terminal.text()
    pane = host.tmux("display-message", "-p", "-t", "=alpha:", "#{pane_pid}").stdout.strip()
    env = dict(entry.split("=", 1) for entry in Path(f"/proc/{pane}/environ").read_text().split("\0") if entry)
    assert env["XDG_RUNTIME_DIR"] == str(RUN)
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={RUN}/bus"
    assert terminal.finish()[0] == 0


@pytest.mark.parametrize("infocmp", [True, False], ids=["infocmp", "no-infocmp"])
def test_staymux_attaches_from_a_terminal_this_host_has_no_entry_for(host, tmp_path, infocmp):
    # A small RHEL install can lack infocmp.
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in (tool for folder in os.environ["PATH"].split(os.pathsep) for tool in Path(folder).glob("*")):
        if (infocmp or tool.name != "infocmp") and not (tools / tool.name).is_symlink():
            (tools / tool.name).symlink_to(tool)
    terminal = host.terminal("alpha", TERM="xterm-unheard-of", PATH=f"{HOST}{os.pathsep}{tools}")
    assert terminal.attached() == "alpha", terminal.text()
    assert terminal.finish()[0] == 0


def test_staymux_reports_a_scope_that_systemd_refuses(host):
    (host.state / "run-fails").touch()
    terminal = host.terminal("alpha")
    assert terminal.attached() is None
    status, shown = terminal.finish()
    assert status == 1
    assert "Failed to start transient scope unit: Access denied\n" in shown, shown
    assert "staymux: could not start session 'alpha'" in shown, shown
    assert host.sessions() == []


def test_staymux_turns_lingering_on_before_it_starts_a_server(host):
    (host.state / "linger").unlink()
    terminal = host.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    status, shown = terminal.finish()
    assert status == 0, shown
    assert "staymux: enabling lingering so that sessions survive logout" in shown
    assert (host.state / "linger").read_text().strip() == str(UID)
    commands = [call[0] for call in host.calls()]
    assert commands.index("busctl") < commands.index("systemd-run")


def test_staymux_waits_for_a_user_manager_that_is_still_starting(host):
    # As after `su` to a user with lingering already on, whose manager has not come up yet.
    (host.state / "starting").touch()
    terminal = host.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    assert terminal.finish()[0] == 0
    assert host.calls("busctl") == []


def test_staymux_does_not_wait_for_a_password_nobody_can_give_for_lingering(host):
    # loginctl would ask through any polkit agent, its own or one already running, even with --no-ask-password.
    (host.state / "linger").unlink()
    (host.state / "policy").write_text("admin\n")
    terminal = host.terminal("alpha")
    assert terminal.attached(timeout=5) is None, "staymux attached"
    status, shown = terminal.finish()
    assert status == 1
    assert "Interactive authentication required" in shown, shown
    assert "staymux: could not enable lingering, so sessions would be killed at logout.\n" in shown, shown
    assert f"Or ask an administrator to run: sudo loginctl enable-linger {UID}\n" in shown, shown
    assert host.sessions() == []


def test_staymux_attaches_to_a_running_session_with_lingering_off(host):
    host.started("alpha")
    (host.state / "linger").unlink()
    (host.state / "policy").write_text("admin\n")
    terminal = host.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    assert terminal.finish()[0] == 0


# --- a shell logged out for being idle -------------------------------------------------------------------------------


@pytest.fixture
def idle(host):
    """A host whose login shell is bash with TMOUT=2, as a site policy sets it, and a ~/.bash_logout that prints."""
    (host.home / ".tmux.conf").write_text("set -g default-shell /bin/bash\n")
    (host.home / ".bash_profile").write_text("PS1='$ '\nTMOUT=2\nshopt -u huponexit\n")
    (host.home / ".bash_logout").write_text("echo goodbye\n")

    def commands(session):
        """What runs in each pane of session, "staymux-idle" standing for one kept after its shell was logged out."""
        listed = host.tmux("list-panes", "-s", "-t", f"={session}", "-F", "#{pane_current_command}").stdout
        return [re.sub(r"^staymux-idle-.*", "staymux-idle", command) for command in listed.split()]

    def text(session):
        return host.tmux("capture-pane", "-p", "-S", "-", "-t", f"={session}:").stdout

    def type_in(session, line):
        host.tmux("send-keys", "-t", f"={session}:", line, "Enter")

    host.commands, host.text, host.type_in = commands, text, type_in
    return host


def test_output_stays_after_idle_logouts_with_a_fresh_shell_below_it_once_reopened(idle):
    terminal = idle.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    idle.type_in("alpha", "seq 101 150")
    for reopened in range(2):
        # With no shell left in the session its client is detached, so the login that ran staymux can time out too.
        assert wait_until(terminal.ended, 15), terminal.text()
        assert idle.commands("alpha") == ["staymux-idle"]
        idle.type_in("alpha", "echo typed while idle")
        terminal = idle.terminal("alpha")
        assert terminal.attached() == "alpha", terminal.text()
        assert wait_until(lambda: idle.commands("alpha") == ["bash"], 5), idle.commands("alpha")
        idle.type_in("alpha", f"echo fresh-$(({reopened} + 1))")
        assert wait_until(lambda n=reopened: f"\nfresh-{n + 1}\n" in idle.text("alpha"), 5), idle.text("alpha")
    shown = idle.text("alpha")
    assert re.findall(r"^(?:1\d\d|fresh-\d)$", shown, re.M) == [*map(str, range(101, 151)), "fresh-1", "fresh-2"]
    assert "typed while idle" not in shown


def test_exit_closes_the_window_even_below_an_idle_logout(idle):
    terminal = idle.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    assert wait_until(terminal.ended, 15), terminal.text()
    terminal = idle.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    idle.type_in("alpha", "exit")
    assert wait_until(lambda: idle.sessions() == [], 5), idle.text("alpha")


def test_only_the_idle_panes_get_a_fresh_shell(idle):
    terminal = idle.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    idle.type_in("alpha", "sleep 3600")
    idle.tmux("split-window", "-t", "=alpha:")
    idle.tmux("new-window", "-t", "=alpha:")
    held = ["sleep", "staymux-idle", "staymux-idle"]
    assert wait_until(lambda: idle.commands("alpha") == held, 15), idle.commands("alpha")
    assert terminal.session() == "alpha"  # the running job keeps its client
    other = idle.terminal("alpha")
    assert other.attached() == "alpha", other.text()
    assert wait_until(lambda: idle.commands("alpha") == ["sleep", "bash", "bash"], 5), idle.commands("alpha")


def test_exit_in_the_last_shell_detaches_from_a_session_with_only_idle_panes_left(idle):
    terminal = idle.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    idle.type_in("alpha", "sleep 3600")
    idle.tmux("new-window", "-d", "-t", "=alpha:")
    assert wait_until(lambda: idle.commands("alpha") == ["sleep", "staymux-idle"], 15), idle.commands("alpha")
    assert terminal.session() == "alpha"
    idle.tmux("send-keys", "-t", "=alpha:", "C-c", "exit", "Enter")
    assert wait_until(terminal.ended, 5), terminal.text()
    assert idle.commands("alpha") == ["staymux-idle"]


def test_a_pane_that_two_terminals_reopen_at_once_still_waits_after_its_next_idle_logout(idle):
    idle.started("alpha")
    for _ in range(3):
        assert wait_until(lambda: idle.commands("alpha") == ["staymux-idle"], 15), idle.commands("alpha")
        terminals = [idle.terminal("alpha") for _ in range(2)]
        assert [terminal.attached() for terminal in terminals] == ["alpha"] * 2
        assert wait_until(lambda: all(terminal.ended() for terminal in terminals), 15), idle.commands("alpha")
        time.sleep(0.5)
        assert idle.commands("alpha") == ["staymux-idle"]


def test_an_idle_logout_keeps_the_output_of_the_user_s_own_default_command(idle):
    # Its variables too: some versions of tmux print an option's $NAME as \$NAME, which a shell doesn't expand.
    with (idle.home / ".tmux.conf").open("a") as conf:
        conf.write(r"""set -g default-command 'a=own _b=com; echo "$a ${_b}mand \$a"; exec bash --login'""" + "\n")
    terminal = idle.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    assert wait_until(terminal.ended, 15), terminal.text()
    idle.started("alpha")
    assert wait_until(lambda: idle.text("alpha").count("own command $a\n") == 2, 5), idle.text("alpha")


def test_shells_keep_the_user_s_own_variables(idle):
    # staymux is the parent of each shell, so its own variables would replace the user's exported ones of that name.
    names = ["SOCK", "VERSION", "SLICE", "SELF", "PANE_COMMAND", "command", "pid", "status", "channel"]
    with (idle.home / ".tmux.conf").open("a") as conf:
        conf.writelines(f"set-environment -g {name} mine\n" for name in names)
        conf.write("set -g default-command 'env >> ~/environment; exec bash --login'\n")
    terminal = idle.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    assert wait_until(terminal.ended, 15), terminal.text()
    idle.started("alpha")  # the shell that replaces an idle one gets them too

    def kept():
        return re.findall(r"^(\w+)=mine$", (idle.home / "environment").read_text(), re.M)

    assert wait_until(lambda: sorted(kept()) == sorted(names * 2), 5), kept()


def test_new_windows_get_a_plain_shell_after_staymux_ran_from_two_paths(idle, tmp_path):
    # Each path makes a pane command of its own, which the other must not take for the user's default-command.
    copy = tmp_path / "the user's copy"
    shutil.copy(STAYMUX, copy)
    idle.started("alpha")
    terminal = Terminal(idle, [str(copy), "alpha"], idle.env())
    idle.terminals.append(terminal)
    assert terminal.attached() == "alpha", terminal.text()
    idle.tmux("new-window", "-t", "=alpha:")
    idle.type_in("alpha", "echo $0 depth-$(pgrep -s 0 -cf pane-shell)")
    assert wait_until(lambda: "\n-bash depth-1\n" in idle.text("alpha"), 5), idle.text("alpha")

    copy.unlink()  # new windows then get a shell without staymux behind it
    idle.tmux("new-window", "-t", "=alpha:")
    idle.type_in("alpha", "echo $- depth-$(pgrep -s 0 -cf pane-shell)")
    assert wait_until(lambda: re.search(r"\n\w*i\w* depth-0\n", idle.text("alpha")), 5), idle.text("alpha")


def test_killing_a_session_hangs_up_the_jobs_of_its_shell(idle):
    # At its prompt a shell can see its terminal go before any hangup reaches it, and end without telling its jobs. Not
    # every time, so give it several windows to happen in.
    (idle.home / ".bash_profile").write_text("")
    idle.started("alpha")
    for _ in range(8):
        idle.tmux("new-window", "-t", "=alpha:")
        idle.type_in("alpha", "sleep 3600 & echo $! >>~/pids")
    pids = idle.home / "pids"
    assert wait_until(lambda: pids.exists() and len(pids.read_text().split()) == 8, 10), idle.text("alpha")
    jobs = {int(pid) for pid in pids.read_text().split()}
    assert idle.run("-k", "alpha").returncode == 0
    assert wait_until(lambda: not jobs & set(started_by(idle.state)), 5), "a job still runs"


# --- staymux -l, -h and -V -------------------------------------------------------------------------------------------


def test_staymux_l_says_when_no_session_runs(host):
    result = host.run("-l")
    assert (result.returncode, result.stdout, result.stderr) == (
        0,
        "No staymux sessions are running. Start one with: staymux [NAME]\n",
        "",
    )


def test_staymux_l_prints_tmux_s_own_list(host):
    host.started("alpha")
    host.started("beta")
    result = host.run("-l")
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == host.tmux("list-sessions").stdout
    assert [line.split(":")[0] for line in result.stdout.splitlines()] == ["alpha", "beta"]


def test_staymux_l_shows_what_tmux_says_when_it_cannot_list(host):
    # Sessions may well run then: after a tmux upgrade, say, a new client can't talk to the old server.
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(SOCK))
        server.listen()
        threading.Thread(target=lambda: server.accept()[0].close(), daemon=True).start()
        result = host.run("-l")
    assert (result.returncode, result.stdout) == (1, "")
    assert re.match("staymux: .*server", result.stderr), result.stderr


@pytest.mark.parametrize("option", ["-h", "--help"])
def test_staymux_shows_its_help(host, option):
    result = host.run(option)
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout.startswith("Usage: staymux ")


@pytest.mark.parametrize("option", ["-V", "--version"])
def test_staymux_shows_its_version(host, option):
    result = host.run(option)
    assert (result.returncode, result.stderr) == (0, "")
    assert re.fullmatch(r"staymux \d+\.\d+\.\d+\n", result.stdout)


# --- staymux -k ------------------------------------------------------------------------------------------------------


def test_staymux_k_kills_one_session_and_leaves_the_others(host):
    host.started("alpha")
    host.started("beta")
    result = host.run("-k", "alpha")
    assert (result.returncode, result.stdout, result.stderr) == (0, "Killed session 'alpha'.\n", "")
    assert host.sessions() == ["beta"]


@pytest.mark.parametrize("name", ["alph", "alpha:0"])  # tmux would match a prefix, and a window
def test_staymux_k_names_a_session_that_is_not_there(host, name):
    host.started("alpha")
    result = host.run("-k", name)
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == f"staymux: no session named '{name}'.\n  See the running sessions with: staymux -l\n"
    assert host.sessions() == ["alpha"]


def test_staymux_k_matches_whole_names_in_a_locale_that_cannot_show_them(host):
    # There tmux would print "_" for each letter the locale lacks, and "caf_" would name this session.
    host.started("alpha")
    host.tmux("-u", "rename-session", "-t", "=alpha", "café")
    assert host.run("-k", "caf_", LC_ALL="C").returncode == 1
    assert host.run("-k", "café", LC_ALL="C").returncode == 0
    assert host.sessions() == []


def test_staymux_k_all_stops_the_slice(host):
    host.started("alpha")
    host.started("beta")
    result = host.run("-k", "all")
    assert (result.returncode, result.stdout, result.stderr) == (0, "Stopped all staymux sessions.\n", "")
    assert host.calls("systemctl")[-1] == ["--user", "stop", "staymux.slice"]


def test_staymux_k_all_works_when_no_server_runs(host):
    result = host.run("-k", "all")
    assert (result.returncode, result.stderr) == (0, "")
    assert host.calls("systemctl") == [["--user", "stop", "staymux.slice"]]


def test_staymux_k_all_works_without_a_user_manager(host):
    # No login and no lingering: the runtime directory is gone, and so is anything that ran.
    shutil.rmtree(RUN)
    result = host.run("-k", "all")
    assert (result.returncode, result.stderr) == (0, "")
    assert host.calls("systemctl") == []


@pytest.mark.parametrize("inside", [False, True], ids=["outside", "inside"])
def test_staymux_k_all_needs_no_answer_from_tmux(host, inside):
    host.started("alpha")
    server = host.server_pid()
    os.kill(server, signal.SIGSTOP)
    result = host.run("-k", "all", TMUX=f"{SOCK},{server},0" if inside else None)
    assert (result.returncode, result.stderr) == (0, "")
    assert host.calls("systemctl")[-1] == ["--user", "stop", "staymux.slice"]


def test_staymux_k_all_in_a_pane_stops_the_slice(host):
    terminal = host.terminal("alpha")
    assert terminal.attached() == "alpha", terminal.text()
    _, _, errors = host.in_pane("alpha", "-k", "all", ends_server=True)
    assert errors == ""
    assert host.calls("systemctl")[-1] == ["--user", "stop", "staymux.slice"]
