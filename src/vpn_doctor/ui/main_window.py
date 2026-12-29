"""GTK4/libadwaita main window.

The module imports GTK lazily inside `run_ui()` so CLI tests and non-GNOME
environments can import vpn_doctor without requiring PyGObject at import time.

Layout: one tab per available connection (several VPNs can run at once), a
"+" menu to create or reload connections, a banner for conflicts between them,
and a main menu (☰).

Threading rule: backend callbacks (log lines) arrive on reader threads and
blocking work (diagnostics, disconnect, conflict checks) runs on worker
threads. Every widget update goes back to the GTK main loop through
`GLib.idle_add`.

Skins: widgets carry `vd-*` CSS classes documented in
docs/development/THEMES.md. A skin is a CSS file applied at user priority.
"""

from __future__ import annotations

import logging
import os
import threading
import time

from vpn_doctor import __version__
from vpn_doctor.backend.errors import BackendError
from vpn_doctor.core.controller import ApplicationController
from vpn_doctor.i18n import N_, _, ngettext
from vpn_doctor.models.status import VPNConnectionState
from vpn_doctor.services.theme_service import BUILTIN_ASSET_DIR
from vpn_doctor.ui.tray import MenuItem, TrayIcon
from vpn_doctor.ui.view_models import (
    ConnectionStatusViewModel,
    ConnectionTimer,
    boot_lines,
    editor_environment,
    tab_changes,
)

LOGGER = logging.getLogger(__name__)

STATUS_REFRESH_MS = 500
CONFLICT_REFRESH_MS = 5000
STATE_CSS_CLASSES = ("vd-success", "vd-warning", "vd-error", "vd-neutral")
DEFAULT_TITLE = "VPN Doctor"
DEFAULT_TAGLINE = N_("Diagnose. Connect. Protect.")
APP_ID = "io.github.vpndoctor.VPNDoctor"
# Directly in its folder: trays look it up in an isolated icon theme, where a
# hicolor tree without index.theme is ignored.
TRAY_ICON_DIR = BUILTIN_ASSET_DIR / "tray"
TRAY_ICON = "vpn-doctor-symbolic"
# Status refreshes skipped while the window is hidden: one every 5 seconds is enough.
HIDDEN_REFRESH_DIVIDER = 10
BOOT_LINE_MS = 220
BOOT_HOLD_MS = 500
# States that end in CONNECTED when the user (or autoconnect) starts a tunnel.
JUST_CONNECTING = {
    VPNConnectionState.CONNECTING,
    VPNConnectionState.AUTHENTICATING,
    VPNConnectionState.DISCONNECTED,
    VPNConnectionState.FAILED,
}

# Colored dot before a tab title (assets/status/*.svg); none when disconnected.
TAB_INDICATORS = {
    VPNConnectionState.CONNECTED: "connected",
    VPNConnectionState.CONNECTING: "connecting",
    VPNConnectionState.AUTHENTICATING: "connecting",
    VPNConnectionState.DISCONNECTING: "connecting",
    VPNConnectionState.FAILED: "failed",
}


def run_in_background(work, on_done) -> None:
    """Run blocking work off the main loop, then call on_done(result) on it."""
    from gi.repository import GLib  # type: ignore

    def worker() -> None:
        try:
            result = work()
        except Exception as exc:  # reported to the user in the log view
            LOGGER.exception("Background UI task failed")
            result = exc

        def finish() -> bool:
            on_done(result)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(finish)

    threading.Thread(target=worker, daemon=True).start()


def run_ui() -> int:
    """Launch the GTK UI."""
    try:
        import gi  # type: ignore
    except ImportError:
        print("GTK dependencies are not installed. Install python3-gobject, gtk4 and libadwaita.")
        return 1

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, Gio, GLib, Gtk, Pango  # type: ignore

    controller = ApplicationController()

    def label(text: str, *css_classes: str, xalign: float = 0.0) -> Gtk.Label:
        widget = Gtk.Label(label=text, xalign=xalign)
        for css_class in css_classes:
            widget.add_css_class(css_class)
        return widget

    def card(*css_classes: str) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.add_css_class("card")
        box.add_css_class("vd-card")
        for css_class in css_classes:
            box.add_css_class(css_class)
        return box

    def secret_dialog(parent, heading, body, accept, on_answer, can_remember=False) -> None:
        """Ask for a secret; on_answer(value, remember) gets None on cancel."""
        entry = Gtk.PasswordEntry()
        entry.set_show_peek_icon(True)
        entry.set_property("activates-default", True)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        content.append(entry)
        remember = Gtk.CheckButton(label=_("Remember in the keyring"))
        if can_remember:
            content.append(remember)

        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.set_extra_child(content)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("accept", accept)
        dialog.set_response_appearance("accept", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("accept")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response: str) -> None:
            answer = entry.get_text()
            entry.set_text("")
            if response == "accept":
                on_answer(answer, remember.get_active())
            else:
                on_answer(None, False)

        dialog.connect("response", on_response)
        dialog.present(parent)

    class ConnectionPanel(Gtk.Box):
        """Status, details, actions and log of one connection."""

        def __init__(self, window, profile) -> None:
            super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            self.window = window
            self.profile = profile
            self.timer = ConnectionTimer()
            self.busy = False
            self.asked_prompt: str | None = None
            self.state = VPNConnectionState.DISCONNECTED
            # The first refresh only reads the state: a tunnel already up at
            # startup is not "just connected".
            self.refreshed = False

            panels = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16, homogeneous=True)
            panels.append(self.build_status_card())
            panels.append(self.build_connection_card())
            self.append(panels)
            self.append(self.build_log_card())
            self.refresh()

        # -- layout -------------------------------------------------------------

        def build_status_card(self) -> Gtk.Box:
            self.status_card = card("vd-status-card")

            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            section = label(_("■ STATUS"), "vd-section-title")
            section.set_hexpand(True)
            self.pill_label = label("", "vd-pill", xalign=0.5)
            self.pill_label.set_valign(Gtk.Align.CENTER)
            top.append(section)
            top.append(self.pill_label)

            middle = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.status_label = label(_("Disconnected"), "vd-state")
            self.status_label.set_hexpand(True)
            self.timer_label = label("--:--:--", "vd-timer", "numeric", xalign=1.0)
            middle.append(self.status_label)
            middle.append(self.timer_label)

            self.subtitle_label = label("", "vd-subtitle")
            self.subtitle_label.set_wrap(True)

            self.status_card.append(top)
            self.status_card.append(middle)
            self.status_card.append(self.subtitle_label)
            return self.status_card

        def build_connection_card(self) -> Gtk.Box:
            box = card("vd-connection-card")
            box.append(label(_("■ CONNECTION"), "vd-section-title"))
            name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            name = label(self.profile.name, "vd-connection-name")
            name.set_hexpand(True)
            name_row.append(name)
            if self.profile.nm_uuid is not None:
                edit = Gtk.Button(label=_("Settings…"))
                edit.add_css_class("flat")
                edit.add_css_class("vd-edit-button")
                edit.set_tooltip_text(_("Edit this connection in NetworkManager"))
                edit.connect("clicked", lambda _button: self.window.open_connection_editor(self.profile))
                name_row.append(edit)
            box.append(name_row)

            profile = self.profile
            gateway = f"{profile.host}:{profile.port}" if profile.port else profile.host
            details = (
                (_("TYPE"), profile.vpn_type or profile.backend),
                (_("GATEWAY"), gateway or "—"),
                (_("MANAGED BY"), "NetworkManager" if profile.nm_uuid else "VPN Doctor"),
            )
            meta = Gtk.Grid(column_spacing=16, row_spacing=4)
            for row, (key, value) in enumerate(details):
                meta.attach(label(key, "vd-meta-key"), 0, row, 1, 1)
                value_label = label(value, "vd-meta-value")
                value_label.set_ellipsize(Pango.EllipsizeMode.END)
                value_label.set_hexpand(True)
                meta.attach(value_label, 1, row, 1, 1)
            box.append(meta)

            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, homogeneous=True)
            self.connect_button = Gtk.Button(label=_("Connect"))
            self.connect_button.add_css_class("suggested-action")
            self.connect_button.add_css_class("vd-primary")
            self.connect_button.connect("clicked", self.on_connect_clicked)

            self.disconnect_button = Gtk.Button(label=_("Disconnect"))
            self.disconnect_button.add_css_class("vd-danger")
            self.disconnect_button.connect("clicked", self.on_disconnect_clicked)

            self.diagnose_button = Gtk.Button(label=_("Diagnose"))
            self.diagnose_button.add_css_class("vd-secondary")
            self.diagnose_button.connect("clicked", self.on_diagnose_clicked)

            for button in (self.connect_button, self.disconnect_button, self.diagnose_button):
                buttons.append(button)
            box.append(buttons)
            return box

        def build_log_card(self) -> Gtk.Box:
            box = card("vd-log-card")
            box.set_vexpand(True)
            box.append(label(_("■ LOG"), "vd-section-title"))

            self.log_view = Gtk.TextView()
            self.log_view.set_editable(False)
            self.log_view.set_cursor_visible(False)
            self.log_view.set_monospace(True)
            self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            self.log_view.add_css_class("vd-log")
            self.log_buffer = self.log_view.get_buffer()

            self.scroller = Gtk.ScrolledWindow()
            self.scroller.set_child(self.log_view)
            self.scroller.set_vexpand(True)
            box.append(self.scroller)
            return box

        # -- status ----------------------------------------------------------------

        def append_log(self, message: str) -> bool:
            end_iter = self.log_buffer.get_end_iter()
            self.log_buffer.insert(end_iter, message + "\n")
            adjustment = self.scroller.get_vadjustment()
            adjustment.set_value(adjustment.get_upper())
            return GLib.SOURCE_REMOVE

        def append_log_from_thread(self, message: str) -> None:
            GLib.idle_add(self.append_log, message)

        def refresh(self) -> None:
            status = controller.current_status(self.profile)
            previous, self.state = self.state, status.state
            if (
                self.refreshed
                and previous in JUST_CONNECTING
                and status.state == VPNConnectionState.CONNECTED
            ):
                self.log_latency()
            if not self.refreshed and status.state == VPNConnectionState.CONNECTED:
                self.append_log(
                    _("{name} was already connected before VPN Doctor started").format(
                        name=self.profile.name
                    )
                )
            self.refreshed = True
            view_model = ConnectionStatusViewModel.from_status(status)
            state_class = f"vd-{view_model.css_class}"

            self.status_label.set_label(view_model.title)
            self.subtitle_label.set_label(view_model.subtitle)
            self.pill_label.set_label(view_model.pill)
            for widget in (self.status_label, self.pill_label, self.status_card):
                for css_class in STATE_CSS_CLASSES:
                    widget.remove_css_class(css_class)
                widget.add_css_class(state_class)

            elapsed = self.timer.update(status.state, time.monotonic())
            self.timer_label.set_label(elapsed or "--:--:--")

            self.connect_button.set_sensitive(view_model.can_connect and not self.busy)
            self.disconnect_button.set_sensitive(view_model.can_disconnect and not self.busy)
            self.diagnose_button.set_sensitive(not self.busy)

            if status.prompt != self.asked_prompt:
                self.asked_prompt = status.prompt
                if status.prompt:
                    self.ask_prompt(status.prompt)

        def log_latency(self) -> None:
            """Measure the gateway and the tunnel once the connection is up."""
            self.append_log(_("Measuring latency…"))

            def done(result) -> None:
                if isinstance(result, Exception):
                    self.append_log(_("Latency measure failed: {error}").format(error=result))
                    return
                for item in result:
                    self.append_log(f"{item.name}: {item.message}")
                    if item.suggestion:
                        self.append_log("      " + _("Suggestion: {text}").format(text=item.suggestion))

            run_in_background(lambda: controller.latency_items(self.profile), done)

        def run_busy(self, work, on_done) -> None:
            self.busy = True
            self.refresh()

            def done(result) -> None:
                self.busy = False
                on_done(result)
                self.refresh()

            run_in_background(work, done)

        # -- actions -----------------------------------------------------------------

        def ask_prompt(self, prompt: str) -> None:
            """Ask the user to answer a backend prompt, e.g. a two-factor token."""
            if self.window.in_background:
                self.window.show_window()

            def on_answer(answer: str | None, remember: bool) -> None:
                if answer is None:
                    self.on_disconnect_clicked(None)
                    return
                try:
                    controller.answer_prompt(answer, remember=remember, profile=self.profile)
                except BackendError as exc:
                    self.append_log(_("Could not send the answer: {error}").format(error=exc))
                self.refresh()

            secret_dialog(
                self.window,
                _("{name} asks for more information").format(name=self.profile.name),
                prompt,
                _("Send"),
                on_answer,
                can_remember=controller.can_remember(prompt),
            )

        def on_connect_clicked(self, _button) -> None:
            if controller.needs_gateway_approval(self.profile):
                self.ask_gateway_approval()
                return

            if not controller.requires_password(self.profile):
                # NetworkManager asks for secrets through the GNOME secret agent.
                self.start_connection(None)
                return

            stored = controller.stored_password(self.profile)
            if stored is not None:
                self.append_log(_("Using the password remembered in the keyring"))
                self.start_connection(stored)
                return

            def on_answer(password: str | None, remember: bool) -> None:
                if password is not None:
                    self.start_connection(password, remember=remember)

            secret_dialog(
                self.window,
                _("VPN password for {name}").format(name=self.profile.name),
                _("The password is sent to openfortivpn through stdin, never written to a file."),
                _("Connect"),
                on_answer,
                can_remember=controller.can_remember(),
            )

        def ask_gateway_approval(self) -> None:
            """Approve the gateway once (administrator password), then connect."""
            profile = self.profile
            pin = profile.trusted_cert[:16] + "…" if profile.trusted_cert else _("system CA")
            dialog = Adw.AlertDialog(
                heading=_("Approve this VPN gateway?"),
                body=_(
                    "{gateway}\nCertificate: {pin}\n\nAn administrator approves a gateway once. "
                    "Then users of this computer connect to it without an administrator "
                    "password, and VPN Doctor refuses any other gateway or certificate."
                ).format(gateway=f"{profile.host}:{profile.port}", pin=pin),
            )
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("approve", _("Approve"))
            dialog.set_response_appearance("approve", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_close_response("cancel")

            def on_response(_dialog, response: str) -> None:
                if response != "approve":
                    return
                self.append_log(_("Approving {gateway}…").format(gateway=f"{profile.host}:{profile.port}"))

                def done(result) -> None:
                    ok, message = (False, str(result)) if isinstance(result, Exception) else result
                    self.append_log(message)
                    if ok:
                        self.on_connect_clicked(None)

                self.run_busy(lambda: controller.approve_gateway(profile), done)

            dialog.connect("response", on_response)
            dialog.present(self.window)

        def start_connection(self, password: str | None, remember: bool = False) -> None:
            self.append_log(_("Connecting {name}…").format(name=self.profile.name))
            try:
                controller.start_connection(
                    password,
                    on_log=self.append_log_from_thread,
                    remember=remember,
                    profile=self.profile,
                )
            except BackendError as exc:
                self.append_log(_("Could not start the VPN backend: {error}").format(error=exc))
            self.refresh()

        def on_disconnect_clicked(self, _button) -> None:
            self.append_log(_("Stopping connection…"))

            def done(result) -> None:
                if isinstance(result, Exception):
                    self.append_log(_("Disconnect failed: {error}").format(error=result))
                else:
                    self.append_log(_("Disconnected"))

            self.run_busy(lambda: controller.stop_connection(self.profile), done)

        def on_diagnose_clicked(self, _button) -> None:
            self.append_log(_("Running diagnostics…"))

            def done(result) -> None:
                if isinstance(result, Exception):
                    self.append_log(_("Diagnostics failed: {error}").format(error=result))
                    return
                self.append_log(result.summary)
                for item in result.items:
                    icon = "OK" if item.success else "FAIL"
                    self.append_log(f"[{icon}] {item.name}: {item.message}")
                    if item.suggestion:
                        self.append_log("      " + _("Suggestion: {text}").format(text=item.suggestion))

            self.run_busy(lambda: controller.diagnose_default_profile(self.profile), done)

    class VPNDoctorWindow(Adw.ApplicationWindow):
        def __init__(self, app: Adw.Application) -> None:
            super().__init__(application=app)
            self.set_title("VPN Doctor")
            self.set_default_size(960, 680)
            self.add_css_class("vd-window")

            self.css_provider: Gtk.CssProvider | None = None
            self.conflicts = []
            self.checking_conflicts = False
            self.indicator_icons = {}
            self.in_background = False
            self.hidden_ticks = 0
            self.close_dialog: Adw.AlertDialog | None = None
            self.disconnecting = False
            self.tray = TrayIcon(
                item_id="vpn-doctor",
                title="VPN Doctor",
                icon_name=TRAY_ICON,
                icon_theme_path=str(TRAY_ICON_DIR),
                on_activate=self.show_window,
            )
            self.connect("close-request", self.on_close_request)

            Gtk.IconTheme.get_for_display(self.get_display()).add_search_path(
                str(BUILTIN_ASSET_DIR / "icons")
            )
            self.set_icon_name(APP_ID)

            toolbar_view = Adw.ToolbarView()
            header = Adw.HeaderBar()
            header.pack_end(self.build_main_menu())
            toolbar_view.add_top_bar(header)

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            root.set_margin_top(20)
            root.set_margin_bottom(20)
            root.set_margin_start(20)
            root.set_margin_end(20)

            heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
            # Gtk.Image, not Gtk.Picture: it keeps a fixed size for any SVG.
            self.header_logo = Gtk.Image(pixel_size=56)
            self.header_logo.add_css_class("vd-header-logo")
            titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            titles.set_valign(Gtk.Align.CENTER)
            self.title_label = label(DEFAULT_TITLE, "vd-title")
            self.tagline_label = label(_(DEFAULT_TAGLINE), "vd-tagline")
            titles.append(self.title_label)
            titles.append(self.tagline_label)
            heading.append(self.header_logo)
            heading.append(titles)
            root.append(heading)

            self.banner = Adw.Banner()
            self.banner.add_css_class("vd-conflict-banner")
            self.banner.set_button_label(_("Show"))
            self.banner.connect("button-clicked", lambda _banner: self.show_conflicts())
            root.append(self.banner)

            self.tab_view = Adw.TabView()
            self.tab_view.set_vexpand(True)
            self.tab_view.connect("notify::selected-page", self.on_tab_selected)
            self.tab_view.connect("close-page", self.on_close_page)

            tab_bar = Adw.TabBar(view=self.tab_view)
            tab_bar.set_autohide(False)
            tab_bar.add_css_class("vd-tabs")
            self.open_menu_button = Gtk.MenuButton(label="+")
            self.open_menu_button.set_tooltip_text(_("New or reload connections"))
            self.open_menu_button.add_css_class("vd-open-button")
            tab_bar.set_end_action_widget(self.open_menu_button)

            root.append(tab_bar)
            root.append(self.tab_view)

            self.stack = Gtk.Stack()
            self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
            self.stack.set_transition_duration(400)
            self.stack.add_named(self.build_boot_page(), "boot")
            self.stack.add_named(root, "main")
            toolbar_view.set_content(self.stack)
            self.set_content(toolbar_view)

            self.apply_theme(controller.current_theme())
            self.populate_open_menu()
            self.open_initial_tabs()
            if controller.boot_animation_enabled():
                self.start_boot_animation()
            else:
                self.stack.set_visible_child_name("main")
                self.autoconnect()
            GLib.timeout_add(STATUS_REFRESH_MS, self.refresh_tabs)
            GLib.timeout_add(CONFLICT_REFRESH_MS, self.check_conflicts)

        # -- startup animation -----------------------------------------------------

        def build_boot_page(self) -> Gtk.Widget:
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
            page.add_css_class("vd-boot")
            page.set_valign(Gtk.Align.CENTER)
            page.set_halign(Gtk.Align.CENTER)

            self.boot_logo = Gtk.Image(pixel_size=220)
            self.boot_log = label("", "vd-boot-log")
            self.boot_log.set_size_request(420, -1)
            hint = label(_("Click or press a key to skip"), "vd-boot-hint", xalign=0.5)

            page.append(self.boot_logo)
            page.append(self.boot_log)
            page.append(hint)

            click = Gtk.GestureClick()
            click.connect("pressed", lambda *_args: self.finish_boot())
            page.add_controller(click)
            keys = Gtk.EventControllerKey()
            keys.connect("key-pressed", lambda *_args: self.finish_boot() or True)
            self.add_controller(keys)
            return page

        def start_boot_animation(self) -> None:
            report = controller.boot_report()
            self.boot_pending = boot_lines(
                __version__,
                report["connections"],
                report["networkmanager"],
                report["keyring"],
            )
            self.boot_shown: list[str] = []
            self.stack.set_visible_child_name("boot")
            GLib.timeout_add(BOOT_LINE_MS, self.type_boot_line)

        def type_boot_line(self) -> bool:
            if self.stack.get_visible_child_name() != "boot":
                return GLib.SOURCE_REMOVE
            if not self.boot_pending:
                GLib.timeout_add(BOOT_HOLD_MS, lambda: self.finish_boot() or GLib.SOURCE_REMOVE)
                return GLib.SOURCE_REMOVE
            self.boot_shown.append("> " + self.boot_pending.pop(0))
            self.boot_log.set_label("\n".join(self.boot_shown))
            return GLib.SOURCE_CONTINUE

        def finish_boot(self) -> None:
            if self.stack.get_visible_child_name() == "boot":
                self.stack.set_visible_child_name("main")
                self.autoconnect()

        def autoconnect(self) -> None:
            """Connect the default connection when Preferences ask for it."""
            profile = controller.startup_connection()
            if profile is None:
                return
            panel = self.open_tab(profile)
            if panel.state == VPNConnectionState.DISCONNECTED:
                panel.append_log(_("Connecting automatically (Preferences)"))
                panel.on_connect_clicked(None)

        # -- closing and tray -------------------------------------------------------

        def on_close_request(self, _window) -> bool:
            """Closing with active connections: tray, or disconnect and quit."""
            if self.disconnecting or self.close_dialog is not None:
                return True
            active = controller.active_connections()
            if not active:
                return False
            self.ask_close([profile.name for profile in active])
            return True

        def ask_close(self, names: list[str]) -> None:
            body = ngettext(
                "{names} is still active.", "{names} are still active.", len(names)
            ).format(names=", ".join(names))
            if self.tray.available:
                keep = _("Reduce to the tray")
            else:
                keep = _("Keep in the background")
                body += "\n\n" + _(
                    "This desktop shows no tray icons. Start VPN Doctor again to get its window back."
                )
            dialog = Adw.AlertDialog(heading=_("Close VPN Doctor?"), body=body)
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("quit", _("Disconnect and quit"))
            dialog.add_response("keep", keep)
            dialog.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_response_appearance("keep", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("keep")
            dialog.set_close_response("cancel")
            self.close_dialog = dialog

            def on_response(_dialog, response: str) -> None:
                self.close_dialog = None
                if response == "keep":
                    self.hide_window()
                elif response == "quit":
                    self.disconnect_and_quit()

            dialog.connect("response", on_response)
            dialog.present(self)

        def hide_window(self) -> None:
            self.in_background = True
            self.hidden_ticks = 0
            self.update_tray()
            self.tray.show()
            self.set_visible(False)

        def show_window(self, activation_token: str | None = None) -> None:
            """Bring the window back from the tray, or to the front."""
            self.in_background = False
            self.tray.hide()
            if activation_token:
                self.set_startup_id(activation_token)
            self.present()

        def update_tray(self) -> None:
            # Not the tabs: a closed tab does not stop its connection.
            names = [profile.name for profile in controller.active_connections()]
            status = [_("Active: {name}").format(name=name) for name in names]
            status = status or [_("No active connection")]
            self.tray.update(
                "\n".join(status),
                [
                    *(MenuItem(line) for line in status),
                    MenuItem(),
                    MenuItem(
                        _("Open VPN Doctor"), lambda: self.show_window(self.tray.take_token())
                    ),
                    MenuItem(
                        _("Disconnect and quit") if names else _("Quit"), self.disconnect_and_quit
                    ),
                ],
            )

        def disconnect_and_quit(self) -> None:
            if self.disconnecting:
                return
            self.disconnecting = True
            self.set_sensitive(False)

            def done(result) -> None:
                self.disconnecting = False
                self.set_sensitive(True)
                if isinstance(result, Exception):
                    self.ask_quit_anyway(str(result))
                elif result:
                    self.ask_quit_anyway(", ".join(profile.name for profile in result))
                else:
                    self.quit()

            run_in_background(controller.stop_active_connections, done)

        def ask_quit_anyway(self, details: str) -> None:
            self.show_window()
            dialog = Adw.AlertDialog(
                heading=_("Some connections could not be stopped"), body=details
            )
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("quit", _("Quit anyway"))
            dialog.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_close_response("cancel")
            dialog.connect(
                "response", lambda _dialog, response: self.quit() if response == "quit" else None
            )
            dialog.present(self)

        def quit(self) -> None:
            self.tray.hide()
            self.get_application().quit()

        # -- NetworkManager editor ------------------------------------------------

        def open_connection_editor(self, profile=None) -> None:
            """Open nm-connection-editor; reload the connections when it closes."""
            command = controller.connection_editor_command(profile)
            panel = self.current_panel()
            if command is None:
                if panel is not None:
                    panel.append_log(_("No NetworkManager connection editor is installed"))
                return
            try:
                # The editor is a GTK3 app: give it the dark variant when our window
                # is dark, otherwise it opens light on top of a dark VPN Doctor.
                launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.NONE)
                dark = Adw.StyleManager.get_default().get_dark()
                for name, value in editor_environment(dark, os.environ).items():
                    launcher.setenv(name, value, True)
                editor = launcher.spawnv(command)
            except GLib.Error as exc:
                if panel is not None:
                    panel.append_log(_("Cannot open the connection editor: {error}").format(error=exc.message))
                return
            editor.wait_async(None, lambda *_args: self.reload_connections())

        # -- preferences and about ------------------------------------------------

        def show_preferences(self) -> None:
            dialog = Adw.PreferencesDialog()
            page = Adw.PreferencesPage(title=_("General"), icon_name="preferences-system-symbolic")
            dialog.add(page)

            appearance = Adw.PreferencesGroup(title=_("Appearance"))
            page.add(appearance)

            themes = controller.themes()
            names = Gtk.StringList()
            for theme in themes:
                names.append(theme.name + ("" if theme.builtin else _(" (custom)")))
            skin_row = Adw.ComboRow(title=_("Skin"), model=names)
            current = controller.current_theme().id
            skin_row.set_selected(next((i for i, t in enumerate(themes) if t.id == current), 0))

            def on_skin(row, _param) -> None:
                theme = controller.set_theme(themes[row.get_selected()].id)
                self.apply_theme(theme)

            skin_row.connect("notify::selected", on_skin)
            appearance.add(skin_row)

            skins_folder = Adw.ActionRow(
                title=_("Custom skins"),
                subtitle=_("Drop CSS files in {path}").format(path=controller.theme_service.user_dir),
            )
            for text, callback in ((_("Open folder"), self.open_skins_folder), (_("Reload"), self.reload_skins)):
                button = Gtk.Button(label=text, valign=Gtk.Align.CENTER)
                button.connect("clicked", lambda _button, callback=callback: callback())
                skins_folder.add_suffix(button)
            appearance.add(skins_folder)

            boot_row = Adw.SwitchRow(
                title=_("Startup animation"),
                subtitle=_("Logo and boot checks when VPN Doctor starts"),
            )
            boot_row.set_active(controller.boot_animation_enabled())
            boot_row.connect(
                "notify::active", lambda row, _param: controller.set_boot_animation(row.get_active())
            )
            appearance.add(boot_row)

            startup = Adw.PreferencesGroup(
                title=_("Startup"),
                description=_(
                    "To connect when the computer starts, without VPN Doctor, use the "
                    "\"Connect automatically\" option of the connection in NetworkManager."
                ),
            )
            page.add(startup)

            profiles = controller.profiles()
            choices = Gtk.StringList()
            choices.append(_("First connection"))
            for profile in profiles:
                choices.append(profile.name)
            default_row = Adw.ComboRow(title=_("Default connection"), model=choices)
            default_name = controller.default_connection_name()
            names = [p.name for p in profiles]
            default_row.set_selected(names.index(default_name) + 1 if default_name in names else 0)

            autoconnect_row = Adw.SwitchRow(
                title=_("Connect automatically"),
                subtitle=_("Connect the default connection when VPN Doctor starts"),
            )
            autoconnect_row.set_active(controller.autoconnect_enabled())
            autoconnect_row.set_sensitive(default_row.get_selected() > 0)

            def on_default(row, _param) -> None:
                index = row.get_selected()
                controller.set_default_connection(names[index - 1] if index > 0 else None)
                autoconnect_row.set_sensitive(index > 0)

            default_row.connect("notify::selected", on_default)
            autoconnect_row.connect(
                "notify::active", lambda row, _param: controller.set_autoconnect(row.get_active())
            )
            startup.add(default_row)
            startup.add(autoconnect_row)

            if controller.gateways.enforced:
                gateways = Adw.PreferencesGroup(
                    title=_("Approved gateways"),
                    description=_(
                        "openfortivpn gateways users of this computer may connect to without "
                        "an administrator password. Revoking one asks for that password."
                    ),
                )
                page.add(gateways)
                approved = controller.approved_gateways()
                if not approved:
                    gateways.add(Adw.ActionRow(title=_("No approved gateway yet")))
                for gateway in approved:
                    pin = gateway.trusted_cert[:16] + "…" if gateway.trusted_cert else _("system CA")
                    row = Adw.ActionRow(title=gateway.label, subtitle=_("Certificate: {pin}").format(pin=pin))
                    button = Gtk.Button(label=_("Revoke"), valign=Gtk.Align.CENTER)
                    button.add_css_class("destructive-action")

                    def revoke(button, gateway=gateway) -> None:
                        button.set_sensitive(False)

                        def done(result) -> None:
                            ok = not isinstance(result, Exception) and result[0]
                            button.set_label(_("Revoked") if ok else _("Revoke"))
                            button.set_sensitive(not ok)

                        run_in_background(lambda: controller.revoke_gateway(gateway), done)

                    button.connect("clicked", revoke)
                    row.add_suffix(button)
                    gateways.add(row)

            secrets = Adw.PreferencesGroup(
                title=_("Saved secrets"),
                description=_(
                    "Passwords and PEM pass phrases of openfortivpn profiles, kept in the "
                    "desktop keyring. NetworkManager connections keep theirs in GNOME Settings."
                ),
            )
            page.add(secrets)
            for profile in controller.direct_profiles():
                row = Adw.ActionRow(title=profile.name, subtitle=profile.host)
                button = Gtk.Button(label=_("Forget"), valign=Gtk.Align.CENTER)
                button.add_css_class("destructive-action")

                def forget(button, profile=profile) -> None:
                    if controller.forget_secrets(profile):
                        button.set_label(_("Forgotten"))
                        button.set_sensitive(False)

                button.connect("clicked", forget)
                row.add_suffix(button)
                secrets.add(row)

            dialog.present(self)

        def show_about(self) -> None:
            about = Adw.AboutDialog(
                application_name="VPN Doctor",
                application_icon=APP_ID,
                version=__version__,
                developer_name="Etienne Monnier",
                comments=_("Linux VPN troubleshooting assistant.\nDiagnose. Connect. Protect."),
                website="https://github.com/EtienneMonnier/vpn-doctor",
                license_type=Gtk.License.MIT_X11,
            )
            about.present(self)

        # -- tabs ----------------------------------------------------------------

        def panels(self) -> list[ConnectionPanel]:
            pages = self.tab_view.get_pages()
            return [pages.get_item(i).get_child() for i in range(pages.get_n_items())]

        def open_tab(self, profile, select: bool = True) -> ConnectionPanel:
            for panel in self.panels():
                if panel.profile.name == profile.name:
                    if select:
                        self.tab_view.set_selected_page(self.tab_view.get_page(panel))
                    return panel
            panel = ConnectionPanel(self, profile)
            page = self.tab_view.append(panel)
            page.set_title(profile.name)
            if select:
                self.tab_view.set_selected_page(page)
            return panel

        def open_initial_tabs(self) -> None:
            """Open one tab per available connection and select the default one."""
            for profile in controller.profiles():
                self.open_tab(profile, select=False)
            self.open_tab(controller.default_profile())
            self.check_conflicts()

        def sync_tabs(self) -> None:
            """Match the tabs to the connections after a reload.

            New connections get a tab, closed tabs come back, and the tab of a
            connection that disappeared is closed unless it is still active.
            """
            profiles = controller.profiles()
            panels = {panel.profile.name: panel for panel in self.panels()}
            active = {
                name
                for name, panel in panels.items()
                if panel.state != VPNConnectionState.DISCONNECTED
            }
            to_open, to_close = tab_changes(
                [profile.name for profile in profiles], list(panels), active
            )
            for profile in profiles:
                if profile.name in to_open:
                    self.open_tab(profile, select=False)
            for name in to_close:
                if self.tab_view.get_n_pages() > 1:
                    self.tab_view.close_page(self.tab_view.get_page(panels[name]))

        def on_tab_selected(self, *_args) -> None:
            page = self.tab_view.get_selected_page()
            if page is not None:
                controller.select_profile(page.get_child().profile.name)

        def on_close_page(self, tab_view, page) -> bool:
            # Keep one tab. Closing a tab never disconnects: "+" > Reload brings it back.
            tab_view.close_page_finish(page, tab_view.get_n_pages() > 1)
            return True  # handled here

        def refresh_tabs(self) -> bool:
            if self.in_background:
                self.hidden_ticks += 1
                if self.hidden_ticks % HIDDEN_REFRESH_DIVIDER:
                    return GLib.SOURCE_CONTINUE
            for panel in self.panels():
                panel.refresh()
                page = self.tab_view.get_page(panel)
                page.set_title(panel.profile.name)
                page.set_indicator_icon(self.tab_indicator(panel.state))
                page.set_loading(
                    panel.state in {VPNConnectionState.CONNECTING, VPNConnectionState.AUTHENTICATING}
                )
            if self.in_background:
                self.update_tray()
            return GLib.SOURCE_CONTINUE

        def tab_indicator(self, state):
            name = TAB_INDICATORS.get(state)
            if name is None:
                return None
            if name not in self.indicator_icons:
                path = BUILTIN_ASSET_DIR / "status" / f"{name}.svg"
                self.indicator_icons[name] = Gio.FileIcon.new(Gio.File.new_for_path(str(path)))
            return self.indicator_icons[name]

        def populate_open_menu(self) -> None:
            # Every connection already has its tab: "+" creates or reloads them.
            menu = Gio.Menu()
            menu.append(_("New VPN connection…"), "win.new-connection")
            menu.append(_("Reload connections"), "win.reload-connections")
            self.open_menu_button.set_menu_model(menu)

        # -- conflicts -----------------------------------------------------------

        def check_conflicts(self) -> bool:
            if not self.in_background and not self.checking_conflicts:
                self.checking_conflicts = True

                def done(result) -> None:
                    self.checking_conflicts = False
                    self.conflicts = [] if isinstance(result, Exception) else result
                    count = len(self.conflicts)
                    if count:
                        self.banner.set_title(
                            ngettext(
                                "⚠ {count} network conflict: {first}",
                                "⚠ {count} network conflicts: {first}",
                                count,
                            ).format(
                                count=count, first=self.conflicts[0].name
                            )
                        )
                    self.banner.set_revealed(count > 0)

                run_in_background(controller.network_conflicts, done)
            return GLib.SOURCE_CONTINUE

        def show_conflicts(self) -> None:
            body = "\n\n".join(
                f"{item.name}\n{item.message}\n→ {item.suggestion}" for item in self.conflicts
            )
            dialog = Adw.AlertDialog(heading=_("Network conflicts"), body=body)
            dialog.add_response("close", _("Close"))
            dialog.present(self)

        # -- main menu -----------------------------------------------------------

        def build_main_menu(self) -> Gtk.MenuButton:
            simple_actions = {
                "preferences": self.show_preferences,
                "new-connection": self.open_connection_editor,
                "about": self.show_about,
                "reload-skins": self.reload_skins,
                "open-skins-folder": self.open_skins_folder,
                "forget-secrets": self.forget_secrets,
                "reload-connections": self.reload_connections,
            }
            for name, callback in simple_actions.items():
                action = Gio.SimpleAction.new(name, None)
                action.connect("activate", lambda *_args, callback=callback: callback())
                self.add_action(action)

            # Text, not an icon: icon themes may draw icons in full color.
            self.menu_button = Gtk.MenuButton(label="☰")
            self.menu_button.add_css_class("vd-menu-button")
            self.menu_button.set_tooltip_text(_("Main menu"))
            self.populate_main_menu()
            return self.menu_button

        def populate_main_menu(self) -> None:
            menu = Gio.Menu()
            main = Gio.Menu()
            main.append(_("Preferences"), "win.preferences")
            main.append(_("Forget saved secrets of this connection"), "win.forget-secrets")
            menu.append_section(None, main)
            about = Gio.Menu()
            about.append(_("About VPN Doctor"), "win.about")
            menu.append_section(None, about)
            self.menu_button.set_menu_model(menu)

        def reload_connections(self) -> None:
            controller.reload_profiles()
            self.sync_tabs()

        def current_panel(self) -> ConnectionPanel | None:
            page = self.tab_view.get_selected_page()
            return page.get_child() if page is not None else None

        def forget_secrets(self) -> None:
            panel = self.current_panel()
            if panel is None:
                return
            profile = panel.profile
            if profile.nm_uuid is not None:
                panel.append_log(
                    _("{name} is managed by NetworkManager: edit its secrets in GNOME Settings.").format(
                        name=profile.name
                    )
                )
            elif controller.forget_secrets(profile):
                panel.append_log(_("Saved secrets forgotten for {name}").format(name=profile.name))
            else:
                panel.append_log(_("The keyring is not reachable"))

        # -- skins ---------------------------------------------------------------

        def apply_theme(self, theme) -> None:
            display = self.get_display()
            if self.css_provider is not None:
                Gtk.StyleContext.remove_provider_for_display(display, self.css_provider)

            provider = Gtk.CssProvider()
            provider.connect("parsing-error", self.on_css_error, theme.name)
            css = theme.css()
            if hasattr(provider, "load_from_string"):
                provider.load_from_string(css)
            else:  # GTK < 4.12
                provider.load_from_data(css, -1)
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
            )
            self.css_provider = provider

            schemes = {
                "dark": Adw.ColorScheme.FORCE_DARK,
                "light": Adw.ColorScheme.FORCE_LIGHT,
                "default": Adw.ColorScheme.DEFAULT,
            }
            Adw.StyleManager.get_default().set_color_scheme(schemes[theme.color_scheme])
            self.title_label.set_label(theme.title or DEFAULT_TITLE)
            self.tagline_label.set_label(theme.tagline or _(DEFAULT_TAGLINE))
            for image in (self.header_logo, self.boot_logo):
                image.set_from_file(str(theme.logo_path))

        def on_css_error(self, _provider, section, error, theme_name: str) -> None:
            location = section.get_start_location()
            message = _("Skin {name}, line {line}: {error}").format(
                name=theme_name, line=location.lines + 1, error=error.message
            )
            LOGGER.warning(message)
            panel = self.current_panel() if hasattr(self, "tab_view") else None
            if panel is not None:
                panel.append_log(message)

        def reload_skins(self) -> None:
            self.apply_theme(controller.current_theme())

        def open_skins_folder(self) -> None:
            folder = controller.theme_service.user_dir
            folder.mkdir(parents=True, exist_ok=True)
            Gio.AppInfo.launch_default_for_uri(folder.as_uri(), None)

    class VPNDoctorGtkApplication(Adw.Application):
        def __init__(self) -> None:
            super().__init__(application_id="io.github.vpndoctor.VPNDoctor")

        def do_activate(self) -> None:
            # Started again: bring back the window, possibly hidden in the tray.
            windows = [w for w in self.get_windows() if isinstance(w, VPNDoctorWindow)]
            if windows:
                windows[0].show_window()
            else:
                VPNDoctorWindow(self).present()

        def do_shutdown(self) -> None:
            controller.stop_unmanaged_connections()
            Adw.Application.do_shutdown(self)

    app = VPNDoctorGtkApplication()
    return app.run([])
