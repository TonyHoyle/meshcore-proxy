import asyncio
import logging
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger("meshcore_proxy")

FRAME_TO_RADIO = 0x3C
FRAME_FROM_RADIO = 0x3E
# Same ceiling meshcore's own serial and TCP transports enforce.
MAX_FRAME_SIZE = 300

CMD_GET_CONTACTS = 0x04
CMD_SYNC_NEXT_MESSAGE = 0x0A

RESP_ERROR = 0x01
RESP_CONTACT_END = 0x04
RESP_NO_MORE_MSGS = 0x0A
# Every frame the radio can answer CMD_SYNC_NEXT_MESSAGE with, apart from the terminators.
MESSAGE_RESPONSES = {0x07, 0x08, 0x10, 0x11, 0x1B}

PUSH_MIN = 0x80
PUSH_MSG_WAITING = 0x83

# Long enough for a stalled BLE write, which meshcore itself bounds at 10s.
COMMAND_TIMEOUT = 12.0
# A client that never syncs must not grow without limit; the radio's own offline queue is far smaller.
CLIENT_MESSAGE_LIMIT = 256
CLIENT_WRITE_BUFFER_LIMIT = 1024 * 1024


class ProtocolError(Exception):
    pass


async def read_client_frame(reader: asyncio.StreamReader) -> bytes:
    header = await reader.readexactly(3)
    if header[0] != FRAME_TO_RADIO:
        raise ProtocolError(f"bad frame marker 0x{header[0]:02x}")
    size = int.from_bytes(header[1:], "little")
    if size == 0 or size > MAX_FRAME_SIZE:
        raise ProtocolError(f"bad frame size {size}")
    return await reader.readexactly(size)


def format_address(sockaddr) -> str:
    host, port = sockaddr[:2]
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


class Client:
    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer
        self.name = format_address(writer.get_extra_info("peername"))
        self.messages: deque[bytes] = deque(maxlen=CLIENT_MESSAGE_LIMIT)

    def send_frame(self, frame: bytes):
        if self.writer.is_closing():
            return
        if self.writer.transport.get_write_buffer_size() > CLIENT_WRITE_BUFFER_LIMIT:
            logger.warning("%s is not reading, disconnecting it", self.name)
            self.writer.close()
            return
        self.writer.write(bytes([FRAME_FROM_RADIO]) + len(frame).to_bytes(2, "little") + frame)


@dataclass
class Command:
    client: Client | None  # None means the proxy's own message drain
    frame: bytes


class Proxy:
    """Shares one companion radio between any number of TCP clients.

    Commands are sent to the radio one at a time so that each response can be
    routed back to the client that asked for it. Pushes go to every client.

    The radio holds received messages in a single queue that CMD_SYNC_NEXT_MESSAGE
    consumes, so if clients synced directly each message would reach only one of
    them. Instead the proxy drains the radio itself and keeps a copy of every
    message for each connected client, answering their syncs locally.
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
            await self._device_lost.wait()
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
            client.writer.close()

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if not self._device_up:
            writer.close()
            return

        client = Client(writer)
        self._clients.add(client)
        logger.info("Client %s connected", client.name)
        self._request_drain()
        try:
            while True:
                frame = await read_client_frame(reader)
                self._commands.put_nowait(Command(client, frame))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except ProtocolError as exc:
            logger.warning("Client %s sent garbage: %s", client.name, exc)
        finally:
            self._clients.discard(client)
            writer.close()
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
            client.send_frame(client.messages.popleft())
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
        return True

    def _handle_drain_response(self, frame: bytes):
        if frame[0] in MESSAGE_RESPONSES:
            for client in self._clients:
                client.messages.append(frame)
            self._commands.put_nowait(Command(None, bytes([CMD_SYNC_NEXT_MESSAGE])))
            return

        self._draining = False
        for client in self._clients:
            if client.messages:
                client.send_frame(bytes([PUSH_MSG_WAITING]))

    def _broadcast(self, frame: bytes):
        for client in list(self._clients):
            client.send_frame(frame)
