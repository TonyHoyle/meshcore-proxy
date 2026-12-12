# meshcore-proxy

Shares one MeshCore companion radio with several phones, computers, or web
pages at once. The radio plugs into a computer, such as a Raspberry Pi, over
USB or Bluetooth. Apps then connect to the computer over the network as if the
radio were a WiFi companion.

For how it works under the hood, see [PROTOCOL.md](PROTOCOL.md).

## What you need

- A MeshCore radio running companion firmware: the USB companion firmware for
  a USB connection, or the BLE companion firmware for Bluetooth.
- A Linux or Windows computer with Python 3.11 or later. On Windows it runs in
  a terminal window rather than as a service; see
  [Running on Windows](#running-on-windows).

## Installing

Pick one of these. Don't use both the Debian package and the install script on
the same machine.

### Debian package (Raspberry Pi OS, Debian, Ubuntu)

Build it on the machine you will run it on, as the package only works on the
same kind of hardware and Python version:

```
sudo apt install build-essential debhelper dh-python python3-dev python3-venv
dpkg-buildpackage -us -uc -b
sudo apt install ../meshcore-proxy_0.1.0_*.deb
```

The build downloads some dependencies from PyPI, so it needs internet access.
After a distribution upgrade changes the Python version, build and install it
again.

### Install script

```
sudo apt install python3-venv
sudo ./install.sh
```

Run the script again to upgrade. Your settings are kept.

### Running by hand

```
python -m venv .venv
.venv/bin/pip install .
.venv/bin/meshcore-proxy --serial /dev/ttyUSB0
```

## Setting it up

The package and the install script both run the proxy as a service. Tell it
where the radio is by editing its settings file:

```
sudoedit /etc/default/meshcore-proxy
sudo systemctl restart meshcore-proxy
```

For a USB radio, use the radio's path under `/dev/serial/by-id/`, which
stays the same when the radio is unplugged and plugged back in:

```
MESHCORE_PROXY_ARGS="--serial /dev/serial/by-id/usb-..."
```

For a Bluetooth radio, give its address and PIN:

```
MESHCORE_PROXY_ARGS="--ble AA:BB:CC:DD:EE:FF --pin 123456"
```

`--ble` on its own uses the first MeshCore radio it finds.

To watch what it is doing:

```
journalctl -u meshcore-proxy -f
```

If you installed BlueZ after the proxy, give the service access to Bluetooth
with `sudo adduser meshcore-proxy bluetooth`.

Run `meshcore-proxy --help` or `man meshcore-proxy` for every option.

## Running on Windows

Install Python 3.11 or later from [python.org](https://www.python.org/downloads/).
Then, in PowerShell, from the proxy's folder:

```
py -m venv .venv
.venv\Scripts\pip install .
```

For a USB radio, find its COM port in Device Manager under Ports (COM & LPT),
then run:

```
.venv\Scripts\meshcore-proxy --serial COM3
```

For a Bluetooth radio, pair it with Windows first: in Settings, open Bluetooth
& devices, choose Add device, then Bluetooth, pick the radio, and enter its PIN
when asked. Then run the proxy without `--pin`:

```
.venv\Scripts\meshcore-proxy --ble AA:BB:CC:DD:EE:FF
```

The first time it runs, Windows Firewall asks whether to let Python accept
network connections. Allow it on private networks, or apps on other devices
can't connect.

The proxy runs for as long as the window stays open. Press Ctrl+C to stop it.

## Connecting apps

In the app, choose the TCP or WiFi connection, and enter the proxy computer's
address and port 5000.

### Web apps

Web pages can't use TCP, so web apps need the WebSocket listener turned on.
Add `--websocket-port`, which listens on port 8765, and connect the web app to
`ws://` followed by the proxy's address and `:8765`.

A web app loaded over `https://` can't connect to a plain `ws://` address. For
one of those, either load the web app over `http://`, or put a web server that
handles HTTPS, such as nginx or Caddy, in front of the proxy.

## Sharing the radio

Every connected app sees the radio as its own, with a few differences:

- Every app receives each incoming message.
- An app that disconnects and reconnects from the same device gets the
  messages it missed, up to the last 256. Two apps on the same device share
  that backlog, so only one of them gets it.
- An app connecting for the first time gets only messages that arrive after it
  connects, plus any the radio was still holding.
- A change one app makes, such as the radio's name, channels, or contacts,
  applies to every app. Other apps see it the next time they refresh.
- If the radio disconnects, every app is disconnected too, and can reconnect
  once the radio is back.
- Restarting the proxy forgets any messages it was holding for absent apps.

## Making the Pi its own WiFi network

If you want phones to join a network the Pi creates, rather than your home
WiFi, turn the Pi into a hotspot. On Raspberry Pi OS Bookworm or later:

```
sudo nmcli dev wifi hotspot ifname wlan0 ssid MeshCore password 'choose-one'
sudo nmcli connection modify Hotspot connection.autoconnect yes
```

Apps then connect to `10.42.0.1`, port 5000. The Pi can't be a hotspot and
join another WiFi network at the same time.

On a Pi 3, 4, or Zero 2 W, WiFi and Bluetooth share one antenna, so heavy WiFi
use can slow a Bluetooth radio down. USB is more reliable.

## Security

There is no password, just as with MeshCore's WiFi firmware. Anyone who can
reach the proxy has full control of the radio, including reading its private
key. Only run it on a network you trust, use the hotspot's WiFi password, or
use `--listen` to accept connections on one network interface only.

With the WebSocket listener on, any web page someone on your network visits
could try to control the radio through their browser. Prevent this by listing
the web apps you use with `--websocket-origin`, for example
`--websocket-origin https://app.example.org`.

## Development

Run the tests with:

```
python -m unittest discover -s tests
```

## Licence

GNU General Public License, version 2 or (at your option) any later version. See [LICENSE](LICENSE).
