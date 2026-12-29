# ADR-0014 - Closing with Active Connections

## Status

Accepted. Replaces the last decision of ADR-0011 (NetworkManager connections
outlive the window).

## Context

Closing the window silently left NetworkManager connections up and silently
stopped the openfortivpn tunnel. Neither is obvious, and a forgotten VPN keeps
routing the traffic of the computer.

## Decision

- Without an active connection, closing the window quits.
- With one or more, VPN Doctor names them and asks: reduce to the tray (the
  default), disconnect and quit, or cancel.
- "Active" means up or being established, whoever started it: a connection
  already up before VPN Doctor started is listed and stopped as well.
- After "Disconnect and quit", the states are read again. If a connection is
  still up, VPN Doctor says so instead of quitting.
- The tray icon exists only while the window is hidden. It is a
  StatusNotifierItem exported over D-Bus with Gio (`ui/tray.py`): GTK 4 has no
  tray API, and this needs no new dependency.
- On a desktop without a tray (GNOME without the AppIndicator extension), the
  choice becomes "Keep in the background". Starting VPN Doctor again brings the
  window back.

When the session ends nothing is asked: the openfortivpn tunnel is stopped and
NetworkManager handles its own connections.

## Consequences

- A second start no longer opens a second window.
- While hidden, states are read every 5 seconds instead of twice per second and
  conflicts are not checked. A prompt from the VPN brings the window back.
- The Background portal and desktop notifications remain in the roadmap.
