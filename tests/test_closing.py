"""Closing VPN Doctor while connections are active."""

import stat

from vpn_doctor.core.controller import ApplicationController
from vpn_doctor.models.profile import VPNProfile
from vpn_doctor.models.status import VPNConnectionState, VPNStatus
from vpn_doctor.ui.tray import MenuItem

FAKE_NMCLI = """#!/bin/sh
case "$*" in
*"connection down uuid "*)
    for uuid; do :; done
    [ "$uuid" = "stuck" ] || rm -f "{state}/$uuid" ;;
*"UUID,STATE connection show --active"*)
    for file in "{state}"/*; do [ -e "$file" ] && echo "$(basename "$file"):activated"; done ;;
esac
exit 0
"""


def _nm_profile(name, uuid):
    return VPNProfile(name=name, backend="networkmanager", host="vpn.example.com", nm_uuid=uuid)


def _controller(monkeypatch, isolated_networkmanager, tmp_path, profiles, active):
    state = tmp_path / "active"
    state.mkdir()
    for uuid in active:
        (state / uuid).touch()
    nmcli = isolated_networkmanager / "nmcli"
    nmcli.write_text(FAKE_NMCLI.replace("{state}", str(state)), encoding="utf-8")
    nmcli.chmod(nmcli.stat().st_mode | stat.S_IEXEC)
    controller = ApplicationController()
    controller._profile_cache = profiles
    return controller


def test_active_connections_include_those_started_elsewhere(
    monkeypatch, isolated_networkmanager, tmp_path
):
    up, down = _nm_profile("Office", "uuid-1"), _nm_profile("Home", "uuid-2")
    controller = _controller(monkeypatch, isolated_networkmanager, tmp_path, [up, down], ["uuid-1"])

    assert controller.active_connections() == [up]


def test_stop_active_connections_stops_all(monkeypatch, isolated_networkmanager, tmp_path):
    profiles = [_nm_profile("Office", "uuid-1"), _nm_profile("Home", "uuid-2")]
    controller = _controller(
        monkeypatch, isolated_networkmanager, tmp_path, profiles, ["uuid-1", "uuid-2"]
    )

    assert controller.stop_active_connections() == []
    assert controller.active_connections() == []


def test_stop_active_connections_reports_what_stays_up(
    monkeypatch, isolated_networkmanager, tmp_path
):
    stuck, other = _nm_profile("Stuck", "stuck"), _nm_profile("Home", "uuid-2")
    controller = _controller(
        monkeypatch, isolated_networkmanager, tmp_path, [stuck, other], ["stuck", "uuid-2"]
    )

    assert controller.stop_active_connections() == [stuck]


def test_shared_openfortivpn_process_is_listed_once_under_the_started_profile(monkeypatch):
    first = VPNProfile(name="First", backend="openfortivpn", host="vpn.example.com")
    second = VPNProfile(name="Second", backend="openfortivpn", host="vpn2.example.com")
    controller = ApplicationController()
    controller._profile_cache = [first, second]
    monkeypatch.setattr(type(controller.backend_manager), "connect", lambda *a, **k: None)
    monkeypatch.setattr(
        type(controller.backend_manager),
        "status",
        lambda self, profile: VPNStatus(profile.backend, VPNConnectionState.CONNECTED),
    )

    controller.start_connection("secret", on_log=lambda line: None, profile=second)

    assert controller.active_connections() == [second]


def test_tray_menu_item_properties():
    assert MenuItem().properties() == {"type": "separator"}
    assert MenuItem("Quit", lambda: None).properties() == {"label": "Quit"}
    # Underscores are mnemonics in dbusmenu; a line without action is disabled.
    assert MenuItem("my_vpn").properties() == {"label": "my__vpn", "enabled": False}


def test_tray_icon_is_directly_in_its_theme_path():
    from vpn_doctor.ui.main_window import TRAY_ICON, TRAY_ICON_DIR

    assert (TRAY_ICON_DIR / f"{TRAY_ICON}.svg").is_file()
