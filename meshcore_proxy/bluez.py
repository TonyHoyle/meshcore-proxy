import logging
import sys

logger = logging.getLogger("meshcore_proxy")


async def release_stale_link(address: str):
    """Drop a BlueZ link to the radio that no process is using any more.

    BlueZ keeps an LE link up after the process that opened it exits without
    disconnecting (a crash, SIGKILL). The companion firmware takes one
    connection and stops advertising while it has it, so bleak's scan for the
    address would never find the radio.
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus
    except ImportError:
        return

    try:
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    except Exception as exc:
        logger.debug("Cannot reach the system bus to check for a stale BLE link: %s", exc)
        return
    try:
        reply = await bus.call(
            Message(
                destination="org.bluez",
                path="/",
                interface="org.freedesktop.DBus.ObjectManager",
                member="GetManagedObjects",
            )
        )
        if reply.message_type == MessageType.ERROR:
            logger.debug("BlueZ object list unavailable: %s", reply.error_name)
            return
        for path, interfaces in reply.body[0].items():
            device = interfaces.get("org.bluez.Device1")
            if device is None:
                continue
            if device["Address"].value.upper() != address.upper() or not device["Connected"].value:
                continue
            logger.warning("BlueZ already holds a link to %s, releasing it", address)
            result = await bus.call(
                Message(destination="org.bluez", path=path, interface="org.bluez.Device1", member="Disconnect")
            )
            if result.message_type == MessageType.ERROR:
                logger.warning("Could not release the link to %s: %s", address, result.error_name)
    finally:
        bus.disconnect()
