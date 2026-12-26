"""The class list a teacher uploads: a CSV file as Excel writes it, read into USNs and names (slice E4-10; D-376, D-377).

parse() takes the file's bytes and knows no database. It reads UTF-8 with or without a byte order mark, and else
Windows-1252, which is what plain "CSV" is; cells apart by comma, semicolon or tab; title lines, a serial number column,
blank lines and other columns do not matter. All rows or none: the first bad line is an ApiError(400) that names it and
says what to do. The work is one pass over the text, which the edge caps at LIST_MAX_BYTES.

read_name() and read_usn() are also how a name or a user ID typed by staff is read.
"""
from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import chain
from typing import Final, NamedTuple

from app.common.errors import ApiError
from app.e4_monitoring.auth import USER_ID, canonical

LIST_MAX_BYTES: Final = 262_144      # 256 KiB: 500 rows of the longest names fit (D-377)
ROWS_MAX: Final = 500
NAME_MAX: Final = 100                # characters, users_name_ck
HEADER_WITHIN: Final = 10            # filled lines in which a header is looked for: titles come before it
HEAD: Final = 8192                   # characters looked at to tell what stands between the cells
SEPARATORS: Final = ("\t", ";", ",")  # as many of two of them: the one that names have least
USN_HEADERS: Final = frozenset({"usn", "usn no", "usn number", "user_id", "user id"})  # as _header() reads a cell
NAME_HEADERS: Final = frozenset({"name", "student name", "student's name", "students name", "full name", "name of the student",
                                 "name of student"})
WORKBOOKS: Final = (b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")  # .xlsx, .xls
JOINERS: Final = "\u200c\u200d"      # they shape letters in Kannada and other scripts, and show nothing themselves
WORKBOOK: Final = "this is an Excel workbook: save it as CSV UTF-8 and choose that file"
NOT_TEXT: Final = "the file is not text that can be read: save it as CSV UTF-8"
NOBODY: Final = "the file has no students in it"
TOO_MANY: Final = f"the list has more than {ROWS_MAX} students: split the class"
QUESTION_MARK: Final = ("has a ? in it, which Excel writes for a letter it cannot keep: save the list as CSV UTF-8")


UNHEADED: Final = ". No line has the headings USN and Name: give the two columns these names"


class Listed(NamedTuple):
    """One student of a list: the line of the file as Excel numbers its rows, the USN as canonical() counts it, the name."""
    line: int
    user_id: str
    name: str


@dataclass(frozen=True)
class ClassList:
    rows: list[Listed]
    read_as: str  # UTF-8 or Windows-1252, shown to the teacher, who sees at once whether the names came out right


class Unreadable(ValueError):
    """A USN or a name that cannot be used; its text says why, without naming whose it is."""


def one_line(text: str) -> str:
    """text without the spaces around it and with one space for each run of them, a no-break space and a line break in a
    cell included."""
    return " ".join(text.split())


def read_usn(text: str) -> str:
    """The user ID as canonical() counts it; Unreadable for what is none."""
    user_id = canonical(one_line(text))
    if not user_id:
        raise Unreadable("the USN is missing")
    if USER_ID.fullmatch(user_id) is None:
        raise Unreadable("a USN has 3 to 32 letters, digits, dots, dashes or underscores")
    if not any("0" <= letter <= "9" for letter in user_id):
        raise Unreadable(f"{user_id} is not a USN: it has no digit")
    return user_id


def read_name(text: str) -> str:
    """A person's name on one line, 1 to NAME_MAX characters that can be shown; Unreadable for any other."""
    name = one_line(text)
    if not name:
        raise Unreadable("is missing")
    if len(name) > NAME_MAX:
        raise Unreadable(f"has more than {NAME_MAX} characters")
    if any(not letter.isprintable() and letter not in JOINERS or letter == "\ufffd" for letter in name):
        raise Unreadable("has a character that cannot be shown")
    return name


def typed_name(text: str) -> str:
    """A name that somebody types on a page, of a person or of a class: read_name(), with its refusal as the page's 400."""
    try:
        return read_name(text)
    except Unreadable as bad:
        raise ApiError(400, str(bad), "name") from None


def parse(data: bytes) -> ClassList:
    """The students of the file data, in its order. ApiError(400) on the field file for a file that is no such list."""
    if data.startswith(WORKBOOKS):
        raise _refused(WORKBOOK)
    text, read_as = _text(data)
    rows: list[Listed] = []
    lines: dict[str, int] = {}
    headed, students = _students(_filled(text))
    for line, usn_cell, name_cell in students:
        try:
            user_id = read_usn(usn_cell)
        except Unreadable as bad:
            raise _refused(f"line {line}: {bad}{'' if headed or rows else UNHEADED}") from None
        try:
            name = read_name(name_cell)
            if "?" in name:
                raise Unreadable(QUESTION_MARK)
            if not headed and _is_usn(name):  # roll numbers, then USNs: accounts that nothing could delete again
                raise Unreadable(f"is a USN itself{UNHEADED}")
        except Unreadable as bad:
            raise _refused(f"line {line}: the name of {user_id} {bad}") from None
        if user_id in lines:
            raise _refused(f"line {line}: {user_id} is in the list twice (line {lines[user_id]})")
        if len(rows) == ROWS_MAX:
            raise _refused(TOO_MANY)
        lines[user_id] = line
        rows.append(Listed(line, user_id, name))
    if not rows:
        raise _refused(NOBODY)
    return ClassList(rows, read_as)


def _is_usn(text: str) -> bool:
    try:
        read_usn(text)
    except Unreadable:
        return False
    return True


def _refused(said: str) -> ApiError:
    return ApiError(400, said, "file")


def _text(data: bytes) -> tuple[str, str]:
    for encoding, named in (("utf-8-sig", "UTF-8"), ("cp1252", "Windows-1252")):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" in text:  # UTF-16, which "Unicode Text" of Excel is, or no text at all
            break
        return text, named
    raise _refused(NOT_TEXT)


def _header(cells: list[str]) -> tuple[int, int] | None:
    """The columns of the USN and of the name when cells are a header, in any capitals, with a full stop or a colon
    behind a heading and either apostrophe in it."""
    named = [one_line(cell).lower().replace("\u2019", "'").rstrip(" .:") for cell in cells]
    usn = next((n for n, cell in enumerate(named) if cell in USN_HEADERS), None)
    name = next((n for n, cell in enumerate(named) if cell in NAME_HEADERS), None)
    return None if usn is None or name is None else (usn, name)


def _separator(text: str) -> str:
    """What stands between the cells: that of the header, wherever it is found, else the one that occurs most."""
    head = text[:HEAD]
    lines = head.replace("\r", "\n").split("\n")
    for separator in SEPARATORS:
        if any(separator in line and _header(line.replace('"', "").split(separator)) for line in lines):
            return separator
    return max(SEPARATORS, key=head.count)


def _filled(text: str) -> Iterator[tuple[int, list[str]]]:
    """The rows with anything in them, each with its number, blank ones counted and one with a line break in a cell once,
    as Excel numbers them."""
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=_separator(text), strict=True)
    line = 0
    try:
        for line, cells in enumerate(reader, 1):
            if any(cell and not cell.isspace() for cell in cells):
                yield line, cells
    except csv.Error as exc:  # its text quotes no cell
        said = "a quote is opened and never closed" if "end of data" in str(exc) else "cannot be read: check its quotes"
        raise _refused(f"line {line + 1}: {said}") from None


def _students(filled: Iterator[tuple[int, list[str]]]) -> tuple[bool, Iterator[tuple[int, str, str]]]:
    """Whether the first HEADER_WITHIN rows hold a header, and (line, USN cell, name cell) of each row below it, or of
    every row, USN first, without one."""
    first = [row for _, row in zip(range(HEADER_WITHIN), filled, strict=False)]
    for n, (_, cells) in enumerate(first):
        found = _header(cells)
        if found is not None:
            return True, _pairs(chain(first[n + 1:], filled), *found)
    return False, _pairs(chain(first, filled), 0, 1)


def _pairs(filled: Iterable[tuple[int, list[str]]], usn: int, name: int) -> Iterator[tuple[int, str, str]]:
    """A row with neither, such as a serial number alone, is left out."""
    for line, cells in filled:
        pair = (cells[usn] if usn < len(cells) else "", cells[name] if name < len(cells) else "")
        if any(cell and not cell.isspace() for cell in pair):
            yield line, *pair
