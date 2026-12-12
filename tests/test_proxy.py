import asyncio
import unittest

from meshcore_proxy.proxy import Proxy


class FakeConnection:
    """Mimics meshcore's transports: one handle_rx task per frame, scripted replies per command code."""

    def __init__(self):
        self.replies: dict[int, list[list[bytes]]] = {}
        self.sent: list[bytes] = []
        self.reader = None
        self.disconnect_callback = None

    def set_reader(self, reader):
        self.reader = reader

    def set_disconnect_callback(self, callback):
        self.disconnect_callback = callback

    async def connect(self):
        return "fake"

    async def disconnect(self):
        pass

    async def send(self, frame):
        self.sent.append(frame)
        queued = self.replies.get(frame[0])
        if queued:
            for reply in queued.pop(0):
                self.receive(reply)
        elif frame[0] == 0x0A:
            self.receive(b"\x0a")

    def receive(self, frame):
        asyncio.get_running_loop().create_task(self.reader.handle_rx(frame))


def frame(payload: bytes) -> bytes:
    return b"<" + len(payload).to_bytes(2, "little") + payload


async def read_frame(reader) -> bytes:
    header = await asyncio.wait_for(reader.readexactly(3), 2)
    assert header[0] == 0x3E
    return await reader.readexactly(int.from_bytes(header[1:], "little"))


class ProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.radio = FakeConnection()
        self.proxy = Proxy(self.radio)
        self.server = await asyncio.start_server(self.proxy.handle_client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.device_task = asyncio.create_task(self.proxy.run_device())
        await asyncio.sleep(0)

    async def asyncTearDown(self):
        self.device_task.cancel()
        self.server.close()

    async def connect_client(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        self.addAsyncCleanup(self.close_writer, writer)
        await asyncio.sleep(0.05)
        return reader, writer

    @staticmethod
    async def close_writer(writer):
        writer.close()

    async def test_response_goes_only_to_requester_and_pushes_go_to_all(self):
        self.radio.replies[0x05] = [[b"\x09\x01\x02\x03\x04"]]
        a_reader, a_writer = await self.connect_client()
        b_reader, _ = await self.connect_client()

        a_writer.write(frame(b"\x05"))
        self.assertEqual(await read_frame(a_reader), b"\x09\x01\x02\x03\x04")

        self.radio.receive(b"\x82\xaa\xbb\xcc\xdd")
        self.assertEqual(await read_frame(a_reader), b"\x82\xaa\xbb\xcc\xdd")
        self.assertEqual(await read_frame(b_reader), b"\x82\xaa\xbb\xcc\xdd")

    def commands_sent(self):
        return [f[0] for f in self.radio.sent if f[0] != 0x0A]

    async def test_contact_list_is_routed_whole_before_next_command(self):
        self.radio.replies[0x05] = [[b"\x09time"]]
        a_reader, a_writer = await self.connect_client()
        b_reader, b_writer = await self.connect_client()

        # Two sockets give no ordering guarantee, so let A's command land first.
        a_writer.write(frame(b"\x04"))
        await asyncio.sleep(0.05)
        b_writer.write(frame(b"\x05"))
        for reply in (b"\x02\x02\x00\x00\x00", b"\x03c1", b"\x03c2"):
            self.radio.receive(reply)
        await asyncio.sleep(0.05)
        self.assertEqual(self.commands_sent(), [0x04])

        self.radio.receive(b"\x04\x00\x00\x00\x00")

        received = [await read_frame(a_reader) for _ in range(4)]
        self.assertEqual([f[0] for f in received], [0x02, 0x03, 0x03, 0x04])
        self.assertEqual(await read_frame(b_reader), b"\x09time")
        self.assertEqual(self.commands_sent(), [0x04, 0x05])

    async def test_waiting_messages_reach_every_client(self):
        a_reader, a_writer = await self.connect_client()
        b_reader, b_writer = await self.connect_client()
        self.radio.replies[0x0A] = [[b"\x10hello"], [b"\x11chan"], [b"\x0a"]]

        self.radio.receive(b"\x83")
        self.assertEqual(await read_frame(a_reader), b"\x83")
        self.assertEqual(await read_frame(b_reader), b"\x83")

        for reader, writer in ((a_reader, a_writer), (b_reader, b_writer)):
            for expected in (b"\x10hello", b"\x11chan", b"\x0a"):
                writer.write(frame(b"\x0a"))
                self.assertEqual(await read_frame(reader), expected)

    async def test_clients_are_dropped_when_radio_disconnects(self):
        reader, _ = await self.connect_client()

        await self.radio.disconnect_callback("serial_disconnect")

        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")

    async def test_bad_frame_marker_drops_client(self):
        reader, writer = await self.connect_client()

        writer.write(b"X\x01\x00\x05")

        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")


if __name__ == "__main__":
    unittest.main()
