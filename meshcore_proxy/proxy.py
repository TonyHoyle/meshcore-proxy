import asyncio
import logging
from collections import deque
from dataclasses import dataclass

from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed
from websockets.frames import CloseCode

logger = logging.getLogger("meshcore_proxy")

FRAME_TO_RADIO = 0x3C
FRAME_FROM_RADIO = 0x3E
# Same ceiling meshcore's own serial and TCP transports enforce.
MAX_FRAME_SIZE = 300

CMD_GET_CONTACTS = 0x04
CMD_SYNC_NEXT_MESSAGE = 0x0A
# A meshcomod extension. It shares its code with CMD_SEND_CHANNEL_DATA, and like the firmware
# the proxy tells them apart by length: SYNC_SINCE carries exactly a 4-byte timestamp.
CMD_SYNC_SINCE = 0x3E
SYNC_SINCE_FRAME_SIZE = 5

RESP_ERROR = 0x01
RESP_CONTACT_END = 0x04
RESP_NO_MORE_MSGS = 0x0A
RESP_SYNC_SINCE_DONE = 0x3D
# Every frame the radio can answer CMD_SYNC_NEXT_MESSAGE with, apart from the terminators.
MESSAGE_RESPONSES = {0x07, 0x08, 0x10, 0x11, 0x1B}

PUSH_MIN = 0x80
PUSH_MSG_WAITING = 0x83

# Long enough for a stalled BLE write, which meshcore itself bounds at 10s.
COMMAND_TIMEOUT = 12.0
# A client that never syncs must not grow without limit; the radio's own offline queue is far smaller.
CLIENT_MESSAGE_LIMIT = 256
# Hosts whose clients have disconnected and may come back for the messages they missed.
KNOWN_HOST_LIMIT = 64
CLIENT_WRITE_BUFFER_LIMIT = 1024 * 1024
# The same bound for WebSocket clients, counted in queued frames rather than bytes.
CLIENT_FRAME_BACKLOG = CLIENT_WRITE_BUFFER_LIMIT // MAX_FRAME_SIZE
# A WebSocket message may batch several frames, so it is not bounded by MAX_FRAME_SIZE.
WEBSOCKET_MESSAGE_LIMIT = 64 * 1024


class ProtocolError(Exception):
    pass


def parse_frame_header(header: bytes) -> int:
    if header[0] != FRAME_TO_RADIO:
        raise ProtocolError(f"bad frame marker 0x{header[0]:02x}")
    size = int.from_bytes(header[1:], "little")
    if size == 0 or size > MAX_FRAME_SIZE:
        raise ProtocolError(f"bad frame size {size}")
    return size


async def read_client_frame(reader: asyncio.StreamReader) -> bytes:
    size = parse_frame_header(await reader.readexactly(3))
    return await reader.readexactly(size)


def take_client_frame(buffer: bytearray) -> bytes | None:
    """Removes and returns the first whole frame in buffer, or None until one has arrived."""
    if len(buffer) < 3:
        return None
    size = parse_frame_header(buffer[:3])
    if len(buffer) < 3 + size:
        return None
    frame = bytes(buffer[3 : 3 + size])
    del buffer[: 3 + size]
    return frame


def format_address(sockaddr) -> str:
    host, port = sockaddr[:2]
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


class Client:
    def __init__(self, sockaddr):
        self.name = format_address(sockaddr)
        # A reconnecting client comes from a new port, so only its host can recognise it.
        self.host: str = sockaddr[0]
        # Each message with its position in the proxy's history.
        self.messages: deque[tuple[int, bytes]] = deque(maxlen=CLIENT_MESSAGE_LIMIT)

    def send_frame(self, frame: bytes):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


class TcpClient(Client):
    def __init__(self, writer: asyncio.StreamWriter):
        super().__init__(writer.get_extra_info("peername"))
        self.writer = writer

    def send_frame(self, frame: bytes):
        if self.writer.is_closing():
            return
        if self.writer.transport.get_write_buffer_size() > CLIENT_WRITE_BUFFER_LIMIT:
            logger.warning("%s is not reading, disconnecting it", self.name)
            self.writer.close()
            return
        self.writer.write(bytes([FRAME_FROM_RADIO]) + len(frame).to_bytes(2, "little") + frame)

    def close(self):
        self.writer.close()


class WebSocketClient(Client):
    """Follows meshcomod's WebSocket server, the only one there is to be compatible with.

    Towards the radio, binary messages carry the TCP framing as a byte stream, so a frame may
    span messages and a message may hold several. Back to the client, each binary message is
    one bare frame, with no marker or length.

    websockets only sends from a coroutine, and frames are routed from code that must not
    await, so a task drains a queue of them in order.
    """

    def __init__(self, websocket: ServerConnection):
        super().__init__(websocket.remote_address)
        self.websocket = websocket
        self._outgoing: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.pump = asyncio.create_task(self._pump())

    def send_frame(self, frame: bytes):
        if self.pump.done() or self.pump.cancelling():
            return
        if self._outgoing.qsize() > CLIENT_FRAME_BACKLOG:
            logger.warning("%s is not reading, disconnecting it", self.name)
            # The pump is stuck in send(), so it would never reach a close marker.
            self.pump.cancel()
            return
        self._outgoing.put_nowait(frame)

    def close(self):
        self._outgoing.put_nowait(None)

    async def _pump(self):
        try:
            while (frame := await self._outgoing.get()) is not None:
                await self.websocket.send(frame)
        except ConnectionClosed:
            pass


@dataclass
class Command:
    client: Client | None  # None means the proxy's own message drain
    frame: bytes


class Proxy:
    """Shares one companion radio between any number of TCP and WebSocket clients.

    Commands are sent to the radio one at a time so that each response can be
    routed back to the client that asked for it. Pushes go to every client.

    The radio holds received messages in a single queue that CMD_SYNC_NEXT_MESSAGE
    consumes, so if clients synced directly each message would reach only one of
    them. Instead the proxy drains the radio itself and keeps a copy of every
    message for each connected client, answering their syncs locally.

    A companion holds messages for its app while the app is away. The proxy does the
    same: it keeps a history of drained messages and, when a client reconnects from a
    host it has seen, gives it every message it had not synced before it left.
    """

    def __init__(self, connection):
        self._connection = connection
        connection.set_reader(self)
        connection.set_disconnect_callback(self._on_device_disconnect)
        self._clients: set[Client] = set()
        self._commands: asyncio.Queue[Command] = asyncio.Queue()
        self._in_flight: Command | None = None
        self._response_done = asyncio.Event()
        self._device_up = False
        self._device_lost = asyncio.Event()
        self._draining = False
        # Kept across radio reconnects: the radio no longer holds these messages.
        self._history: deque[tuple[int, bytes]] = deque(maxlen=CLIENT_MESSAGE_LIMIT)
        self._next_message = 0
        # Per host, the position in the history of the first message its last client had not synced.
        self._resume_points: dict[str, int] = {}

    async def run_device(self):
        delay = 1
        while True:
            try:
                info = await self._connection.connect()
            except Exception as exc:
                logger.warning("Companion connection failed: %s", exc)
                info = None
            if info is None:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
                continue

            delay = 1
            logger.info("Connected to companion %s", info)
            self._device_lost.clear()
            self._device_up = True
            dispatcher = asyncio.create_task(self._dispatch_commands())
            try:
                await self._device_lost.wait()
            finally:
                # Also on shutdown: since Python 3.12 a TCP server waits for its connections to
                # close before it does, so clients left open would stall the stop indefinitely.
                dispatcher.cancel()
                self._reset_after_device_loss()
            try:
                await self._connection.disconnect()
            except Exception as exc:
                logger.debug("Companion teardown failed: %s", exc)

    async def _on_device_disconnect(self, reason: str):
        logger.warning("Companion disconnected: %s", reason)
        self._device_lost.set()

    def _reset_after_device_loss(self):
        # Clients hold state (contacts, self info) learned from this session, so
        # make them reconnect and start again rather than carry on against a radio that may have rebooted.
        self._device_up = False
        self._in_flight = None
        self._draining = False
        self._commands = asyncio.Queue()
        for client in self._clients:
            client.close()

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if not self._device_up:
            writer.close()
            return

        client = TcpClient(writer)
        self._attach(client)
        try:
            while True:
                frame = await read_client_frame(reader)
                self._commands.put_nowait(Command(client, frame))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except ProtocolError as exc:
            logger.warning("Client %s sent garbage: %s", client.name, exc)
        finally:
            self._detach(client)

    async def handle_websocket(self, websocket: ServerConnection):
        if not self._device_up:
            await websocket.close(CloseCode.TRY_AGAIN_LATER, "radio unavailable")
            return

        client = WebSocketClient(websocket)
        self._attach(client)
        reading = asyncio.create_task(self._read_websocket(client))
        try:
            # The pump ends when the proxy closes the client; returning lets websockets close the connection.
            await asyncio.wait({reading, client.pump}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            reading.cancel()
            client.pump.cancel()
            self._detach(client)

    async def _read_websocket(self, client: WebSocketClient):
        buffer = bytearray()
        try:
            async for message in client.websocket:
                if isinstance(message, str):
                    # meshcomod skips text messages too, so a client written for it may send them.
                    logger.debug("Client %s sent a text message, ignoring it", client.name)
                    continue
                buffer += message
                while (frame := take_client_frame(buffer)) is not None:
                    self._commands.put_nowait(Command(client, frame))
        except ConnectionClosed:
            pass
        except ProtocolError as exc:
            logger.warning("Client %s sent garbage: %s", client.name, exc)

    def _attach(self, client: Client):
        # Popped, so a second client from the same host connecting meanwhile does not get them as well.
        resume = self._resume_points.pop(client.host, None)
        if resume is not None:
            client.messages.extend(entry for entry in self._history if entry[0] >= resume)
        self._clients.add(client)
        logger.info("Client %s connected", client.name)
        self._request_drain()

    def _detach(self, client: Client):
        self._clients.discard(client)
        client.close()
        self._resume_points[client.host] = client.messages[0][0] if client.messages else self._next_message
        if len(self._resume_points) > KNOWN_HOST_LIMIT:
            del self._resume_points[next(iter(self._resume_points))]
        logger.info("Client %s disconnected", client.name)

    async def _dispatch_commands(self):
        while True:
            command = await self._commands.get()
            if not self._should_send(command):
                continue
            if command.client is not None and command.frame[0] == CMD_SYNC_NEXT_MESSAGE:
                self._answer_sync(command.client)
                continue

            self._in_flight = command
            self._response_done.clear()
            await self._connection.send(command.frame)
            try:
                await asyncio.wait_for(self._response_done.wait(), COMMAND_TIMEOUT)
            except TimeoutError:
                logger.warning("No response to command 0x%02x", command.frame[0])
                self._in_flight = None
                if command.client is None:
                    self._draining = False

    def _should_send(self, command: Command) -> bool:
        if command.client is None:
            if not self._clients:
                self._draining = False
                return False
            return True
        return command.client in self._clients

    def _answer_sync(self, client: Client):
        if client.messages:
            client.send_frame(client.messages.popleft()[1])
        else:
            client.send_frame(bytes([RESP_NO_MORE_MSGS]))

    def _request_drain(self):
        if self._draining or not self._clients:
            return
        self._draining = True
        self._commands.put_nowait(Command(None, bytes([CMD_SYNC_NEXT_MESSAGE])))

    async def handle_rx(self, frame: bytes):
        # The transports start one task per frame, in arrival order. This body
        # must not await, or frames could be routed out of order.
        if not frame:
            return
        code = frame[0]
        if code == PUSH_MSG_WAITING:
            self._request_drain()
            return
        if code >= PUSH_MIN:
            self._broadcast(frame)
            return

        command = self._in_flight
        if command is None:
            logger.debug("Unsolicited response 0x%02x, broadcasting", code)
            self._broadcast(frame)
            return

        if command.client is None:
            self._handle_drain_response(frame)
        elif command.client in self._clients:
            command.client.send_frame(frame)

        if self._is_final_response(command, code):
            self._in_flight = None
            self._response_done.set()

    @staticmethod
    def _is_final_response(command: Command, code: int) -> bool:
        if command.frame[0] == CMD_GET_CONTACTS:
            return code in (RESP_CONTACT_END, RESP_ERROR)
        if command.frame[0] == CMD_SYNC_SINCE and len(command.frame) == SYNC_SINCE_FRAME_SIZE:
            return code in (RESP_SYNC_SINCE_DONE, RESP_ERROR)
        return True

    def _handle_drain_response(self, frame: bytes):
        if frame[0] in MESSAGE_RESPONSES:
            entry = (self._next_message, frame)
            self._next_message += 1
            self._history.append(entry)
            for client in self._clients:
                client.messages.append(entry)
            self._commands.put_nowait(Command(None, bytes([CMD_SYNC_NEXT_MESSAGE])))
            return

        self._draining = False
        for client in self._clients:
            if client.messages:
                client.send_frame(bytes([PUSH_MSG_WAITING]))

    def _broadcast(self, frame: bytes):
        for client in list(self._clients):
            client.send_frame(frame)
