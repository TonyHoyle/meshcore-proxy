import argparse
import asyncio
import logging

from meshcore.ble_cx import BLEConnection
from meshcore.serial_cx import SerialConnection

from .proxy import Proxy, format_address

logger = logging.getLogger("meshcore_proxy")


def parse_args():
    parser = argparse.ArgumentParser(
        prog="meshcore-proxy",
        description="Share a MeshCore companion radio (USB or BLE) with clients over TCP.",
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
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args()


async def serve(args):
    if args.serial:
        connection = SerialConnection(args.serial, args.baud)
    else:
        connection = BLEConnection(address=args.ble or None, pin=args.pin)

    proxy = Proxy(connection)
    # A host of None makes asyncio open one socket per address family, so IPv6 works alongside IPv4.
    server = await asyncio.start_server(proxy.handle_client, args.listen, args.port)
    for sock in server.sockets:
        logger.info("Listening on %s", format_address(sock.getsockname()))
    async with server:
        await proxy.run_device()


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
