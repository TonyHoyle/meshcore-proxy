# Protocol details

How meshcore-proxy talks to clients and to the radio, and how it shares one
radio between many clients. For installing and running it, see the
[README](README.md).

## Radio side

The proxy uses the transports from the [`meshcore`](https://pypi.org/project/meshcore/)
Python library: bleak for BLE, and pyserial-asyncio for USB. Pairing,
reconnect handling, and serial framing all come from that library. The radio
must run USB companion firmware for `--serial`, or BLE companion firmware for
`--ble`.

## TCP framing

The TCP listener speaks the same framing as MeshCore's WiFi companion
firmware, on the same default port, 5000:

- Client to radio: `<`, a little-endian 16-bit length, then the payload.
- Radio to client: `>`, a little-endian 16-bit length, then the payload.

Frames are limited to 300 bytes, the same limit the `meshcore` library's own
transports use. A bad marker or length closes the connection.

## WebSocket framing

The framing matches existing firmware that serves the companion protocol over
WebSocket, so web clients written for that firmware can connect to the proxy
unchanged. The two directions differ:

- Towards the radio, binary messages carry the TCP framing (`<`, length,
  payload) as a byte stream. A frame may span several messages, and a message
  may hold several frames, up to 64 KiB per message.
- Back to the client, each binary message is exactly one frame, with no `>`
  marker and no length.

Text messages are ignored, and bad framing closes the connection. While the
radio is unavailable, the proxy closes new connections with code 1013 (try
again later).

The listener speaks plain `ws://` only. If `--websocket-origin` is given, the
proxy rejects any browser whose `Origin` header is not on the list. Clients
outside a browser send no `Origin` header and are accepted, as they could
forge one anyway.

## Sharing one radio

The companion protocol was designed for a single app. WebSocket and TCP
clients share the radio on exactly the same terms, as follows.

### Commands

Commands go to the radio one at a time, and each response returns to the
client that sent the command. A command is complete after its single
response, with two exceptions:

- `GET_CONTACTS` completes on the end-of-contacts or error frame.
- `SYNC_SINCE` (code 62 with exactly a 4-byte timestamp), which some firmware
  adds, completes on its done or error frame. Code 62 with any other length
  is `SEND_CHANNEL_DATA`, which takes a single response.

A 12 second timeout keeps the queue moving if a response never arrives (for
example after `REBOOT`). A response that arrives when no command is waiting
is sent to every client.

### Pushes

Push frames (codes 0x80 and above: adverts, ACKs, login results, path updates,
and so on) go to every client.

### Received messages

The radio keeps a single queue that `SYNC_NEXT_MESSAGE` drains, so each
message would reach only whichever client synced first. Instead:

- The proxy drains the radio itself whenever the radio sends
  `PUSH_MSG_WAITING` (0x83), and whenever a client connects.
- It keeps a copy of each message for every connected client, and answers each
  client's `SYNC_NEXT_MESSAGE` from that client's copy. `SYNC_NEXT_MESSAGE`
  from a client never reaches the radio.
- After a drain, it sends `PUSH_MSG_WAITING` to every client that has messages
  waiting.
- Each client holds at most 256 unsynced messages. Older ones are dropped.
- If no client is connected, the proxy does not drain, so messages stay
  queued on the radio until one connects.

### Reconnecting clients

A companion holds messages while its app is away, and the proxy does the
same:

- It keeps a history of the last 256 messages it drained.
- When a client disconnects, the proxy records the oldest message that client
  had not synced.
- When a client next connects from the same host, the proxy queues for it
  every message in the history from that point on. That includes messages it
  left unsynced and messages drained while it was away.
- A client from a host the proxy has not seen gets only messages drained after
  it connects.

Clients are recognised by host address alone, since a reconnect comes from a
new port, and the protocol carries no client identity. As a result:

- Two apps on one host, or every browser behind a reverse proxy, count as one
  client. Whichever connects first after another left takes over its backlog.
- A client whose address changes (a new DHCP lease, for example) counts as
  new.
- The proxy remembers at most 64 hosts, forgetting the oldest beyond that.
- The history is held in memory, so restarting the proxy loses it. It survives
  the radio disconnecting, since the radio no longer holds those messages.

### Shared settings

Settings changes made by one client (name, radio parameters, channels,
contacts) affect every client. Other clients learn about them only when they
re-read.

### Radio disconnects

When the radio disconnects, every client is dropped, and new connections are
refused until the radio is back. Clients then start a fresh session against a
radio that may have rebooted.
