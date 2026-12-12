# meshcore-proxy

Shares one MeshCore companion radio, connected over USB serial or BLE, with any
number of clients over TCP. The proxy speaks the same framing as MeshCore's WiFi
companion firmware (`<` + little-endian length + payload to the radio, `>` back),
on the same default port, 5000. To a client it looks like a WiFi companion.
Optionally it also accepts WebSocket clients, so a web page can use the radio.

The radio side uses the transports from the [`meshcore`](https://pypi.org/project/meshcore/)
Python library (bleak for BLE, pyserial-asyncio for USB), so pairing, reconnect
handling, and serial framing come from there.

## Running

```
python -m venv .venv
.venv/bin/pip install .
.venv/bin/meshcore-proxy --serial /dev/ttyUSB0
.venv/bin/meshcore-proxy --ble                       # first MeshCore device found
.venv/bin/meshcore-proxy --ble AA:BB:CC:DD:EE:FF --pin 123456
```

In a client, pick the TCP/WiFi connection type and give it the proxy host's
address and port 5000.

The radio must be running companion firmware: USB companion for `--serial`, BLE
companion for `--ble`.

## WebSocket clients

Browsers cannot open raw TCP connections, so `--websocket-port` opens a second
listener for WebSocket clients, on the same `--listen` addresses. Given without
a port it uses 8765:

```
.venv/bin/meshcore-proxy --serial /dev/ttyUSB0 --websocket-port
```

The framing matches existing firmware that serves the companion protocol over
WebSocket, so web clients written for it can connect to the proxy unchanged.
The two directions differ:

- Towards the radio, binary messages carry the TCP framing (`<`, length,
  payload) as a byte stream. A frame may span several messages, and a message
  may hold several frames, up to 64 KiB per message.
- Back to the client, each binary message is exactly one frame, with no `>`
  marker and no length.

Text messages are ignored. Bad framing closes the
connection. While the radio is unavailable, the proxy closes new connections
with code 1013 (try again later).

WebSocket clients share the radio with TCP clients on exactly the same terms,
described below.

The listener speaks plain `ws://`. A page served over HTTPS may only open
`wss://`, so for one of those put a TLS-terminating reverse proxy (nginx,
Caddy) in front, or load the web client over plain HTTP.

## How multiple clients work

The companion protocol was designed for a single app, so the proxy does three
things to make sharing safe:

- Commands go to the radio one at a time. Each response returns to the client
  that sent the command. A command is complete after its single response, or,
  for `GET_CONTACTS`, after the end-of-contacts or error frame.
  `SYNC_SINCE` (code 62 with a 4-byte timestamp), which some firmware adds,
  likewise completes on its done or error frame. A 12 second
  timeout keeps the queue moving if a response never arrives (for example after
  `REBOOT`).
- Push frames (adverts, ACKs, login results, path updates, and so on) go to
  every client.
- Received messages. The radio keeps a single queue that `SYNC_NEXT_MESSAGE`
  drains, so each message would reach only whichever client synced first. The
  proxy drains the radio itself whenever the radio signals messages waiting, and
  whenever a client connects. It keeps a copy for every connected client and
  answers each client's sync from that client's copy.
- Reconnecting clients. A companion holds messages while its app is away, and
  the proxy does the same. It keeps the last 256 messages it drained, and when
  a client connects from a host whose previous client left with messages
  unsynced, or missed some while away, it gives the new client all of them.

Consequences:

- A client from a host the proxy has not seen gets only messages drained since
  it connected. If no client is connected, messages stay queued on the radio
  until one connects.
- Clients are recognised by host address alone, since a reconnect comes from
  a new port. Two apps on one host, or every browser behind a reverse proxy,
  count as one client: whichever connects first after another left takes over
  its backlog. The history lives in memory, so restarting the proxy loses it.
- Settings changes made by one client (name, radio parameters, channels,
  contacts) affect every client. Other clients learn about them only when they
  re-read.
- When the radio disconnects, every client is dropped, and new connections are
  refused until the radio is back. Clients then start a fresh session against a
  radio that may have rebooted.

## Debian package

Build on the architecture you are targeting: on the Pi itself for a Pi.

```
sudo apt install build-essential debhelper dh-python python3-dev python3-venv
dpkg-buildpackage -us -uc -b
sudo apt install ../meshcore-proxy_0.1.0_*.deb
sudoedit /etc/default/meshcore-proxy      # set --serial or --ble
sudo systemctl restart meshcore-proxy
```

How the package is put together:

- Most dependencies (`meshcore`, `pyserial-asyncio-fast`, `pycayennelpp`)
  are not in Debian, and meshcore needs a newer bleak than Debian ships. So
  the build installs them from PyPI into `/usr/lib/meshcore-proxy`, which
  means it needs network access.
- `dbus-fast` includes a compiled extension, so the package is
  architecture-specific and tied to the Python 3 minor version it was built
  against. Rebuild after a distribution upgrade changes that version.
- Installing creates the `meshcore-proxy` system user and enables and starts
  the service. `/etc/default/meshcore-proxy` is a conffile, so upgrades keep
  your settings.
- The user is added to `bluetooth` only if that group exists at install
  time. If you install BlueZ afterwards, run `sudo adduser meshcore-proxy
  bluetooth`.

Use either the package or `install.sh`, not both. The script's unit in
`/etc/systemd/system` would override the package's.

## Installing as a Linux service without packaging

From the source tree:

```
sudo ./install.sh
sudoedit /etc/default/meshcore-proxy      # set --serial or --ble
sudo systemctl start meshcore-proxy
journalctl -u meshcore-proxy -f
```

The script needs Python 3.11 or later with venv support (`apt install
python3-venv`). It does the following:

- Creates the `meshcore-proxy` system user, in `dialout` and `bluetooth`
  where those groups exist.
- Installs into a virtualenv at `/opt/meshcore-proxy/venv`.
- Installs `deploy/meshcore-proxy.service` and enables it.
- Installs the man page to `/usr/local/share/man/man1`.
- Writes `/etc/default/meshcore-proxy` the first time only.

Re-running the script upgrades the code, keeps your configuration, and
restarts the service.

For USB, use a `/dev/serial/by-id/...` path rather than `/dev/ttyUSB0`, so
the port survives re-enumeration.

For BLE, bond with the radio before starting the service, either by passing
`--pin` or once with `bluetoothctl`. The service runs unprivileged and relies
on BlueZ's D-Bus policy for the `bluetooth` group.

### Serving its own WiFi network

If clients should join a network the Pi creates, rather than an existing LAN,
make the Pi an access point. With NetworkManager (Raspberry Pi OS Bookworm and
later):

```
sudo nmcli dev wifi hotspot ifname wlan0 ssid MeshCore password 'choose-one'
sudo nmcli connection modify Hotspot connection.autoconnect yes
```

Clients then connect to `10.42.0.1:5000`. The Pi's single radio cannot be a
hotspot and a client of another network at the same time.

On a Pi 3, 4, or Zero 2 W, WiFi and Bluetooth share one chip and antenna. BLE
to the radio works alongside the hotspot, but heavy WiFi traffic can make BLE
writes slow. USB is the more robust link.

## Security

The TCP port has no authentication, the same as MeshCore's WiFi firmware.
Anyone who can reach the port has full control of the radio, including
`EXPORT_PRIVATE_KEY`. Bind with `--listen` to a trusted interface, or rely on
the hotspot's WPA password.

The WebSocket port adds one more route in: any web page a user on the network
visits can open a WebSocket to the proxy from their browser. Pass
`--websocket-origin` with the origin of each web client you use (for example
`--websocket-origin https://app.example.org`) and the proxy rejects browsers
on other pages. Clients outside a browser send no `Origin` header and are
still accepted, as they could forge one anyway.

## Tests

```
python -m unittest discover -s tests
```

## Licence

GNU General Public License, version 2 or (at your option) any later version. See [LICENSE](LICENSE).
