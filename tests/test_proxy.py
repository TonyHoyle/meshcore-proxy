import asyncio
import unittest

from websockets.asyncio.client import connect as connect_websocket
from websockets.asyncio.server import serve as serve_websocket
from websockets.exceptions import ConnectionClosed

from meshcore_proxy.proxy import WEBSOCKET_MESSAGE_LIMIT, Proxy


class FakeConnection:
    """Mimics meshcore's transports: one handle_rx task per frame, scripted replies per command code."""

    def __init__(self):
        self.replies: dict[int, list[list[bytes]]] = {}
        self.sent: list[bytes] = []
        self.reader = None
        self.disconnect_callback = None
        self.available = True

    def set_reader(self, reader):
        self.reader = reader

    def set_disconnect_callback(self, callback):
        self.disconnect_callback = callback

    async def connect(self):
        return "fake" if self.available else None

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
        self.websocket_server = await serve_websocket(
            self.proxy.handle_websocket, "127.0.0.1", 0, max_size=WEBSOCKET_MESSAGE_LIMIT
        )
        self.websocket_port = self.websocket_server.sockets[0].getsockname()[1]
        self.device_task = asyncio.create_task(self.proxy.run_device())
        await asyncio.sleep(0)

    async def asyncTearDown(self):
        self.device_task.cancel()
        self.server.close()
        self.websocket_server.close()

    async def connect_client(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        self.addAsyncCleanup(self.close_writer, writer)
        await asyncio.sleep(0.05)
        return reader, writer

    @staticmethod
    async def close_writer(writer):
        writer.close()

    async def connect_websocket(self):
        websocket = await connect_websocket(f"ws://127.0.0.1:{self.websocket_port}")
        self.addAsyncCleanup(websocket.close)
        await asyncio.sleep(0.05)
        return websocket

    @staticmethod
    async def receive(websocket) -> bytes:
        return await asyncio.wait_for(websocket.recv(), 2)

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

    async def test_sync_since_stream_goes_whole_to_requester(self):
        self.radio.replies[0x05] = [[b"\x09time"]]
        a_reader, a_writer = await self.connect_client()
        b_reader, b_writer = await self.connect_client()

        a_writer.write(frame(b"\x3e\x00\x00\x00\x00"))
        await asyncio.sleep(0.05)
        b_writer.write(frame(b"\x05"))
        for reply in (b"\x10one", b"\x11two"):
            self.radio.receive(reply)
        await asyncio.sleep(0.05)
        self.assertEqual(self.commands_sent(), [0x3E])

        self.radio.receive(b"\x3d")

        received = [await read_frame(a_reader) for _ in range(3)]
        self.assertEqual(received, [b"\x10one", b"\x11two", b"\x3d"])
        self.assertEqual(await read_frame(b_reader), b"\x09time")

    async def test_channel_data_sharing_sync_since_code_takes_one_response(self):
        self.radio.replies[0x3E] = [[b"\x06sent"]]
        self.radio.replies[0x05] = [[b"\x09time"]]
        reader, writer = await self.connect_client()

        writer.write(frame(b"\x3e\x00\x00\x00\x00\x01payload"))
        self.assertEqual(await read_frame(reader), b"\x06sent")
        writer.write(frame(b"\x05"))
        self.assertEqual(await read_frame(reader), b"\x09time")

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

    async def test_reconnecting_client_gets_messages_it_missed(self):
        a_reader, a_writer = await self.connect_client()
        b_reader, _ = await self.connect_client()
        self.radio.replies[0x0A] = [[b"\x10one"], [b"\x0a"], [b"\x10two"], [b"\x0a"]]
        self.radio.receive(b"\x83")
        self.assertEqual(await read_frame(a_reader), b"\x83")
        a_writer.write(frame(b"\x0a"))
        self.assertEqual(await read_frame(a_reader), b"\x10one")
        a_writer.close()
        await asyncio.sleep(0.05)

        self.radio.receive(b"\x83")
        self.assertEqual(await read_frame(b_reader), b"\x83")
        a_reader, a_writer = await self.connect_client()

        self.assertEqual(await read_frame(a_reader), b"\x83")
        for expected in (b"\x10two", b"\x0a"):
            a_writer.write(frame(b"\x0a"))
            self.assertEqual(await read_frame(a_reader), expected)

    async def test_unsynced_messages_survive_a_radio_reconnect(self):
        reader, _ = await self.connect_client()
        self.radio.replies[0x0A] = [[b"\x10one"], [b"\x0a"]]
        self.radio.receive(b"\x83")
        self.assertEqual(await read_frame(reader), b"\x83")

        await self.radio.disconnect_callback("serial_disconnect")
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        await asyncio.sleep(1.1)
        reader, writer = await self.connect_client()

        self.assertEqual(await read_frame(reader), b"\x83")
        writer.write(frame(b"\x0a"))
        self.assertEqual(await read_frame(reader), b"\x10one")

    async def test_clients_are_dropped_when_radio_disconnects(self):
        reader, _ = await self.connect_client()

        await self.radio.disconnect_callback("serial_disconnect")

        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")

    async def test_clients_are_dropped_when_proxy_stops(self):
        reader, _ = await self.connect_client()
        websocket = await self.connect_websocket()

        self.device_task.cancel()

        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        with self.assertRaises(ConnectionClosed):
            await self.receive(websocket)

    async def test_bad_frame_marker_drops_client(self):
        reader, writer = await self.connect_client()

        writer.write(b"X\x01\x00\x05")

        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")


    async def test_websocket_takes_framed_commands_and_returns_bare_frames(self):
        self.radio.replies[0x05] = [[b"\x09\x01\x02\x03\x04"]]
        websocket = await self.connect_websocket()

        await websocket.send(frame(b"\x05"))

        self.assertEqual(await self.receive(websocket), b"\x09\x01\x02\x03\x04")
        self.assertEqual(self.radio.sent[-1], b"\x05")

    async def test_pushes_reach_tcp_and_websocket_clients(self):
        reader, _ = await self.connect_client()
        websocket = await self.connect_websocket()

        self.radio.receive(b"\x82\xaa\xbb")

        self.assertEqual(await read_frame(reader), b"\x82\xaa\xbb")
        self.assertEqual(await self.receive(websocket), b"\x82\xaa\xbb")

    async def test_websocket_client_syncs_its_own_message_copy(self):
        reader, writer = await self.connect_client()
        websocket = await self.connect_websocket()
        self.radio.replies[0x0A] = [[b"\x10hello"], [b"\x0a"]]

        self.radio.receive(b"\x83")
        self.assertEqual(await read_frame(reader), b"\x83")
        self.assertEqual(await self.receive(websocket), b"\x83")

        for expected in (b"\x10hello", b"\x0a"):
            await websocket.send(frame(b"\x0a"))
            self.assertEqual(await self.receive(websocket), expected)
        writer.write(frame(b"\x0a"))
        self.assertEqual(await read_frame(reader), b"\x10hello")

    async def test_websocket_frames_may_span_and_share_messages(self):
        self.radio.replies[0x05] = [[b"\x09time"]]
        self.radio.replies[0x16] = [[b"\x0dinfo"]]
        websocket = await self.connect_websocket()
        commands = frame(b"\x05") + frame(b"\x16\x03")

        await websocket.send(commands[:2])
        await websocket.send(commands[2:])

        self.assertEqual(await self.receive(websocket), b"\x09time")
        self.assertEqual(await self.receive(websocket), b"\x0dinfo")

    async def test_websocket_text_message_is_ignored(self):
        self.radio.replies[0x05] = [[b"\x09time"]]
        websocket = await self.connect_websocket()

        await websocket.send("hello")
        await websocket.send(frame(b"\x05"))

        self.assertEqual(await self.receive(websocket), b"\x09time")

    async def test_bad_websocket_frame_marker_drops_client(self):
        websocket = await self.connect_websocket()

        await websocket.send(b"\x05")
        await websocket.send(b"\x00\x00")

        with self.assertRaises(ConnectionClosed):
            await self.receive(websocket)
        self.assertEqual(self.radio.sent, [b"\x0a"])

    async def test_websocket_clients_are_dropped_when_radio_disconnects(self):
        websocket = await self.connect_websocket()

        await self.radio.disconnect_callback("serial_disconnect")

        with self.assertRaises(ConnectionClosed):
            await self.receive(websocket)

    async def test_websocket_refused_while_radio_is_down(self):
        self.radio.available = False
        await self.radio.disconnect_callback("serial_disconnect")
        await asyncio.sleep(0.05)
        websocket = await connect_websocket(f"ws://127.0.0.1:{self.websocket_port}")

        with self.assertRaises(ConnectionClosed) as caught:
            await self.receive(websocket)
        self.assertEqual(caught.exception.rcvd.code, 1013)


if __name__ == "__main__":
    unittest.main()
