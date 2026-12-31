"""The pages as the server serves them (the review page slice, D-292 to D-300), through create_app() without its
lifespan, so no database and no Docker: each file's status, its pinned type, section 19's headers and no-cache; the pin
holding when the OS's type table says text/plain; every src, href and import resolving under web/; the text-only rules
(D-292) in every page and script; the token's storage named only in api.js (D-294); every '/api/...' and '/ws/...'
literal of a script a route of the app; the numbers the scripts copy from the server still the server's."""
from __future__ import annotations

import dataclasses
import errno
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Final, get_args

import httpx
import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.routing import Match, Mount

from app.config import Config
from app.e1_execution.docker_runner import DOCKER_CALL_S
from app.e1_execution.judge import _NAMES as VERDICT_WORDS
from app.e4_monitoring.accounts import CLASS_CODE, PERSONAL_CODE, WAITING_MAX, Kind
from app.e4_monitoring.alerts import KEPT_S
from app.e4_monitoring.api import CSP, JOBS_PAGE, WORKERS_MAX
from app.e4_monitoring.classlist import LIST_MAX_BYTES
from app.e4_monitoring.hub import PING_EVERY_S, WATCHDOG_SILENT_S
from app.e4_monitoring.joblog import KINDS, LANGUAGES
from app.main import WEB, create_app

PINNED: Final = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8"}
# The slice's files, part by part (D-225): A's base and login, B's playground, C's monitor
SLICE: Final = ("index.html", "css/app.css", "js/api.js", "js/live.js", "js/dom.js", "js/page.js", "js/login.js",
                 "playground.html", "js/playground.js", "system.html", "js/system.js", "js/words.js", "js/table.js",
                 "jobs.html", "js/jobs.js", "job.html", "js/job.js", "admin.html", "js/admin.js", "js/board.js", "js/alerts.js",
                 "signup.html", "js/signup.js", "setup.html", "js/setup.js", "account.html", "js/account.js", "js/form.js",
                 "classes.html", "js/classes.js", "class.html", "js/class.js", "people.html", "js/people.js", "person.html",
                 "js/person.js", "js/ask.js")
# Section 18's names (D-293, D-328; C-6)
PAGE_NAMES: Final = frozenset({"index.html", "playground.html", "system.html", "jobs.html", "job.html", "admin.html",
                               "signup.html", "setup.html", "account.html", "classes.html", "class.html", "people.html",
                               "person.html"})
# Sinks that parse markup or run text as code (C-5a's innerHTML check, D-292); a comment naming one fails too
FORBIDDEN_JS: Final = {
    "innerHTML": re.compile(r"\binnerHTML\b"),
    "outerHTML": re.compile(r"\bouterHTML\b"),
    "insertAdjacentHTML": re.compile(r"\binsertAdjacentHTML\b"),
    "document.write": re.compile(r"\bdocument\s*\.\s*write(ln)?\b"),
    "eval": re.compile(r"\beval\s*\("),
    "new Function": re.compile(r"\bnew\s+Function\b"),
    "setAttribute of an on* or style attribute": re.compile(r"setAttribute\s*\(\s*['\"`](on|style\b)", re.I),
    "a javascript: URL": re.compile(r"javascript:", re.I),
    "a timer given a string": re.compile(r"set(Timeout|Interval)\s*\(\s*['\"`]"),
}
STORAGE: Final = re.compile(r"\b(sessionStorage|localStorage)\b")
ROUTE_LITERAL: Final = re.compile(r"['\"`](/(?:api|ws)/[^'\"`?]*)")
TEMPLATE_PART: Final = re.compile(r"\$\{[^}]*\}")
IMPORT: Final = re.compile(r"""\bfrom\s+['"]([^'"]+)['"]|\bimport\s*\(\s*['"]([^'"]+)['"]""")
PAGE_LITERAL: Final = re.compile(r"['\"`]/?([A-Za-z0-9_-]+\.html)\b")
# The server's numbers a script holds a copy of, since no route serves them
COPIED: Final = {("board.js", "JOBS_PAGE"): JOBS_PAGE, ("jobs.js", "JOBS_PAGE"): JOBS_PAGE,
                 ("board.js", "WORKERS_MAX"): WORKERS_MAX,
                 ("alerts.js", "SILENT_S"): int(WATCHDOG_SILENT_S), ("alerts.js", "KEPT_S"): int(KEPT_S),
                 ("signup.js", "CLASS_CODE"): CLASS_CODE, ("signup.js", "PERSONAL_CODE"): PERSONAL_CODE,
                 ("class.js", "WAITING_MAX"): WAITING_MAX, ("class.js", "LIST_MAX_BYTES"): LIST_MAX_BYTES,
                 ("playground.js", "SOURCE_MAX_BYTES"): Config.source_max_bytes,
                 ("playground.js", "STDIN_MAX_BYTES"): Config.stdin_max_bytes}


def files() -> list[Path]:
    return sorted(path for path in WEB.rglob("*") if path.is_file())


def scripts() -> list[Path]:
    return sorted((WEB / "js").glob("*.js"))


def pages() -> list[Path]:
    return sorted(WEB.glob("*.html"))


@pytest.fixture(scope="module")
def app(cfg: Config, tmp_path_factory: pytest.TempPathFactory) -> FastAPI:
    return create_app(dataclasses.replace(cfg, data_dir=tmp_path_factory.mktemp("data")))


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)  # outside a with block: no lifespan, so no engine and no database


def edge_headers(headers: httpx.Headers) -> tuple[str | None, ...]:
    return tuple(headers.get(name) for name in ("content-security-policy", "x-content-type-options", "referrer-policy",
                                                "cache-control"))


class Tags(HTMLParser):
    """Each start tag of a page with its attributes, and the text inside each script and style element."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.inline: list[str] = []
        self._open: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag in ("script", "style"):
            self._open = tag

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_endtag(self, tag: str) -> None:
        if tag == self._open:
            self._open = None

    def handle_data(self, data: str) -> None:
        if self._open is not None and data.strip():
            self.inline.append(f"<{self._open}>{data.strip()[:40]}")


def parsed(page: Path) -> Tags:
    tags = Tags()
    tags.feed(page.read_text(encoding="utf-8"))
    tags.close()
    return tags


def test_the_slices_files_exist_and_every_file_is_a_page_a_script_or_the_stylesheet():
    """Catches a file of the slice missing, and a file under web/ of a type _Pages does not pin."""
    present = {path.relative_to(WEB).as_posix() for path in files()}
    assert set(SLICE) <= present, sorted(set(SLICE) - present)
    assert {path.suffix for path in files()} <= set(PINNED), sorted(present)


def test_each_file_is_served_whole_with_its_pinned_type_the_edge_headers_and_no_cache(client: TestClient):
    """Catches a page, script or stylesheet served without section 19's headers or the CSP as built (D-292), with
    the OS's type (D-300: under nosniff a script served as text/plain never runs), or without no-cache, so a changed
    page would wait for the browser's own expiry."""
    for path in files():
        reply = client.get("/" + path.relative_to(WEB).as_posix())
        assert reply.status_code == 200, path
        assert reply.content == path.read_bytes(), path
        assert reply.headers["content-type"] == PINNED[path.suffix], path
        assert edge_headers(reply.headers) == (CSP, "nosniff", "no-referrer", "no-cache"), path
    root = client.get("/")
    assert (root.status_code, root.content) == (200, (WEB / "index.html").read_bytes())
    assert root.headers["content-type"] == PINNED[".html"]
    assert edge_headers(root.headers) == (CSP, "nosniff", "no-referrer", "no-cache")


def test_an_unchanged_file_answers_304_with_the_edge_headers_and_no_cache(client: TestClient):
    """no-cache makes the browser ask each time; an unchanged file then costs a 304 (D-300), whose headers replace
    the kept ones, so it carries section 19's too."""
    first = client.get("/js/api.js")
    again = client.get("/js/api.js", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and again.content == b""
    assert edge_headers(again.headers) == (CSP, "nosniff", "no-referrer", "no-cache")


@pytest.mark.parametrize("path", ["/missing.txt", "/%3Cscript%3Ealert(1)%3C/script%3E", "/a%3Fb", "/a*b", "/a%7Cb",
                                  "/a%22b", "/js/a%01b"])
def test_a_file_that_is_not_there_answers_404_whatever_its_name(client: TestClient, path: str):
    """Catches a 500 and a traceback in the log for a name Windows refuses (D-310: os.stat raises EINVAL for < > ? * |
    " and control characters, which Starlette raises again), which anyone could ask for without a login."""
    reply = client.get(path)
    assert (reply.status_code, reply.json()) == (404, {"error": "not found"})
    assert edge_headers(reply.headers)[:3] == (CSP, "nosniff", "no-referrer")


def test_a_file_error_of_the_server_is_not_a_missing_file(app: FastAPI, monkeypatch: pytest.MonkeyPatch):
    """Catches the 404 for a refused name hiding every other file error (D-310): out of file descriptors, a page
    answers a logged 500, never "not found"."""
    def out_of_files(_self: StaticFiles, _path: str) -> None:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(StaticFiles, "lookup_path", out_of_files)
    assert TestClient(app, raise_server_exceptions=False).get("/js/api.js").status_code == 500


def test_the_pin_holds_when_the_os_table_says_text_plain_and_other_types_keep_starlettes(
        cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches _Pages taking the type from the OS's table (Windows reads it from the registry, D-300): with the table
    saying text/plain for everything, each page, script and stylesheet keeps its type; a file of another type gets
    what the table says, as Starlette gives it."""
    web = tmp_path / "web"
    (web / "js").mkdir(parents=True)
    for name in ("index.html", "js/a.js", "app.css", "notes.txt"):
        (web / name).write_bytes(b"x")
    monkeypatch.setattr("starlette.responses.guess_type", lambda *_args, **_kwargs: ("text/plain", None))
    client = TestClient(create_app(dataclasses.replace(cfg, data_dir=tmp_path), web=web))
    for name, wanted in (("index.html", PINNED[".html"]), ("js/a.js", PINNED[".js"]), ("app.css", PINNED[".css"]),
                         ("notes.txt", "text/plain; charset=utf-8")):
        reply = client.get("/" + name)
        assert (reply.status_code, reply.headers["content-type"]) == (200, wanted), name
        assert reply.headers["cache-control"] == "no-cache", name


def test_every_page_loads_one_module_script_and_the_stylesheet_from_web_and_nothing_inline():
    """Catches an inline script or style, an on* or style attribute, a javascript: URL (the CSP would refuse them:
    a dead page, D-292), a src or href that does not resolve under web/, and a page without its language, charset,
    viewport (section 1's 360 px) or the data: favicon (no request for /favicon.ico)."""
    assert pages(), "no page under web/"
    for page in pages():
        tags = parsed(page)
        assert tags.inline == [], (page.name, tags.inline)
        for tag, attrs in tags.tags:
            assert tag != "style", page.name
            for name, value in attrs.items():
                assert not name.startswith("on") and name != "style", (page.name, tag, name)
                assert "javascript:" not in (value or "").lower(), (page.name, tag, name)
        found = {tag for tag, _ in tags.tags}
        assert {"html", "head", "title", "body"} <= found, page.name
        html = next(attrs for tag, attrs in tags.tags if tag == "html")
        assert html.get("lang") == "en", page.name
        metas = [attrs for tag, attrs in tags.tags if tag == "meta"]
        assert {"charset": "utf-8"} in metas, page.name
        assert {"name": "viewport", "content": "width=device-width, initial-scale=1"} in metas, page.name
        script_tags = [attrs for tag, attrs in tags.tags if tag == "script"]
        assert len(script_tags) == 1 and script_tags[0].get("type") == "module", page.name
        links = [attrs for tag, attrs in tags.tags if tag == "link"]
        assert {"rel": "icon", "href": "data:,"} in links, page.name
        assert {"rel": "stylesheet", "href": "css/app.css"} in links, page.name
        for attrs in [*script_tags, *links, *(a for t, a in tags.tags if t in ("a", "img"))]:
            target = attrs.get("src") or attrs.get("href") or ""
            if target == "data:,":
                continue
            assert not re.match(r"[a-z]+:|//", target), (page.name, target)  # no other site, no scheme
            assert (WEB / target.lstrip("/")).is_file(), (page.name, target)


def stylesheet():
    return re.sub(r"/\*.*?\*/", "", (WEB / "css" / "app.css").read_text(encoding="utf-8"), flags=re.DOTALL)


def declarations(body):
    return dict(tuple(part.strip() for part in line.split(":", 1)) for line in body.split(";") if line.strip())


def test_an_empty_status_line_takes_no_room_and_stays_in_the_page():
    """Catches the blank band under the login page's header (the owner's look, D-309): whatever gives the status line
    its room is 0 while it is empty. It is not taken out of the page (display or visibility): a screen reader may not
    read a live region's first message when the region appears with it."""
    rules = {selector.strip(): declarations(body)
             for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", stylesheet())}
    room = {name for name, value in rules[".status"].items()
            if re.match(r"(min-height|height|margin|padding|border)", name) and value != "0"}
    assert room, "the status line has no room to give back"
    empty = rules.get(".status:empty", {})
    assert {name: empty.get(name) for name in sorted(room)} == dict.fromkeys(sorted(room), "0")
    assert not {"display", "visibility"} & set(empty)


def test_a_name_beside_a_usn_is_kept_in_one_piece():
    """Catches "1RV23CS056 Farhan" with "Hegde" on the next line: the name is a box of its own, which goes to the next
    line whole when it does not fit beside the USN, and is never wider than its column."""
    rules = {selector.strip(): declarations(body)
             for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", stylesheet())}
    assert rules.get(".whole") == {"display": "inline-block", "max-width": "100%"}


def test_a_long_queue_leaves_the_running_list_in_its_place():
    """Catches the running list sliding down the page as the queue grows (D-312). The queue stands beside two rows, the
    admission state's and the running list's; a browser shares its extra height between rows sized by their content,
    so only the last one may take it. Measured in Edge: 55 jobs waiting moved the list 1,040 px, 2,445 px for a
    student, whose admission state is hidden."""
    wide = re.search(r"@media \(min-width: 960px\) \{\s*\.monitor \{([^{}]*)\}", stylesheet())
    assert wide is not None, "the monitor's two columns are gone"
    rule = declarations(wide.group(1))
    assert rule["grid-template-areas"] == '"capacity capacity" "queue admission" "queue running"'
    rows = rule.get("grid-template-rows", "auto auto auto").split()
    assert [row.endswith("fr") for row in rows] == [False, False, True], rows


def test_the_consoles_queue_pushes_only_the_events_down():
    """Catches a long queue that pushes the running jobs or the workers down the console (C-3, as D-312's above). The
    alerts stand first and the events, at most 50, last (C-1c)."""
    areas = re.findall(r"\.console \{[^{}]*?grid-template-areas: ([^;]*);", stylesheet())
    assert areas == ['"alerts" "capacity" "admission" "running" "workers" "queue" "events"',
                     '"alerts alerts" "capacity capacity" "admission admission" "running workers" "queue queue" '
                     '"events events"']


def phone() -> dict[str, dict[str, str]]:
    """The rules for a phone's width, by selector."""
    block = re.search(r"@media \(max-width: 599\.98px\) \{(.*?)\n\}", stylesheet(), re.DOTALL)
    assert block is not None
    return {selector.strip(): declarations(body) for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", block.group(1))}


def test_on_a_phone_the_history_has_its_reason_under_the_state():
    """Catches the reasons out of sight past the edge of a phone (the owner's look, C-3): each row is a grid whose
    second column is the state, and the reason starts in that column on a line of its own."""
    rules = phone()
    assert rules[".history tr"]["display"] == "grid" and len(rules[".history tr"]["grid-template-columns"].split()) >= 3
    assert rules[".history .reason"]["grid-column"] == "2 / -1" and rules[".history .reason"]["min-width"] == "0"
    assert "classList.add('history')" in (WEB / "js" / "job.js").read_text(encoding="utf-8")


def test_a_table_wider_than_its_place_shows_there_is_more():
    """Catches a table cut at the edge with no sign of it (the owner's look, C-3). A mark stands at each edge of the
    region (scroll) under a cover that moves with the table (local), so an edge is marked only while more lies past it;
    a cell with a background would hide both. The marks stand two pixels inside their covers: with the same edge, a screen
    at 125 % or a phone showed a hairline of the mark beside the cover (seen in Edge)."""
    rules = {selector.strip(): declarations(body) for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", stylesheet())}
    wrap = rules[".table-wrap"]
    assert wrap["overflow-x"] == "auto"
    assert [part.strip() for part in wrap["background-attachment"].split(",")] == ["local", "local", "scroll", "scroll"]
    assert [part.strip() for part in wrap["background-position"].split(",")] == ["left", "right", "left 2px top",
                                                                                  "right 2px top"]
    painted = [selector for selector, rule in rules.items() if re.search(r"(^|[\s,])(table|thead|tbody|tr|th|td)$", selector)
               and {"background", "background-color"} & set(rule)]
    assert painted == []


def test_a_link_in_a_table_keeps_its_whole_focus_ring():
    """Catches a ring cut at the edge of a region that scrolls (review 2, C-3): the region has room for it at both
    sides, and gives the room back in its margins, so that the table stands where it stood."""
    rules = {selector.strip(): declarations(body) for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", stylesheet())}
    ring = rules[":focus-visible"]
    needed = int(ring["outline"].split("px")[0]) + int(ring["outline-offset"].removesuffix("px"))
    room = rules[".table-wrap"]["padding-inline"]
    assert int(room.removesuffix("px")) >= needed
    assert rules[".table-wrap"]["margin-inline"] == f"-{room}"


def test_the_page_knows_a_time_limit_by_the_judges_own_words():
    """Catches the verdict reworded on one side: the log would claim an exact peak for a job one of whose cases was
    never measured (D-317, D-340)."""
    text = (WEB / "js" / "words.js").read_text(encoding="utf-8")
    assert re.findall(r"^const TIME_LIMIT = '([^']*)';", text, re.M) == [VERDICT_WORDS["TLE"]]


def test_every_import_resolves_under_web_js_and_every_page_named_is_one_of_section_18s():
    """Catches a module importing a file that is not there (the page dies at load) or anything from another site,
    and a link to a page name section 18 does not give (D-293)."""
    for script in scripts():
        text = script.read_text(encoding="utf-8")
        for match in IMPORT.finditer(text):
            target = match.group(1) or match.group(2)
            assert target.startswith("./") and target.endswith(".js"), (script.name, target)
            assert (script.parent / target).resolve().is_file(), (script.name, target)
        for name in PAGE_LITERAL.findall(text):
            assert name in PAGE_NAMES, (script.name, name)


@pytest.mark.parametrize("rule", sorted(FORBIDDEN_JS))
def test_no_script_parses_markup_or_runs_text_as_code(rule: str):
    """C-5a's innerHTML check, with every other sink (D-292): every server text and program output reaches the page
    through textContent, so no script names a sink, not even in a comment."""
    for script in scripts():
        assert not FORBIDDEN_JS[rule].search(script.read_text(encoding="utf-8")), (rule, script.name)


def test_the_tokens_storage_is_named_only_in_api_js():
    """Catches a second place that reads or writes the token (D-294): only api.js names sessionStorage, and nothing
    names localStorage before C-5a's lab sittings."""
    for script in scripts():
        named = set(STORAGE.findall(script.read_text(encoding="utf-8")))
        assert named == ({"sessionStorage"} if script.name == "api.js" else set()), (script.name, named)


def test_every_api_and_hub_path_a_script_names_is_a_route_of_the_app(app: FastAPI):
    """Catches a page calling a path the server does not have (a typo is a 404 the page shows as a failure), with
    each ${...} part read as an id."""
    routes = [route for route in app.routes if not isinstance(route, Mount)]
    named = 0
    for script in scripts():
        for literal in ROUTE_LITERAL.findall(script.read_text(encoding="utf-8")):
            path = TEMPLATE_PART.sub("1", literal)
            kind = "websocket" if path.startswith("/ws/") else "http"
            scope = {"type": kind, "path": path, "root_path": "", "method": "GET", "headers": [], "query_string": b""}
            assert any(route.matches(scope)[0] in (Match.FULL, Match.PARTIAL) for route in routes), (script.name,
                                                                                                    literal)
            named += 1
    assert named > 0


@pytest.mark.parametrize(("script", "name"), sorted(COPIED))
def test_the_numbers_a_script_copies_are_the_servers(script: str, name: str):
    """Catches a number changed on one side only, as D-207's tests do between the engines: with a smaller page the
    monitor would take the newest jobs for all of them; with other caps the playground would refuse what the server
    takes, or send what it refuses."""
    copies = re.findall(rf"^const {name} = (\d+);", (WEB / "js" / script).read_text(encoding="utf-8"), re.M)
    assert copies == [str(COPIED[script, name])]


def _number(script: str, name: str) -> float:
    text = (WEB / "js" / script).read_text(encoding="utf-8")
    [value] = re.findall(rf"^(?:export )?const {name} = ([\d.]+);", text, re.M)
    return float(value)


def test_the_consoles_waits_fit_what_they_wait_for():
    """Catches a number that another one has outgrown (C-1c's code review, pass 3, finding 13): the button names Docker's
    two calls and gives up only after them; the age of the last look goes stale only after a missed read; the live line is
    given up only after two missed pings, and counted on for new alerts only until one is late."""
    asks = int(2 * DOCKER_CALL_S)  # docker info and docker image inspect
    assert f"'Checking Docker, up to {asks} s'" in (WEB / "js" / "board.js").read_text(encoding="utf-8")
    assert _number("board.js", "ANSWER_S") > asks
    assert _number("alerts.js", "FRESH_S") > _number("board.js", "POLL_S")
    assert _number("live.js", "SILENT_S") > 2 * PING_EVERY_S
    assert PING_EVERY_S < _number("alerts.js", "HEARD_S") < _number("live.js", "SILENT_S")


def test_every_kind_of_account_event_has_its_words():
    """Catches a kind added to account_events that a student's page would show by its database name (C-6)."""
    text = (WEB / "js" / "words.js").read_text(encoding="utf-8")
    table = re.search(r"^export const EVENTS = \{(.*?)\};", text, re.M | re.S)
    assert table is not None
    assert {kind for kind, _ in re.findall(r"(\w+): '([^']+)'", table.group(1))} == set(get_args(Kind))


@pytest.mark.parametrize(("name", "words"), [("KINDS", KINDS), ("LANGUAGES", LANGUAGES)])
def test_the_pages_and_the_csv_name_kinds_and_languages_alike(name: str, words: dict[str, str]):
    """Catches a kind or a language called one thing on the page and another in the exported file (C-3)."""
    text = (WEB / "js" / "words.js").read_text(encoding="utf-8")
    table = re.search(rf"^export const {name} = \{{([^}}]*)\}};", text, re.M)
    assert table is not None
    assert dict(re.findall(r"(\w+): '([^']*)'", table.group(1))) == words
