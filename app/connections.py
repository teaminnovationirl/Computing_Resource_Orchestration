"""The registry of connections (slice C-1a, docs/plans/C-1a.md; D-254, D-255, D-346): which connection gets a place,
whose place is taken when a cap is reached, and how many bytes wait for readers. No socket and no timer here: app/edge.py
tells it where each connection stands, and it answers by calling the cut() that came with the place.

Everything runs on the event loop's thread, so there is no lock. Every step is O(1): the orders are OrderedDicts, since a
plain dict looks through the gaps that its deleted first entries leave each time its oldest entry is asked for.

A connection can be taken while its request is still arriving (a silent one, an idle one and a body still on its way
included) or while its reader lets bytes wait. Both stand in one line, and the one that began first goes first (D-351): with
the paused ones behind, a client holding unread answers at a full cap left only the newest connections to take, whose
requests were on their way. A request the app is handling, an upload's body and a live socket are never taken.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from app.e4_monitoring.uploads import UPLOAD_S

# The caps: 300 students behind one address, each with 6 ordinary connections (what a browser opens) and up to 3 live
# sockets (the hub's limit), make 2,700; 1,000 places stay for the other addresses.
CONNECTIONS_AN_ADDRESS: Final = 3000
CONNECTIONS_MAX: Final = 4000
REFUSALS_MAX: Final = 64                    # refused connections being told so, beside the caps
HEAD_S: Final = 10.0                        # a request's head, from the open or from its first byte
HEAD_MAX: Final = 16 * 1024                 # a head's bytes
BODY_S: Final = 10.0                        # a JSON body; also what still arrives after an early answer
UPLOAD_BODY_S: Final = UPLOAD_S + HEAD_S    # an upload's body: E4's own deadline answers first (130 s)
KEEPALIVE_S: Final = 5.0                    # an idle connection between two requests
WRITE_HIGH: Final = 16 * 1024               # unread bytes past which the app is made to wait
PAUSED_S: Final = 60.0                      # a pause during which not one piece is read
PAUSED_MAX: Final = 256 * 1024 * 1024       # bytes held for HTTP answers on their way, over all connections
PIECE: Final = 64 * 1024                    # an answer leaves in pieces of this size
WS_BUFFER_MAX: Final = 256 * 1024           # unread bytes of one live socket
WS_WAITING_MAX: Final = 16                  # messages, or pieces of an unfinished one, waiting for the app
WS_FRAMES_PER_S: Final = 100                # frames of any kind from one live socket
WS_SLICE: Final = 4 * 1024                  # bytes given to the WebSocket parser at once
ACCEPTS: Final = 64                         # accepts outstanding at once (Windows)
TCP_USER_TIMEOUT_S: Final = 75              # unacknowledged bytes (Linux); past PAUSED_S, which cuts first
SEND_BUFFER: Final = 64 * 1024              # the kernel's send buffer of a connection (Linux)


@dataclass(frozen=True)
class Limits:
    """The edge's numbers in one place; tests shorten them."""
    connections_an_address: int = CONNECTIONS_AN_ADDRESS
    connections_max: int = CONNECTIONS_MAX
    refusals_max: int = REFUSALS_MAX
    head_s: float = HEAD_S
    head_max: int = HEAD_MAX
    body_s: float = BODY_S
    upload_body_s: float = UPLOAD_BODY_S
    keepalive_s: float = KEEPALIVE_S
    write_high: int = WRITE_HIGH
    paused_s: float = PAUSED_S
    paused_max: int = PAUSED_MAX
    piece: int = PIECE
    ws_buffer_max: int = WS_BUFFER_MAX
    ws_waiting_max: int = WS_WAITING_MAX
    ws_frames_per_s: int = WS_FRAMES_PER_S
    ws_slice: int = WS_SLICE
    accepts: int = ACCEPTS
    tcp_user_timeout_s: int = TCP_USER_TIMEOUT_S
    send_buffer: int = SEND_BUFFER


@dataclass
class EdgeStats:
    """Counts since the start, and what is there now (open, held). A connection being refused is in refused, not in
    open."""
    open: int = 0
    open_max: int = 0
    admitted: int = 0
    taken: int = 0              # cut to make room at a cap
    refused: int = 0            # answered 503 at a cap with nothing to take
    head_timeouts: int = 0
    silent: int = 0             # closed at HEAD_S without having sent a byte: a browser's spare connection
    body_timeouts: int = 0
    heads_too_large: int = 0
    pipelined: int = 0          # closed after an answer because a second request came before its end
    trailers: int = 0
    paused_cut: int = 0         # PAUSED_S without a piece read
    closing_cut: int = 0        # the same, once closing
    buffer_cut: int = 0         # the budget of unread answers, or a live socket's own
    ws_floods: int = 0          # more frames or messages than a page sends, or any before its handshake is answered
    drained: int = 0            # early answers after which the rest of the body was read and dropped
    accept_failures: int = 0
    held: int = 0               # bytes held for HTTP answers on their way
    held_max: int = 0


class Place:
    """One connection in the registry. cut(reason) ends it: the registry calls it once the place is no longer counted."""

    __slots__ = ("key", "cut", "refused", "rest", "buffered", "open", "live", "waits")

    def __init__(self, key: str, cut: Callable[[str], None]) -> None:
        self.key = key            # the address it counts for (auth.address_key())
        self.cut = cut
        self.refused = False
        self.rest = 0             # the answer that the app keeps until its last piece is written
        self.buffered = 0         # its bytes in the transport
        self.open = False         # counted: admitted and not yet freed
        self.live = False         # upgraded to a WebSocket
        self.waits = False        # its request is still arriving

    @property
    def held(self) -> int:
        return self.rest + self.buffered


class _Line:
    """Places in the order they came, in all and for each address."""

    def __init__(self) -> None:
        self._all: OrderedDict[Place, None] = OrderedDict()
        self._of: dict[str, OrderedDict[Place, None]] = {}

    def add(self, place: Place) -> None:
        """At the back; a place already here keeps its turn."""
        if place not in self._all:
            self._all[place] = None
            self._of.setdefault(place.key, OrderedDict())[place] = None

    def remove(self, place: Place) -> None:
        if place in self._all:
            del self._all[place]
            own = self._of[place.key]
            del own[place]
            if not own:
                del self._of[place.key]

    def oldest(self, key: str | None) -> Place | None:
        """The one that came first, of all or of key alone."""
        return next(iter(self._all if key is None else self._of.get(key, ())), None)


class Connections:
    """The places of the open connections, the refused ones, and the bytes that wait for readers."""

    def __init__(self, limits: Limits) -> None:
        self.limits = limits
        self.stats = EdgeStats()
        self._open_of: dict[str, int] = {}
        self._line = _Line()                                  # what can be taken: waiting or paused
        self._paused: OrderedDict[Place, None] = OrderedDict()  # the longest pause first
        self._refused: OrderedDict[Place, None] = OrderedDict()

    def admit(self, place: Place) -> None:
        """A connection has opened. At its address's cap the address's own oldest goes for it, at the cap of all the
        oldest of any address; with none to take it is refused: the busy app answers it, and past refusals_max of them
        the oldest is cut."""
        if self._open_of.get(place.key, 0) >= self.limits.connections_an_address:
            place.refused = not self._take(place.key)
        elif self.stats.open >= self.limits.connections_max:
            place.refused = not self._take(None)
        if place.refused:
            self.stats.refused += 1
            if len(self._refused) >= self.limits.refusals_max:
                oldest, _ = self._refused.popitem(last=False)
                oldest.cut("refused")
            self._refused[place] = None
            return
        place.open = True
        self._open_of[place.key] = self._open_of.get(place.key, 0) + 1
        self.stats.admitted += 1
        self.stats.open += 1
        self.stats.open_max = max(self.stats.open_max, self.stats.open)
        self.arriving(place)

    def _take(self, key: str | None) -> bool:
        place = self._line.oldest(key)
        if place is None:
            return False
        self.stats.taken += 1
        self._end(place, "taken")
        return True

    def _end(self, place: Place, reason: str) -> None:
        self.freed(place)  # first: the next newcomer counts it no more, however long its transport takes to end
        place.cut(reason)

    def arriving(self, place: Place) -> None:
        """Its request is on its way, or it is idle and one may come. Said again, it keeps its turn."""
        if place.open and not place.live:
            place.waits = True
            self._line.add(place)

    def working(self, place: Place) -> None:
        """The app has its whole request, or an upload's body arrives: it is not taken."""
        place.waits = False
        if place not in self._paused:
            self._line.remove(place)

    def upgraded(self, place: Place) -> None:
        """It is a live socket from now on: the hub closes its own, and its bytes have a cap of their own."""
        place.live = True
        place.waits = False
        self._leave(place)

    def closing(self, place: Place) -> None:
        """A live socket is over, all but its last bytes or its page's answer to the close: from now on it can be taken,
        as any other that waits."""
        place.live = False

    def paused(self, place: Place, buffered: int) -> None:
        """Its reader lets buffered bytes wait in the transport. Said again without resumed(), it keeps its turn."""
        if place.open and not place.live:
            if place not in self._paused:
                self._paused[place] = None
                self._line.remove(place)
                self._line.add(place)
            self._hold(place, place.rest, buffered)
            self._fit(place)

    def resumed(self, place: Place) -> None:
        """Its reader has read on: whatever it waits for next, it starts at the back."""
        if place in self._paused:
            del self._paused[place]
            self._line.remove(place)
            self._hold(place, place.rest, 0)
            if place.waits:
                self._line.add(place)

    def holds(self, place: Place, rest: int) -> None:
        """The app keeps rest bytes of its answer."""
        if place.open and not place.live:
            self._hold(place, rest, place.buffered)
            self._fit(place)

    def _hold(self, place: Place, rest: int, buffered: int) -> None:
        self.stats.held += rest + buffered - place.held
        place.rest, place.buffered = rest, buffered
        self.stats.held_max = max(self.stats.held_max, self.stats.held)

    def _fit(self, adding: Place) -> None:
        """Back under paused_max: the longest paused goes first, and never the one that adds, whose reader may be the
        honest one. Alone it may pass the budget, by one answer at most."""
        while self.stats.held > self.limits.paused_max:
            longest = next((place for place in self._paused if place is not adding), None)  # at most two looks
            if longest is None:
                return
            self.stats.buffer_cut += 1
            self._end(longest, "buffer_cut")

    def freed(self, place: Place) -> None:
        """Its connection has ended, or is about to: whatever is said of it later changes nothing."""
        self._refused.pop(place, None)
        if not place.open:
            return
        place.open = False
        self._leave(place)
        self.stats.open -= 1
        left = self._open_of[place.key] - 1
        if left:
            self._open_of[place.key] = left
        else:
            del self._open_of[place.key]

    def _leave(self, place: Place) -> None:
        self._line.remove(place)
        self._paused.pop(place, None)
        self._hold(place, 0, 0)

    def busiest(self) -> tuple[str, int] | None:
        """The address with the most open connections and their number; looks through every address."""
        return max(self._open_of.items(), key=lambda item: item[1], default=None)
