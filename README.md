# meshcore-proxy

Shares one MeshCore companion radio, connected over USB serial or BLE, with any
number of clients over TCP. The proxy speaks the same framing as MeshCore's WiFi
companion firmware (`<` + little-endian length + payload to the radio, `>` back),
on the same default port, 5000. To a client it looks like a WiFi companion.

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

## How multiple clients work

The companion protocol was designed for a single app, so the proxy does three
things to make sharing safe:

- Commands go to the radio one at a time. Each response returns to the client
  that sent the command. A command is complete after its single response, or,
  for `GET_CONTACTS`, after the end-of-contacts or error frame. A 12 second
  timeout keeps the queue moving if a response never arrives (for example after
  `REBOOT`).
- Push frames (adverts, ACKs, login results, path updates, and so on) go to
  every client.
- Received messages. The radio keeps a single queue that `SYNC_NEXT_MESSAGE`
  drains, so each message would reach only whichever client synced first. The
  proxy drains the radio itself whenever the radio signals messages waiting, and
  whenever a client connects. It keeps a copy for every connected client and
  answers each client's sync from that client's copy.

Consequences:

- A message reaches only the clients connected when the proxy drained it. If no
  client is connected, messages stay queued on the radio until one connects.
- Settings changes made by one client (name, radio parameters, channels,
  contacts) affect every client. Other clients learn about them only when they
  re-read.
- When the radio disconnects, every client is dropped, and new connections are
  refused until the radio is back. Clients then start a fresh session against a
  radio that may have rebooted.

## Installing as a Linux service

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

## Tests

```
python -m unittest discover -s tests
```
