"""A PSX router connection class."""

import asyncio
import collections
import ipaddress
import logging
import secrets
import time
import traceback
import socket

NOACCESS_ACCESS_LEVEL = 'noaccess'

# Name sources that take priority over fallback names set during access checks.
# A name announced by the client itself always wins over config/session-password defaults.
_AUTHORITATIVE_NAME_SOURCES = ('name message', 'FRDP IDENT', 'FRDP CLIENTINFO')

# The correct separator
PSX_PROTOCOL_SEPARATOR = b'\r\n'
PSX_PROTOCOL_SEPARATOR_LENGTH = len(PSX_PROTOCOL_SEPARATOR)


# All supported separators
SUPPORTED_PROTOCOL_SEPARATORS = (b'\r\n', b'\n\r', b'\r', b'\n')


class ConnectionException(Exception):  # pylint: disable=too-few-public-methods
    """A custom exception."""


class ConnectionClosed(ConnectionException):  # pylint: disable=too-few-public-methods
    """A custom exception."""


class Connection():  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """A connection to the PSX router."""

    def __init__(self, reader, writer, router):  # pylint: disable=too-many-statements
        """Initialize the instance."""
        self.logger = logging.getLogger(__name__)
        # Reference to main router object
        self.router = router

        self.reader = reader
        self.writer = writer

        # Set TCP_NODELAY. Why: not setting this means Nagle's
        # algorithm is active on all connections. For a PSX protocol
        # router forwarding small key=value\r\n messages, Nagle's is
        # actively harmful: it delays transmission whenever there's
        # unacknowledged data in flight, which for this workload is
        # almost always.
        sock = writer.transport.get_extra_info('socket')
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass    # already closed (e.g. connected as we shut down): reads will fail

        self.last_line_type = None

        self.upstream = False
        self.client_id = None

        # (ip, port) tuple - a unique identifier for the connection
        self.peername = writer.get_extra_info('peername')
        self.ip = self.peername[0]
        self.port = self.peername[1]

        # Connection time
        self.connected_at = time.perf_counter()
        # When a welcome reset last restarted the post-connect quarantine
        # (-inf = never; see Rules.post_connect_quarantine())
        self.quarantine_restarted_at = float("-inf")
        # Variable -> how often the quarantine gave this client the
        # network's value back (see Rules.quarantine_restore())
        self.quarantine_restores = {}
        # When this client's last welcome finished, and whether the
        # automatic welcome reset has been done (see
        # Frankenrouter._housekeeping_auto_reset_clients())
        self.welcome_done_at = None
        self.auto_reset_done = False
        # When this client's first welcome finished, and whether it then
        # behaved like a PSX main client (see Rules.detect_psx_main_client())
        self.first_welcome_done_at = None
        self.looks_like_psx_main = False

        # Set to True if the connection is being closed
        self.is_closing = False

        # We set this to true when we close the connection from inside
        # the class, then the router can detect that and remove the
        # connection from its list.
        self.closed = False
        # Set to True once we have printed one warning
        self.closed_warned = False

        self.display_name = 'unknown connection'
        self.display_name_source = 'new connection'

        self.client_provided_id = None
        self.client_provided_display_name = None

        # Frankenrouter.stale_traffic_fix(): this client's StaleTrafficFilter, if it gets one
        self.stale_traffic = None

        self.simulator_name = 'unknown sim'
        self.router_name = 'unknown router'
        self.uuid = None

        # Traffic counters
        self.messages_sent = 0
        self.messages_received = 0
        self.bytes_sent = 0
        self.bytes_received = 0

        # When this connection last sent TfcPos (Qs450), and when one was
        # dropped as not from the traffic master (see get_errors())
        self.traffic_times = collections.deque(maxlen=20)
        self.traffic_dropped_times = collections.deque(maxlen=20)

        # Set to true if the connection is to another frankenrouter
        self.is_frankenrouter = False

        # Set by FRDP NO_QUARANTINE: this client's writes skip the
        # post-connect quarantine (test tools that load a situ at once)
        self.no_quarantine = False

        # Set to true once this connection has sent FRDP SUBSCRIBE (see
        # rules.py's handle_addon_frankenrouter_subscribe()). Grants
        # receipt of FRDP broadcasts (ROUTERINFO/SHAREDINFO/SIMEVENTS)
        # to a plain addon without making it a full FRDP peer
        # (is_frankenrouter) - it is not FRDP-pinged and none of the
        # router-to-router-only behavior elsewhere in rules.py applies.
        self.frdp_subscribed = False

        # FRDP PING
        # ID of the last FRDP PING sent
        self.frdp_ping_request_id = None
        # Timestamp of last sent FRDP PING
        self.frdp_ping_sent = None
        # List of the most recent FRDP PING RTTs
        self.frdp_ping_rtts = []

        # Last ACCESS_LEVEL value sent to this client (None = never sent)
        self.frdp_last_sent_access_level = None

        # True if we have sent an FRDP IDENT message already
        self.frdp_ident_sent = False

        # Statistics buffer for write performance
        self.message_write_times = collections.deque(maxlen=100)

        # Batch write buffer: when buffering=True, to_stream() accumulates
        # encoded lines here instead of calling writer.write() directly.
        # flush_write_buffer() then does a single writer.write() for the batch.
        self._write_buffer: list[bytes] = []
        self.buffering: bool = False

        # Generic stats buffer (dict keyed by time, second resolution for 1s buckets)
        # We purge this data in the housekeeping function
        self.received_stats = {}
        self.sent_stats = {}

    async def to_stream(self, line, log=True, drain=False):  # pylint: disable=too-many-branches,too-many-statements
        """Write data to a stream and optionally to a log file.

        Also update traffic counters.
        """
        t_start = time.perf_counter()
        if line is None:
            self.logger.critical("Not sending message=None to stream")
            return False
        linelen = len(line)
        if linelen <= 2:
            self.logger.critical("Dropping too-short message: %s", line)
            return False
        if self.closed:
            if self.closed_warned:
                self.logger.debug("Cannot send to closed connection %s", self.peername)
            else:
                self.logger.info("Cannot send to closed connection %s", self.peername)
                self.closed_warned = True
            return False
        try:
            encoded = line.encode() + PSX_PROTOCOL_SEPARATOR
            if self.buffering and not drain:
                self._write_buffer.append(encoded)
            else:
                # Check if the client buffer is growing too much
                if (
                        self.writer.transport.get_write_buffer_size() >
                        self.router.config.performance.write_buffer_critical_limit
                ):
                    self.logger.warning(
                        "Write buffer %d > %d for %s",
                        self.writer.transport.get_write_buffer_size(),
                        self.router.config.performance.write_buffer_critical_limit,
                        self.peername
                    )
                self.writer.write(encoded)
                if drain:
                    await self.writer.drain()
        except ConnectionError as exc:
            self.logger.info(
                "Got %s on write to %s/%s, closing connection",
                type(exc).__name__,
                self.client_id, self.peername
            )
            await self.close(clean=False)
            return False
        except Exception:  # pylint: disable=broad-exception-caught
            msg = f"Unhandled exception: {traceback.format_exc()}"
            if self.router.config.identity.stop_minded:
                raise SystemExit(f"{msg}\nRouter is stop-minded so shutting down now")  # pylint: disable=raise-missing-from
            self.logger.critical("%s\nRouter is go-minded so trying to continue", msg)

        t_send = time.perf_counter() - t_start
        self.messages_sent += 1
        self.bytes_sent += linelen + PSX_PROTOCOL_SEPARATOR_LENGTH
        if log:
            if self.upstream:
                self.router.log_traffic(line, inbound=False)
            else:
                self.router.log_traffic(line, endpoints=[self.client_id], inbound=False)

        # Add to bucket
        now = int(time.time())
        if now not in self.sent_stats:
            self.sent_stats[now] = {'sent_messages': 0, 'sent_bytes': 0}
        bucket = self.sent_stats[now]
        bucket['sent_messages'] += 1
        bucket['sent_bytes'] += linelen + PSX_PROTOCOL_SEPARATOR_LENGTH

        # Update stats for this connection
        self.message_write_times.append(t_send)
        # Update stats for the router as a whole
        self.router.message_write_times.append(t_send)
        # Add message to bucket for this second
        if len(self.router.writes_counter) == 0:
            self.router.writes_counter.appendleft({
                'second': now,
                'count': 0
            })
        elif self.router.writes_counter[0]['second'] != now:
            self.router.writes_counter.appendleft({
                'second': now,
                'count': 0
            })
        self.router.writes_counter[0]['count'] += 1
        return True

    def flush_write_buffer(self) -> None:
        """Flush all buffered data to the transport as a single write call."""
        if self._write_buffer and not self.closed:
            self.writer.write(b''.join(self._write_buffer))
        self._write_buffer.clear()
        self.buffering = False

    async def read_line_from_stream(self):
        r"""Read a single PSX message line from the stream.

        Handle all possble combinations of newline:

        Normal stream:
        Qi123=12\r\n
        Qi124=13\r\n

        But we can also get streams with any combination of \r and \n...

        And apparently some addons add some NULL bytes in their
        traffic. For now, we simply filter that out. Example from an
        MCP 'Qi33= 073\x00\r'
        """
        if self.closed:
            if self.closed_warned:
                self.logger.debug("Cannot read from closed connection %s", self.peername)
            else:
                self.logger.info("Cannot read from closed connection %s", self.peername)
                self.closed_warned = True
            return None
        try:
            data = await self.reader.readuntil(SUPPORTED_PROTOCOL_SEPARATORS)
        except asyncio.IncompleteReadError as exc:
            # If we reached EOL before a separator was found, this
            # happens, and we should return None
            self.logger.info("readuntil returned IncompleteReadError, probably disconnect")
            raise ConnectionClosed from exc
        except (ConnectionError, OSError) as exc:
            self.logger.info("readuntil returned %s, probably disconnect", exc)
            raise ConnectionClosed from exc
        except asyncio.LimitOverrunError as exc:
            # The offending bytes are left in the stream's internal
            # buffer (readuntil() doesn't consume them on this error), so
            # unlike the generic case below, simply logging and
            # continuing would have the very next call hit this exact
            # same error again -- letting a peer that sends data with no
            # line separator spin this connection's read loop at ~100%
            # CPU forever, one critical log line per iteration. Close the
            # connection instead; it's not a valid PSX client either way.
            self.logger.warning(
                "readuntil() got %d bytes without finding a line separator "
                "from %s -- closing the connection", exc.consumed, self.peername)
            self.writer.close()
            self.closed = True
            raise ConnectionClosed from exc
        except Exception as exc:  # pylint: disable=broad-exception-caught
            msg = f"Unhandled exception: {traceback.format_exc()}"
            if self.router.config.identity.stop_minded:
                raise SystemExit(f"{msg}\nRouter is stop-minded so shutting down now")  # pylint: disable=raise-missing-from
            self.logger.critical("%s\nRouter is go-minded so trying to continue", msg)
            return None

        self.logger.debug("readuntil returned: %s", data)

        if b'\x00' in data:
            self.logger.warning("Stripping away NULL byte from %s", data)
            data = data.replace(b'\x00', b'')

        if data.startswith(b'\xef\xbb\xbf'):
            self.logger.warning("Stripping UTF-8 BOM from message (addon bug)")
            data = data[3:]

        # Remove any newline components from the end of the string
        data_no_newline = data.replace(b'\n', b'').replace(b'\r', b'')
        self.logger.debug("with newlines removed: %s", data_no_newline)
        if data_no_newline == b'':
            # If the message is e.g Qi123=456\r\n, we will first get
            # Qi123=456\r and then \n. So an empty separator can be ignored.
            self.logger.debug("returning None")
            return None
        # Now add the correct newline and return
        retval = data_no_newline + PSX_PROTOCOL_SEPARATOR
        self.logger.debug("returning: %s", retval)
        return retval

    def from_stream(self, line):
        """Log data read from stream."""
        self.messages_received += 1
        self.bytes_received += len(line) + PSX_PROTOCOL_SEPARATOR_LENGTH

        now = int(time.time())
        if now not in self.received_stats:
            self.received_stats[now] = {'received_messages': 0, 'received_bytes': 0}
        bucket = self.received_stats[now]
        bucket['received_messages'] += 1
        bucket['received_bytes'] += len(line) + PSX_PROTOCOL_SEPARATOR_LENGTH

        if self.upstream:
            self.router.log_traffic(line)
        else:
            self.router.log_traffic(line, endpoints=[self.client_id])

    async def close(self, clean=True):
        """Close a server connection and remove server data."""
        if clean:
            self.flush_write_buffer()  # send any buffered data first
        else:
            self._write_buffer.clear()
            self.buffering = False
        try:
            if clean:
                await self.to_stream("exit")  # buffering=False now, writes directly
                await asyncio.sleep(0.5)
            self.writer.close()
            await self.writer.wait_closed()
        except OSError as exc:
            # ConnectionError and the like; on Windows a connection that
            # timed out is a plain OSError (WinError 121) here
            self.logger.warning("Exception when closing: %s", exc)
        except Exception:  # pylint: disable=broad-exception-caught
            msg = f"Unhandled exception: {traceback.format_exc()}"
            if self.router.config.identity.stop_minded:
                raise SystemExit(f"{msg}\nRouter is stop-minded so shutting down now")  # pylint: disable=raise-missing-from
            self.logger.critical("%s\nRouter is go-minded so trying to continue", msg)

        self.closed = True


class ClientConnection(Connection):  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """A connection to the PSX router."""

    def __init__(self, reader, writer, router):
        """Initialize the instance."""
        super().__init__(reader, writer, router)
        self.access_level = NOACCESS_ACCESS_LEVEL

        # The client ID generated by the router
        self.client_id = None

        self.display_name = 'unknown client'

        # Set to true if the client has requested nolong
        self.nolong = False

        # None (default) means "send everything" -- once the client has
        # sent a "notify=Qxxx;Qyyy;" line, set to a frozenset of exactly
        # the keywords it should ever receive (see
        # Frankenrouter.client_broadcast() and Rules.handle_notify()).
        self.notify_keywords = None

        # True if the client has been sent the welcome message
        self.welcome_sent = False
        # We keep track of welcome keywords sent so to this client
        self.welcome_keywords_sent = set()
        # Is the client waiting for the requested START keywords to arrive?
        self.waiting_for_start_keywords = False

        # perf_counter() timestamp of the last time this connection sent us
        # a "start" keyword to relay upstream. Used for chained
        # frankenrouters: unlike a plain client, we don't get an explicit
        # waiting_for_start_keywords signal for them, so client_broadcast()
        # uses freshness of this instead to decide whether a private START
        # response from upstream should be forwarded to it. See rules.py's
        # handle_start() and START_PRIVATE_WINDOW_S.
        self.last_start_relayed_at = 0.0

        # Queue of messages we need to send after the client has been
        # welcomed.
        self.messages_to_send_after_welcome = []

        self.pause_forwarding = False

        # List of variables this client has send demand= for
        self.demands = set()

        # Nonce sent to this client in AUTH_CHALLENGE; used to verify HMAC AUTH
        self.auth_nonce = None

        # Increase the write buffer a bit to fit a PSX welcome message
        self.writer.transport.set_write_buffer_limits(high=1048576, low=524288)

    def has_access(self):
        """Return true if client has access."""
        if self.access_level != NOACCESS_ACCESS_LEVEL:
            return True
        return False

    def can_write(self):
        """Return true if client has access."""
        if self.access_level == 'full':
            return True
        return False

    def update_access_level(self, client_password=None):  # pylint: disable=too-many-branches,too-many-statements
        """Get the access level for connecting client."""

        def set_level(access):
            name_announced = self.display_name_source in _AUTHORITATIVE_NAME_SOURCES
            if access is None:
                self.logger.info("Setting %s for %s", NOACCESS_ACCESS_LEVEL, self.peername)
                self.access_level = NOACCESS_ACCESS_LEVEL
                if not name_announced:
                    self.display_name = 'auth pending'
                    self.display_name_source = 'new connection'
            else:
                self.logger.info("Setting %s for %s", access.level, self.peername)
                self.access_level = access.level
                if not name_announced:
                    self.display_name = access.display_name
                    self.display_name_source = 'access config'

        client_ip = ipaddress.ip_address(self.ip)
        self.logger.info(
            "Checking access level for client %s. ip=%s, password given=%s",
            self.peername, client_ip, client_password is not None)
        for access in self.router.config.access:
            # 1: check password and IP
            valid_password = False
            if access.match_password is not None:
                if (
                    client_password is not None and
                    secrets.compare_digest(
                        access.match_password.encode(), client_password.encode())
                ):
                    self.logger.info("Matching password")
                    valid_password = True

            valid_ip = False
            matching_network = None
            if access.match_ip is not None:
                for elem in access.match_ip:
                    if elem == 'ANY':
                        valid_ip = True
                        matching_network = elem
                    else:
                        network = ipaddress.ip_network(elem)
                        # Unwrap IPv4-mapped IPv6 (e.g. ::ffff:192.168.1.1) so it
                        # matches against IPv4 rules in the config.
                        cmp_ip = client_ip
                        if (client_ip.version == 6 and
                                client_ip.ipv4_mapped is not None and
                                network.version == 4):
                            cmp_ip = client_ip.ipv4_mapped
                        if cmp_ip.version == network.version and cmp_ip in network:
                            self.logger.info("Match: %s in %s", client_ip, network)
                            valid_ip = True
                            matching_network = network

            self.logger.debug("Checking against %s, valid_password=%s, valid_ip=%s",
                              access, valid_password, valid_ip)

            if access.match_ip is not None and access.match_password is None:
                # Only IP match required
                if valid_ip:
                    self.logger.info("Access level %s granted based on IP match - %s in %s",
                                     access.level, client_ip, matching_network)
                    set_level(access)
                    return

            if access.match_password is not None and access.match_ip is None:
                # Only password match required
                if valid_password:
                    self.logger.info("Access level %s granted based on password match",
                                     access.level)
                    set_level(access)
                    return

            # require both to match
            if valid_password and valid_ip:
                self.logger.info(
                    "Access level %s granted based on IP+password - %s in %s, password matched",
                    access.level, client_ip, matching_network)
                set_level(access)
                return

        # No match for config rules; check runtime session passwords
        if (
            client_password is not None and
            self.router.session_password is not None and
            secrets.compare_digest(
                self.router.session_password.encode(), client_password.encode())
        ):
            self.logger.info("Access level full granted based on session password")
            self.access_level = 'full'
            if self.display_name_source not in _AUTHORITATIVE_NAME_SOURCES:
                self.display_name = 'SESSIONPWD'
                self.display_name_source = 'session password'
            return
        if (
            client_password is not None and
            self.router.observer_session_password is not None and
            secrets.compare_digest(
                self.router.observer_session_password.encode(), client_password.encode())
        ):
            self.logger.info("Access level observer granted based on observer session password")
            self.access_level = 'observer'
            if self.display_name_source not in _AUTHORITATIVE_NAME_SOURCES:
                self.display_name = 'OBSERVER'
                self.display_name_source = 'observer session password'
            return
        # No match for any rule, deny access
        set_level(None)


class UpstreamConnection(Connection):  # pylint: disable=too-few-public-methods
    """A connection to an upstream router or PSX main server."""

    def __init__(self, reader, writer, router):
        """Initialize the instance."""
        super().__init__(reader, writer, router)

        self.upstream = True

        # Access level granted by the upstream router ('crew', 'observer', 'unknown')
        self.access_level = 'unknown'

        # True if we have sent an FRDP AUTH upstream
        self.frdp_auth_sent = False

        # Nonce received from upstream in AUTH_CHALLENGE; None until received
        self.auth_nonce = None
