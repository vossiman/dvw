"""App entry point: wires client, screens, and shared action plumbing.

Action methods live on the app (not the screen) because the context menu
and the main screen both invoke them.
"""

from __future__ import annotations

import os
import re

from textual.app import App

from . import actions
from .client import CatalogClient, Workspace
from .palette import PALETTES, build_theme, palette_for
from .screens.confirm import ConfirmScreen
from .screens.doctor import DoctorScreen
from .screens.main import MainScreen
from .screens.menu import MenuScreen
from .screens.orphans import OrphansScreen
from .screens.wizard import WizardResult, WizardScreen
from .settings import load_settings


class DvwApp(App):
    """dvw workspace control center."""

    CSS_PATH = "theme.tcss"
    TITLE = "dvw"
    SCREENS = {"doctor": DoctorScreen, "orphans": OrphansScreen}

    def __init__(self, client: object | None = None) -> None:
        super().__init__()
        self.client = client or CatalogClient()
        # Registered (not get_css_variables()-overridden) so Textual
        # regenerates the derived variables ($accent-muted, $text-accent,
        # ...) from our roles instead of leaving them on its default hue.
        # Done in __init__, before the first compose/paint, so the app
        # never renders a frame in Textual's built-in theme.
        #
        # The theme name is derived from the resolved palette name (not a
        # fixed "dvw-tokyo") so a second registered palette gets its own
        # theme identity instead of colliding with the first one under the
        # same name. Resolve the name against PALETTES ourselves (rather
        # than trusting the settings file) so an unknown/invalid name falls
        # back to "tokyo" for both the palette dict and the theme name in
        # one step — settings must never prevent the TUI starting.
        palette_name = load_settings().get("palette")
        if not isinstance(palette_name, str) or palette_name not in PALETTES:
            palette_name = "tokyo"
        self._resolved_palette = palette_for(palette_name)
        theme = build_theme(
            name=f"dvw-{palette_name}", palette=self._resolved_palette)
        self.register_theme(theme)
        self.theme = theme.name

    def get_default_screen(self) -> MainScreen:
        # MainScreen is the base of the screen stack (Textual >= 1.x queries
        # the default screen from App.query_*, so pushing in on_mount would
        # leave a blank default screen underneath). Threaded the same
        # resolved palette through so the splash overlay it mounts follows
        # the configured palette too, not just the CSS/theme half of the UI.
        return MainScreen(palette=self._resolved_palette)

    def on_mount(self) -> None:
        # `dvw new` (bare, TUI available) lands directly in the wizard.
        if os.environ.get("DVW_TUI_START") == "new":
            self.do_new()

    async def on_unmount(self) -> None:
        await self.client.aclose()

    # ---- execution helpers --------------------------------------------------

    def _run_suspended(self, argv: list[str], pause_on_fail: bool = True) -> int:
        """Hand the real terminal to an interactive bash dvw command (confirm
        prompts, progress output, ssh sessions). On failure, hold the
        terminal so the user can read the error before the alt screen
        swallows it.

        Returns the subprocess exit code (127 = OSError, 130 = Ctrl-C).

        IMPORTANT: no exception must escape the suspend() context manager —
        an unhandled exception would leave the terminal unresumed and the TUI
        in a broken state.
        """
        with self.suspend():
            try:
                rc = actions.run_interactive(argv)
            except KeyboardInterrupt:
                # Ctrl-C during the subprocess — treat as SIGINT exit code 130.
                # Do NOT re-raise; fall through so suspend() exits cleanly and
                # the TUI resumes with the terminal in a consistent state.
                rc = 130
            except OSError as exc:
                # e.g. DVW_BIN missing — don't let the TUI crash mid-suspend.
                print(f"\n[dvw tui] failed to run `{' '.join(argv)}`: {exc}")
                rc = 127
            if rc != 0 and pause_on_fail:
                try:
                    input(f"\n[dvw tui] `{' '.join(argv)}` exited {rc} — "
                          "press enter to return ")
                except KeyboardInterrupt:
                    # Ctrl-C during the pause prompt — just continue back to TUI.
                    pass
        self._refresh_main()
        return rc

    def _refresh_main(self) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, MainScreen):
                screen.refresh_data()

    # ---- actions ------------------------------------------------------------

    def do_connect(self, workspace: Workspace | None, mode: str) -> None:
        """Connect immediately in the given mode (ssh / cursor / both).

        Enter and double-click always pass mode=\"ssh\". Cursor and both are
        only offered via the context menu (or CLI flags).
        """
        if workspace is None:
            return
        argv = actions.connect(workspace.id, mode)
        if actions.connect_mode(mode) == "background":
            actions.run_background(argv)
            self.notify(f"connecting {workspace.id} (cursor)…", title="dvw")
        else:
            self._run_suspended(argv)

    def do_attach(self, workspace_id: str | None, window_id: str | None) -> None:
        """Attach to a specific tmux window via the bash ssh path. Window ids
        come from the catalog; re-validate before argv (defense in depth —
        _dvw_ssh_session validates again)."""
        if not workspace_id or not window_id:
            return
        if not re.fullmatch(r"@[0-9]+", window_id):
            self.notify(f"bad window id from catalog: {window_id!r}",
                        title="dvw", severity="error")
            return
        self._run_suspended(actions.connect(workspace_id, "ssh",
                                            window=window_id))

    def do_simple_action(self, name: str, workspace: Workspace | None) -> None:
        if workspace is None:
            return
        builder = {"stop": actions.stop, "start": actions.start}[name]
        rc = self._run_suspended(builder(workspace.id))
        if rc == 0:
            self.notify(f"{name}: {workspace.id}", title="dvw")
        else:
            self.notify(
                f"{name} {workspace.id} failed (rc={rc}) — see output",
                title="dvw",
                severity="error",
            )

    def do_confirmed_action(self, name: str, workspace: Workspace | None) -> None:
        if workspace is None:
            return
        prompts = {
            "rebuild": (f"Rebuild {workspace.id}? The container is recreated "
                        "from the current devcontainer config.", False),
            "remove": (f"Remove {workspace.id}? This deletes the workspace "
                       "container.", True),
        }
        builders = {"rebuild": actions.rebuild, "remove": actions.remove}
        message, danger = prompts[name]
        if name == "remove" and workspace.always_on:
            message += " Its always-on setting is dropped with it."

        def on_result(confirmed: bool | None) -> None:
            if confirmed:
                self._run_suspended(builders[name](workspace.id))

        self.push_screen(ConfirmScreen(message, danger=danger), on_result)

    def do_always_on(self, workspace: Workspace | None) -> None:
        if workspace is None:
            return
        if workspace.always_on is None:
            self.notify("the catalog does not report always-on", title="dvw",
                        severity="error")
            return
        turn_on = not workspace.always_on
        message = (f"Set always-on for {workspace.id}? It prevents new automatic "
                   "stops; a stop already sent may still finish." if turn_on else
                   f"Clear always-on for {workspace.id}? It can then be stopped "
                   "when idle.")

        def on_result(confirmed: bool | None) -> None:
            if confirmed:
                self._run_suspended(actions.always_on(workspace.id, turn_on))

        self.push_screen(ConfirmScreen(message), on_result)

    def do_new(self) -> None:
        def on_result(result: WizardResult | None) -> None:
            if result is None:
                return
            self._run_suspended(actions.new_create(
                result.repo, result.branch, result.name,
                init_empty=result.init_empty,
                seed_devcontainer=result.seed_devcontainer))

        self.push_screen(WizardScreen(), on_result)

    def do_pin_rebuild(self, workspace: Workspace | None) -> None:
        if workspace is None:
            return
        # Suspend, not confirm: the bash side runs its own interactive merge
        # gate and prints every step; a second confirm here would just nag.
        self._run_suspended(actions.pin_rebuild(workspace.id))

    def do_remove_orphan(self, host: str, container_name: str) -> None:
        """Guarded orphan removal — suspended so the user sees exactly
        what runs on the provider."""
        self._run_suspended(["ssh", host, "docker", "rm", "-f", container_name])

    def open_context_menu(self) -> None:
        main = self.screen
        if not isinstance(main, MainScreen):
            return
        workspace = main.focused_workspace()

        def on_result(action: str | None) -> None:
            if action is None:
                return
            if action in ("ssh", "cursor", "both"):
                self.do_connect(workspace, action)
            elif action in ("stop", "start"):
                self.do_simple_action(action, workspace)
            elif action in ("rebuild", "remove"):
                self.do_confirmed_action(action, workspace)
            elif action == "pin-rebuild":
                self.do_pin_rebuild(workspace)
            elif action == "always-on":
                self.do_always_on(workspace)
            elif action == "new":
                self.do_new()
            elif action in ("doctor", "orphans"):
                self.push_screen(action)

        self.push_screen(
            MenuScreen(workspace.id if workspace else None), on_result)


def _ensure_truecolor() -> None:
    """Default COLORTERM to truecolor so Rich doesn't downgrade the UI.

    Rich picks the colour depth from COLORTERM first and only then guesses
    from TERM's suffix — anything that isn't literally `-256color` (e.g.
    `xterm-kitty`, `screen`) lands on the 16-colour ANSI palette, which
    renders the tokyo theme as a DOS-era UI. COLORTERM is exactly the
    variable the launch chain loses: ssh doesn't forward it and tmux never
    sets it, so the bastion runs colour-blind while the same terminal
    shows truecolor locally. Every terminal dvw is used from speaks
    truecolor and the bastion tmux already forwards RGB
    (tmux/tmux-local.conf); DVW_TUI_NO_TRUECOLOR=1 opts out for a
    genuinely 16-colour terminal. Must run before DvwApp() — the app's
    Rich console reads COLORTERM at construction time.
    """
    if os.environ.get("DVW_TUI_NO_TRUECOLOR") == "1":
        return
    os.environ.setdefault("COLORTERM", "truecolor")


def main() -> None:
    _ensure_truecolor()
    DvwApp().run()


if __name__ == "__main__":
    main()
