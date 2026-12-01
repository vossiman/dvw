"""App-level action plumbing. Subprocess layers are monkeypatched —
we assert the right argv/mode is chosen, not that devpod runs."""

import contextlib

import pytest
from textual.widgets import OptionList

from dvw_tui import actions
from dvw_tui.app import DvwApp
from dvw_tui.screens.confirm import ConfirmScreen
from dvw_tui.screens.main import WorkspaceTree
from dvw_tui.screens.menu import MENU_ITEMS, MenuScreen


async def test_enter_sshs_immediately(fake_client, monkeypatch):
    """Enter skips any chooser and suspends with --ssh."""
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert calls["suspended"] == ["dvw", "alpha", "--ssh"]


async def test_double_click_sshs(fake_client, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    app = DvwApp(client=fake_client)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        # offset (8, 0): first tree line, past the expand arrow so the
        # click lands on the label rather than toggling the folder.
        await pilot.click(WorkspaceTree, offset=(8, 0), times=2)
        await pilot.pause()
        assert calls["suspended"] == ["dvw", "alpha", "--ssh"]


async def test_double_click_on_window_row_attaches_that_window(fake_client, monkeypatch):
    """Double-click on a child (window) row attaches that window, mirroring
    the enter-on-window-row route — not the workspace-node ssh route."""
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    app = DvwApp(client=fake_client)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        # offset (10, 1): alpha auto-expands with its windows, so line 1 is
        # its first child row (window @1, "claude").
        await pilot.click(WorkspaceTree, offset=(10, 1), times=2)
        await pilot.pause()
        assert calls["suspended"] == ["dvw", "alpha", "--ssh", "--window", "@1"]


async def test_single_click_does_not_ssh(fake_client, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    app = DvwApp(client=fake_client)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.click(WorkspaceTree, offset=(8, 0), times=1)
        await pilot.pause()
        assert "suspended" not in calls


async def test_menu_cursor_runs_background(fake_client, monkeypatch):
    calls = {}
    monkeypatch.setattr(actions, "run_background", lambda argv: calls.setdefault("bg", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("x")
        await pilot.pause()
        assert isinstance(app.screen, MenuScreen)
        option_list = app.screen.query_one("#menu-list", OptionList)
        # ssh (0) -> cursor (1)
        option_list.highlighted = 1
        await pilot.press("enter")
        await pilot.pause()
        assert calls["bg"] == ["dvw", "alpha", "--cursor"]


async def test_menu_both_suspends(fake_client, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("x")
        await pilot.pause()
        option_list = app.screen.query_one("#menu-list", OptionList)
        option_list.highlighted = 2  # both
        await pilot.press("enter")
        await pilot.pause()
        assert calls["suspended"] == ["dvw", "alpha", "--both"]


async def test_stop_runs_suspended(fake_client, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert calls["suspended"] == ["dvw", "stop", "alpha"]


async def test_rebuild_asks_confirmation_then_runs(fake_client, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("y")
        await pilot.pause()
        assert calls["suspended"] == ["dvw", "rebuild", "alpha"]


async def test_confirm_dismissed_with_n_does_nothing(fake_client, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("X")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("n")
        await pilot.pause()
        assert "suspended" not in calls


async def _choose_always_on(pilot):
    await pilot.press("x")
    await pilot.pause()
    index = [a for a, _ in MENU_ITEMS].index("always-on")
    for _ in range(index):
        await pilot.press("down")
    await pilot.press("enter")
    await pilot.pause()


@pytest.mark.parametrize("current, word, argv", [
    (False, "Set always-on", ["dvw", "always-on", "alpha", "on"]),
    (True, "Clear always-on", ["dvw", "always-on", "alpha", "off"]),
])
async def test_menu_sets_or_clears_always_on_after_confirming(
        fake_client, monkeypatch, current, word, argv):
    calls = {}
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True:
            calls.setdefault("suspended", argv))
    monkeypatch.setenv("DVW_BIN", "dvw")
    fake_client._workspaces[0].always_on = current
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await _choose_always_on(pilot)
        assert isinstance(app.screen, ConfirmScreen)
        assert word in app.screen._message and "never" not in app.screen._message
        assert ("already sent" in app.screen._message) is (not current)
        assert "suspended" not in calls
        await pilot.press("y")
        await pilot.pause()
        assert calls["suspended"] == argv


async def test_always_on_is_not_toggled_blind(fake_client):
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await _choose_always_on(pilot)
        assert not isinstance(app.screen, ConfirmScreen)


@pytest.mark.parametrize("current", [True, False, None])
async def test_remove_warns_when_always_on_would_be_dropped(fake_client, current):
    fake_client._workspaces[0].always_on = current
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("X")
        await pilot.pause()
        assert ("always-on" in app.screen._message) is (current is True)


# ---------------------------------------------------------------------------
# do_attach: window-targeted ssh connect with id validation
# ---------------------------------------------------------------------------

def test_do_attach_runs_suspended_with_window(fake_client, monkeypatch):
    monkeypatch.setenv("DVW_BIN", "dvw")
    calls = []
    app = DvwApp(client=fake_client)
    app._run_suspended = lambda argv, **kw: calls.append(argv) or 0
    app.do_attach("alpha", "@7")
    assert calls == [[actions.dvw_bin(), "alpha", "--ssh", "--window", "@7"]]


def test_do_attach_rejects_malformed_window_id(fake_client):
    calls = []
    app = DvwApp(client=fake_client)
    app._run_suspended = lambda argv, **kw: calls.append(argv) or 0
    app.do_attach("alpha", "; rm -rf /")
    app.do_attach("alpha", None)
    app.do_attach(None, "@7")
    assert calls == []


# ---------------------------------------------------------------------------
# _run_suspended: rc passthrough and Ctrl-C safety
# ---------------------------------------------------------------------------

def _make_app_with_noop_suspend(fake_client, monkeypatch):
    """Return a DvwApp with suspend() patched to a no-op and _refresh_main
    patched to a no-op so _run_suspended can be called directly (outside a
    Textual pilot context where self.suspend() raises SuspendNotSupported)."""
    monkeypatch.setattr(DvwApp, "suspend", lambda self: contextlib.nullcontext())
    monkeypatch.setattr(DvwApp, "_refresh_main", lambda self: None)
    return DvwApp(client=fake_client)


def test_run_suspended_returns_rc(fake_client, monkeypatch):
    """_run_suspended must propagate the subprocess exit code to the caller."""
    monkeypatch.setattr(actions, "run_interactive", lambda argv: 3)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    app = _make_app_with_noop_suspend(fake_client, monkeypatch)
    rc = app._run_suspended(["dvw", "stop", "alpha"])
    assert rc == 3


def test_run_suspended_keyboard_interrupt_returns_130(fake_client, monkeypatch):
    """KeyboardInterrupt during the subprocess must be caught and returned as
    rc=130 — no exception must escape _run_suspended."""
    def raise_sigint(argv):
        raise KeyboardInterrupt

    monkeypatch.setattr(actions, "run_interactive", raise_sigint)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    app = _make_app_with_noop_suspend(fake_client, monkeypatch)
    rc = app._run_suspended(["dvw", "stop", "alpha"])
    assert rc == 130


# ---------------------------------------------------------------------------
# do_simple_action: rc-aware toast
# ---------------------------------------------------------------------------

async def test_simple_action_success_toast(fake_client, monkeypatch):
    """On rc=0 do_simple_action sends a plain (non-error) notify."""
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True: 0)
    monkeypatch.setenv("DVW_BIN", "dvw")

    notify_calls = []
    monkeypatch.setattr(
        DvwApp, "notify",
        lambda self, message, title="", severity="information", **kw:
            notify_calls.append({"message": message, "severity": severity}))

    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("s")   # stop on alpha (first row focused by default)
        await pilot.pause()

    success = [c for c in notify_calls if "failed" not in c["message"]]
    assert success, "expected a success notify"
    assert success[-1]["severity"] == "information"
    assert "alpha" in success[-1]["message"]


async def test_simple_action_failure_toast(fake_client, monkeypatch):
    """On non-zero rc do_simple_action sends an error-severity notify."""
    monkeypatch.setattr(
        DvwApp, "_run_suspended", lambda self, argv, pause_on_fail=True: 5)
    monkeypatch.setenv("DVW_BIN", "dvw")

    notify_calls = []
    monkeypatch.setattr(
        DvwApp, "notify",
        lambda self, message, title="", severity="information", **kw:
            notify_calls.append({"message": message, "severity": severity}))

    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()

    error = [c for c in notify_calls if c["severity"] == "error"]
    assert error, "expected an error-severity notify"
    assert "failed" in error[-1]["message"]
    assert "rc=5" in error[-1]["message"]


# ---------------------------------------------------------------------------
# do_new: wires WizardScreen to the flag-form `dvw new` build
# ---------------------------------------------------------------------------

async def test_wizard_result_runs_flag_form_new(fake_client, fake_new_cli, monkeypatch):
    app = DvwApp(client=fake_client)
    runs = []
    monkeypatch.setattr(app, "_run_suspended", lambda argv, **kw: runs.append(argv) or 0)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("n")            # main-screen binding -> do_new
        await pilot.pause()
        await pilot.press("down")         # past "+ enter new…"
        await pilot.press("enter")        # repo
        await pilot.pause(0.2)
        await pilot.press("enter")        # branch
        await pilot.pause(0.2)
        await pilot.press("enter")        # name
        await pilot.pause()
        await pilot.press("y")            # summary
        await pilot.pause()
    assert runs == [["dvw", "new", "--repo", "git@github.com:vossiman/alpha.git",
                     "--branch", "main", "--name", "alpha-main", "--yes"]]


async def test_wizard_abort_runs_nothing(fake_client, fake_new_cli, monkeypatch):
    app = DvwApp(client=fake_client)
    runs = []
    monkeypatch.setattr(app, "_run_suspended", lambda argv, **kw: runs.append(argv) or 0)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("n")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
    assert runs == []


async def test_dvw_tui_start_new_opens_wizard(fake_client, fake_new_cli, monkeypatch):
    monkeypatch.setenv("DVW_TUI_START", "new")
    app = DvwApp(client=fake_client)
    async with app.run_test() as pilot:
        await pilot.pause()
        from dvw_tui.screens.wizard import WizardScreen
        assert isinstance(app.screen, WizardScreen)
