import argparse
import asyncio
import contextlib
import logging
import signal

from meshcore.ble_cx import BLEConnection
from meshcore.serial_cx import SerialConnection
from websockets.asyncio.server import serve as serve_websocket

from .bluez import release_stale_link
from .proxy import WEBSOCKET_MESSAGE_LIMIT, Proxy, format_address

logger = logging.getLogger("meshcore_proxy")

# meshcomod firmware's WebSocket port, which its web client expects.
DEFAULT_WEBSOCKET_PORT = 8765

# BlueZ's own disconnect bound; past it, exit anyway rather than outlast systemd's stop timeout.
SHUTDOWN_TIMEOUT = 10.0


def parse_args():
    parser = argparse.ArgumentParser(
        prog="meshcore-proxy",
        description="Share a MeshCore companion radio (USB or BLE) with clients over TCP or WebSocket.",
    )
    radio = parser.add_mutually_exclusive_group(required=True)
    radio.add_argument("--serial", metavar="PORT", help="serial port, e.g. /dev/ttyUSB0 or COM3")
    radio.add_argument(
        "--ble",
        metavar="ADDRESS",
        nargs="?",
        const="",
        help="BLE MAC address or part of the device name; omit to use the first MeshCore device found",
    )
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--pin", help="BLE pairing PIN")
    parser.add_argument(
        "--listen",
        metavar="ADDRESS",
        action="append",
        help="address to listen on, may be repeated (default: all IPv4 and IPv6 interfaces)",
    )
    parser.add_argument("--port", type=int, default=5000, help="TCP port (default: 5000, as MeshCore WiFi firmware)")
    parser.add_argument(
        "--websocket-port",
        type=int,
        metavar="PORT",
        nargs="?",
        const=DEFAULT_WEBSOCKET_PORT,
        help=f"also accept WebSocket clients; PORT defaults to {DEFAULT_WEBSOCKET_PORT} (default: off)",
    )
    parser.add_argument(
        "--websocket-origin",
        metavar="ORIGIN",
        action="append",
        help="browser origin allowed to open a WebSocket, e.g. https://app.example.org, may be repeated "
        "(default: any)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args()


async def serve(args):
    if args.serial:
        connection = SerialConnection(args.serial, args.baud)
    else:
        if args.ble and ":" in args.ble:
            await release_stale_link(args.ble)
        connection = BLEConnection(address=args.ble or None, pin=args.pin)

    proxy = Proxy(connection)
    async with contextlib.AsyncExitStack() as servers:
        # A host of None makes asyncio open one socket per address family, so IPv6 works alongside IPv4.
        tcp = await asyncio.start_server(proxy.handle_client, args.listen, args.port)
        await servers.enter_async_context(tcp)
        for sock in tcp.sockets:
            logger.info("Listening on %s", format_address(sock.getsockname()))
        if args.websocket_port is not None:
            websocket = await servers.enter_async_context(
                serve_websocket(
                    proxy.handle_websocket,
                    args.listen,
                    args.websocket_port,
                    max_size=WEBSOCKET_MESSAGE_LIMIT,
                    origins=websocket_origins(args.websocket_origin),
                )
            )
            for sock in websocket.sockets:
                logger.info("Listening for WebSocket clients on %s", format_address(sock.getsockname()))
        await run_until_stopped(proxy, connection)


def websocket_origins(allowed: list[str] | None) -> list[str | None] | None:
    if allowed is None:
        return None
    # The check stops other web pages driving the radio through a visitor's browser. Clients
    # outside a browser send no Origin, and could forge one anyway, so they stay allowed.
    return [*allowed, None]


async def run_until_stopped(proxy: Proxy, connection):
    # systemd stops the service with SIGTERM. Exiting without disconnecting leaves BlueZ holding
    # the link, and the radio, which takes a single connection, stops advertising until it drops.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # Windows
            loop.add_signal_handler(sig, stop.set)

    device = asyncio.create_task(proxy.run_device())
    stopping = asyncio.create_task(stop.wait())
    await asyncio.wait({device, stopping}, return_when=asyncio.FIRST_COMPLETED)
    stopping.cancel()
    device.cancel()
    try:
        with contextlib.suppress(asyncio.CancelledError):
            await device
    finally:
        logger.info("Shutting down")
        try:
            await asyncio.wait_for(connection.disconnect(), SHUTDOWN_TIMEOUT)
        except Exception as exc:
            logger.warning("Companion disconnect failed: %s", exc)


def main():
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
