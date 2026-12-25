"""The registry of connections (slice C-1a, docs/plans/C-1a.md task 1) without sockets: who gets a place, whose place is
taken at a cap, and which reader is cut when the answers nobody reads fill their budget. The rules of section 4's tests
7, 8 and 9 of docs/plans/C-1.md stand here one by one; test 11 then plays 10,000 random steps against a plain recount.
"""
from __future__ import annotations

import random
from collections import Counter

from app.connections import Connections, EdgeStats, Limits, Place

LAB = "10.0.0.1"
OTHER = "10.0.0.2"


class Peers:
    """A registry with small limits, and every connection it cut, in order, with the reason it gave."""

    def __init__(self, **limits: int) -> None:
        self.places = Connections(Limits(**limits))
        self.cuts: list[tuple[Place, str]] = []

    def new(self, key: str = LAB) -> Place:
        """A connection just opened: admitted (or refused), its request still arriving."""
        place: Place = Place(key, lambda reason: self.cuts.append((place, reason)))
        self.places.admit(place)
        return place

    def handled(self, key: str = LAB) -> Place:
        """A connection whose request the app is handling."""
        place = self.new(key)
        self.places.working(place)
        return place

    def reading(self, key: str = LAB, buffered: int = 1) -> Place:
        """A connection being answered whose reader has let buffered bytes wait."""
        place = self.handled(key)
        self.places.paused(place, buffered)
        return place

    @property
    def taken(self) -> list[Place]:
        return [place for place, _ in self.cuts]

    @property
    def stats(self) -> EdgeStats:
        return self.places.stats


def left(places: Connections) -> int:
    """The entries in every container the registry holds, inner ones included."""
    seen = 0
    todo: list[object] = [value for value in vars(places).values() if not isinstance(value, (EdgeStats, Limits))]
    while todo:
        value = todo.pop()
        if isinstance(value, dict):
            seen += len(value)
            todo += value.values()
        elif value is not None and hasattr(value, "__dict__"):
            todo += vars(value).values()
    return seen


def test_the_numbers_are_the_plans():
    """Catches a number changed in passing: each is approved, or a proposal the plan names."""
    limits = Limits()
    assert (limits.connections_an_address, limits.connections_max, limits.refusals_max) == (3000, 4000, 64)
    assert (limits.head_s, limits.head_max, limits.body_s, limits.upload_body_s) == (10.0, 16384, 10.0, 130.0)
    assert (limits.write_high, limits.paused_s, limits.paused_max, limits.piece) == (16384, 60.0, 268435456, 65536)
    assert (limits.ws_buffer_max, limits.ws_waiting_max, limits.ws_frames_per_s, limits.ws_slice) == (262144, 16, 100,
                                                                                                     4096)
    assert (limits.accepts, limits.tcp_user_timeout_s, limits.send_buffer) == (64, 75, 65536)
    assert 300 * (6 + 3) < limits.connections_an_address  # a full lab: 6 ordinary connections and 3 sockets a student


def test_below_the_caps_nothing_is_taken_and_nothing_refused():
    """Catches a cap that bites one connection early: a full lab is under it by design."""
    peers = Peers(connections_an_address=3, connections_max=5)
    places = [peers.new() for _ in range(3)] + [peers.new(OTHER) for _ in range(2)]
    assert not any(place.refused for place in places)
    assert peers.cuts == []
    assert (peers.stats.open, peers.stats.open_max, peers.stats.admitted) == (5, 5, 5)
    assert (peers.stats.taken, peers.stats.refused) == (0, 0)


# --- the address cap (rule 7) ------------------------------------------------------------------------------------------

def test_at_the_address_cap_the_newcomer_takes_the_oldest_waiting_connection():
    """Catches the newest one taken, or a refusal: a script that holds idle connections would lock its lab out."""
    peers = Peers(connections_an_address=3)
    first, second, _ = peers.new(), peers.new(), peers.new()
    newcomers = [peers.new(), peers.new()]
    assert peers.cuts == [(first, "taken"), (second, "taken")]
    assert not any(place.refused for place in newcomers)
    assert (peers.stats.open, peers.stats.taken, peers.stats.refused) == (3, 2, 0)


def test_at_the_address_cap_another_addresss_connection_is_never_taken():
    """Catches the oldest of all addresses taken there: one PC could then cut every other lab's connections."""
    peers = Peers(connections_an_address=2)
    elsewhere = peers.new(OTHER)
    own = peers.new()
    peers.new()
    peers.new()
    assert peers.taken == [own]
    assert elsewhere not in peers.taken


def test_a_trickled_request_keeps_its_turn():
    """Catches a turn renewed by each byte: a login body trickled for its whole deadline would never be the oldest."""
    peers = Peers(connections_an_address=2)
    trickled = peers.new()
    peers.new()
    for _ in range(50):
        peers.places.arriving(trickled)
    peers.new()
    assert peers.taken == [trickled]


def test_an_answered_connection_goes_to_the_back():
    """Catches the turn counted from the open: a page's kept-alive connection, just used, would go before a silent one
    that has waited since."""
    peers = Peers(connections_an_address=2)
    used, silent = peers.new(), peers.new()
    peers.places.working(used)
    peers.places.arriving(used)  # its answer has left: idle again
    peers.new()
    assert peers.taken == [silent]


# --- the total cap (rule 8) --------------------------------------------------------------------------------------------

def test_at_the_total_cap_the_oldest_waiting_connection_of_any_address_is_taken():
    """Catches the newcomer's own address taken there: a new address has none, and would be refused."""
    peers = Peers(connections_an_address=3, connections_max=3)
    oldest = peers.new(OTHER)
    peers.new()
    peers.new()
    newcomer = peers.new("10.0.0.3")
    assert peers.taken == [oldest]
    assert not newcomer.refused


def test_a_request_being_handled_and_a_live_socket_are_never_taken():
    """Catches a Run or a live page cut to make room; with only those left, the newcomer is refused."""
    peers = Peers(connections_an_address=2, connections_max=2)
    peers.handled()
    live = peers.new()
    peers.places.upgraded(live)
    peers.places.paused(live, 100)  # a slow page: the hub's to close, or its own cap's
    newcomer = peers.new()
    assert peers.cuts == []
    assert newcomer.refused
    assert (peers.stats.open, peers.stats.admitted, peers.stats.refused) == (2, 2, 1)
    assert peers.stats.held == 0  # a live socket's bytes have a cap of their own


def test_a_live_socket_never_waits_again():
    """Catches a socket back among the waiting ones: any newcomer could then cut a live page."""
    peers = Peers(connections_an_address=1)
    live = peers.new()
    peers.places.upgraded(live)
    peers.places.arriving(live)
    peers.places.paused(live, 5)
    peers.places.resumed(live)
    assert peers.new().refused
    assert peers.cuts == []


def test_a_live_socket_that_is_over_can_be_taken():
    """Catches a socket that has been closed and still holds its place: while its last bytes wait for a page that does not
    read, no newcomer could take it, and its bytes would be in no budget."""
    peers = Peers(connections_an_address=1)
    over = peers.new()
    peers.places.upgraded(over)
    peers.places.closing(over)
    peers.places.paused(over, 5)
    assert peers.stats.held == 5
    assert not peers.new().refused
    assert peers.taken == [over]
    assert peers.stats.held == 0


# --- readers that do not read (rule 9) ---------------------------------------------------------------------------------

def test_at_a_cap_full_of_paused_reads_the_longest_paused_is_taken():
    """Catches a refusal there, and the most recently paused taken instead."""
    peers = Peers(connections_an_address=2)
    longest, later = peers.reading(), peers.reading()
    assert not peers.new().refused
    assert peers.taken == [longest]
    assert later not in peers.taken


def test_waiting_and_paused_connections_stand_in_one_line():
    """Catches a paused connection taken only when none waits (D-351): with a cap full of unread answers, a student's
    connection, open for a moment and its request on the way, was the only one that waited, and went first."""
    peers = Peers(connections_an_address=3)
    unread = [peers.reading(), peers.reading()]
    student = peers.new()
    for _ in range(2):
        peers.handled()
    assert peers.taken == unread
    peers.new()
    assert peers.taken == [*unread, student]


def test_an_idle_connection_goes_before_a_download_that_reads_on():
    """Catches an honest download cut while a connection could go that has done nothing for longer."""
    peers = Peers(connections_an_address=2)
    download, idle = peers.reading(), peers.new()
    peers.places.resumed(download)
    peers.places.paused(download, 1)
    peers.new()
    assert peers.taken == [idle]


def test_a_reader_that_reads_on_is_never_the_longest():
    """Catches a resumed connection left in the paused order: each piece that leaves starts a new pause."""
    peers = Peers(connections_an_address=2)
    honest, stuck = peers.reading(), peers.reading()
    peers.places.resumed(honest)
    peers.places.paused(honest, 1)
    peers.new()
    assert peers.taken == [stuck]


def test_a_second_pause_of_the_same_piece_keeps_its_turn():
    """Catches a pause renewed without a byte read: a stuck reader would never be the longest."""
    peers = Peers(connections_an_address=2)
    stuck, other = peers.reading(), peers.reading()
    peers.places.paused(stuck, 2)
    peers.new()
    assert peers.taken == [stuck]
    assert other not in peers.taken


def test_a_resumed_connection_is_taken_only_once_it_waits():
    """Catches a connection still being answered taken after its reader caught up."""
    peers = Peers(connections_an_address=1)
    place = peers.reading()
    peers.places.resumed(place)
    assert peers.new().refused
    peers.places.arriving(place)
    assert not peers.new().refused
    assert peers.taken == [place]


def test_an_answered_connection_is_idle_once_its_last_bytes_have_left():
    """Catches a pause renewed by the answer's end, which would keep an unread download from its turn, and a download
    just read to its end that still stands where its last pause began."""
    peers = Peers(connections_an_address=2)
    unread, read = peers.reading(), peers.reading()
    for place in (unread, read):
        peers.places.arriving(place)  # answered whole, the last bytes still waiting
    peers.new()
    assert peers.taken == [unread]
    later = peers.new()  # takes read's place, whose pause began before the last newcomer
    assert peers.taken == [unread, read]
    peers.places.working(later)
    peers.places.paused(later, 1)
    peers.places.arriving(later)
    peers.places.resumed(later)
    peers.new()
    assert later not in peers.taken


# --- the refused ones --------------------------------------------------------------------------------------------------

def test_the_refused_wait_beside_the_caps_and_the_oldest_makes_room():
    """Catches refused connections kept without bound (change b): past refusals_max the oldest of them is cut."""
    peers = Peers(connections_an_address=1, refusals_max=2)
    peers.handled()
    refused = [peers.new() for _ in range(4)]
    assert all(place.refused for place in refused)
    assert peers.taken == refused[:2]
    assert (peers.stats.open, peers.stats.refused, peers.stats.taken) == (1, 4, 0)


def test_a_refused_connection_never_gets_into_the_orders():
    """Catches a refused connection counted, taken for a newcomer, or held against the budget."""
    peers = Peers(connections_an_address=1)
    busy = peers.handled()
    refused = peers.new()
    peers.places.arriving(refused)
    peers.places.working(refused)
    peers.places.holds(refused, 500)
    peers.places.paused(refused, 500)
    peers.places.resumed(refused)
    assert peers.stats.held == 0
    assert peers.new().refused
    assert peers.cuts == []
    peers.places.freed(refused)
    peers.places.freed(busy)
    assert not peers.new().refused
    assert peers.stats.open == 1


# --- the budget of unread answers --------------------------------------------------------------------------------------

def test_the_bytes_still_in_the_app_count():
    """Catches only the transport's buffer counted (change e): in pieces, an unread answer waits in the app."""
    peers = Peers(paused_max=1000)
    place = peers.handled()
    peers.places.holds(place, 700)
    peers.places.paused(place, 64)
    assert (place.held, peers.stats.held) == (764, 764)
    peers.places.resumed(place)
    peers.places.holds(place, 600)
    assert (place.held, peers.stats.held) == (600, 600)
    peers.places.holds(place, 0)
    assert (peers.stats.held, peers.stats.held_max) == (0, 764)


def test_the_budget_cuts_the_longest_paused_and_never_the_one_that_adds():
    """Catches the connection whose write passes the budget cut: every honest reader's next write would be."""
    peers = Peers(paused_max=1000)
    stuck, later = peers.reading(buffered=400), peers.reading(buffered=400)
    honest = peers.handled()
    peers.places.holds(honest, 500)
    assert peers.cuts == [(stuck, "buffer_cut")]
    assert (peers.stats.held, peers.stats.buffer_cut, peers.stats.taken) == (900, 1, 0)
    peers.places.holds(honest, 950)
    assert peers.taken == [stuck, later]
    assert peers.stats.held == 950


def test_several_readers_cut_at_once_go_longest_first_and_spare_the_one_that_adds():
    """Catches the budget checked again while a cut reader is freed: the next cut then came before it, and could be the
    paused reader whose answer is being added (found by the random steps below)."""
    peers = Peers(paused_max=1000)
    honest = peers.reading(buffered=10)
    stuck = [peers.reading(buffered=300) for _ in range(3)]
    peers.places.holds(honest, 980)
    assert peers.taken == stuck
    assert peers.stats.held == honest.held == 990


def test_one_answer_over_the_budget_is_still_sent():
    """Catches an answer cut because it alone passes the budget, paused or not."""
    peers = Peers(paused_max=100)
    place = peers.handled()
    peers.places.holds(place, 5000)
    peers.places.paused(place, 64)
    peers.places.paused(place, 70)
    assert peers.cuts == []
    assert peers.stats.held == 5070


# --- the end of a connection -------------------------------------------------------------------------------------------

def test_a_place_is_freed_once_and_nothing_brings_it_back():
    """Catches a place freed twice (the count goes under the truth, and the cap over it) and one that a late callback
    puts back after its end."""
    peers = Peers()
    ended, other = peers.reading(buffered=50), peers.new()
    peers.places.holds(ended, 10)
    for _ in range(2):
        peers.places.freed(ended)
    assert (peers.stats.open, peers.stats.held) == (1, 0)
    peers.places.arriving(ended)
    peers.places.working(ended)
    peers.places.holds(ended, 10)
    peers.places.paused(ended, 10)
    peers.places.resumed(ended)
    peers.places.upgraded(ended)
    assert (peers.stats.open, peers.stats.held) == (1, 0)
    peers.places.freed(other)
    assert peers.stats.open == 0
    assert left(peers.places) == 0


def test_a_taken_place_is_free_at_once():
    """Catches the count waiting for the transport's end: until then each newcomer would take one more."""
    peers = Peers(connections_an_address=2)
    first, second = peers.new(), peers.new()
    newcomer = peers.new()
    peers.places.freed(newcomer)
    assert not peers.new().refused
    assert peers.taken == [first]
    peers.places.freed(first)  # its transport ends now: nothing more changes
    assert peers.stats.open == 2
    assert second not in peers.taken


def test_the_busiest_address_is_named():
    """Catches a summary that names no one, or the wrong address: it is how staff find the PC."""
    peers = Peers()
    assert peers.places.busiest() is None
    peers.new()
    ended = [peers.new(OTHER) for _ in range(3)]
    assert peers.places.busiest() == (OTHER, 3)
    for place in ended:
        peers.places.freed(place)
    assert peers.places.busiest() == (LAB, 1)


# --- test 11: random steps against a plain recount ---------------------------------------------------------------------

ADDRESS_CAP, TOTAL_CAP, REFUSALS, BUDGET, ANSWER_MAX = 5, 11, 3, 2000, 900
# How often each move comes: enough opens and unfinished work that both caps, the budget and refusals all bite.
MOVES = {"open": 6, "arriving": 2, "working": 5, "answer": 5, "resume": 2, "upgrade": 2, "close": 1, "end": 2,
         "end refused": 1}


class Recount:
    """What the registry must say, told in lists: every rule by looking through all of them."""

    def __init__(self) -> None:
        self.open: list[Place] = []       # admitted, oldest first
        self.line: list[Place] = []       # may be taken: waiting or paused, the one that began first in front
        self.paused: list[Place] = []     # longest pause first
        self.waits_when_resumed: set[Place] = set()
        self.live: set[Place] = set()
        self.refused: list[Place] = []
        self.held: dict[Place, int] = {}
        self.buffered: dict[Place, int] = {}  # the part of held that is in the transport
        self.cut: list[Place] = []

    def drop(self, place: Place) -> None:
        for places in (self.open, self.line, self.paused, self.refused):
            if place in places:
                places.remove(place)
        self.held.pop(place, None)
        self.buffered.pop(place, None)
        self.live.discard(place)
        self.waits_when_resumed.discard(place)

    def admit(self, place: Place) -> bool:
        """Whether the newcomer gets in."""
        own = [p for p in self.open if p.key == place.key]
        if len(own) >= ADDRESS_CAP:
            choice = [p for p in self.line if p.key == place.key]
        elif len(self.open) >= TOTAL_CAP:
            choice = self.line
        else:
            choice = None
        if choice == []:
            if len(self.refused) == REFUSALS:
                self.end(self.refused[0])
            self.refused.append(place)
            return False
        if choice is not None:
            self.end(choice[0])
        self.open.append(place)
        self.line.append(place)
        return True

    def end(self, place: Place) -> None:
        self.cut.append(place)
        self.drop(place)

    def fits(self, adding: Place) -> None:
        while sum(self.held.values()) > BUDGET:
            others = [p for p in self.paused if p is not adding]
            if not others:
                return
            self.end(others[0])


def test_ten_thousand_random_steps_match_a_plain_recount():
    """Catches a count, an order or a budget that drifts over opens, requests, answers, pauses, upgrades and ends in
    any order, and anything left in the registry once every connection has ended."""
    rng = random.Random(20261225)
    peers = Peers(connections_an_address=ADDRESS_CAP, connections_max=TOTAL_CAP, refusals_max=REFUSALS,
                  paused_max=BUDGET)
    places, model = peers.places, Recount()
    steps: Counter[str] = Counter()
    compared = 0

    def answer(place: Place) -> None:
        """An answer's next piece leaves and the reader lets it wait, as the wrapper tells it."""
        rest = rng.randint(0, ANSWER_MAX)
        places.holds(place, rest)
        model.held[place] = rest + model.buffered.get(place, 0)
        model.fits(place)
        buffered = rng.randint(1, 100)
        places.paused(place, buffered)
        model.held[place], model.buffered[place] = rest + buffered, buffered
        if place not in model.paused:
            if place in model.line:
                model.line.remove(place)
                model.waits_when_resumed.add(place)
            model.line.append(place)
            model.paused.append(place)
        model.fits(place)

    for _ in range(10_000):
        move = "open" if len(model.open) < 4 else rng.choices(list(MOVES), list(MOVES.values()))[0]
        live = [p for p in model.open if p not in model.live]
        if move == "open":
            place = peers.new(rng.choice([LAB, OTHER, "10.0.0.3"]))
            assert place.refused is not model.admit(place)
        elif move == "end refused" and model.refused:
            place = rng.choice(model.refused)
            places.freed(place)
            model.drop(place)
        elif move == "end":
            place = rng.choice(model.open)
            places.freed(place)
            model.drop(place)
        elif move == "close" and model.live:
            place = rng.choice([p for p in model.open if p in model.live])
            places.closing(place)
            model.live.discard(place)
        elif not live:
            continue
        elif move == "arriving":
            place = rng.choice(live)
            places.arriving(place)
            if place in model.paused:
                model.waits_when_resumed.add(place)
            elif place not in model.line:
                model.line.append(place)
        elif move == "working":
            place = rng.choice(live)
            places.working(place)
            model.waits_when_resumed.discard(place)
            if place in model.line and place not in model.paused:
                model.line.remove(place)
        elif move == "answer":
            answer(rng.choice(live))
        elif move == "resume" and model.paused:
            place = rng.choice(model.paused)
            places.resumed(place)
            places.holds(place, 0)
            model.paused.remove(place)
            model.line.remove(place)
            model.held[place] = model.buffered[place] = 0
            if place in model.waits_when_resumed:
                model.waits_when_resumed.remove(place)
                model.line.append(place)
        elif move == "upgrade":
            place = rng.choice(live)
            places.upgraded(place)
            model.live.add(place)
            model.held.pop(place, None)
            model.buffered.pop(place, None)
            model.waits_when_resumed.discard(place)
            for order in (model.line, model.paused):
                if place in order:
                    order.remove(place)
        steps[move] += 1
        stats = places.stats
        assert stats.open == len(model.open)
        assert stats.held == sum(model.held.values()) <= BUDGET + ANSWER_MAX + 100
        assert peers.taken[compared:] == model.cut[compared:]
        compared = len(model.cut)
        assert all(sum(p.key == key for p in model.open) <= ADDRESS_CAP for key in {p.key for p in model.open})
        assert len(model.open) <= TOTAL_CAP and len(model.refused) <= REFUSALS

    assert min(steps[name] for name in MOVES if name != "end refused") > 100
    assert places.stats.taken > 100 and places.stats.buffer_cut > 100 and places.stats.refused > 100
    for place in [*model.open, *model.refused]:
        places.freed(place)
    assert (places.stats.open, places.stats.held) == (0, 0)
    assert left(places) == 0
