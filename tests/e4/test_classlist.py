"""The class list a teacher uploads, as Excel writes it (E4-10, docs/plans/E4-10.md section 2.5 and step 3): no database."""
from __future__ import annotations

import csv
import io

import pytest

from app.common.errors import ApiError
from app.e4_monitoring import classlist
from app.e4_monitoring.classlist import ROWS_MAX, parse

ASHA, RAVI = ("01FE24BCS034", "Asha Rao"), ("01FE24BCS035", "Ravi K")
UNHEADED = ". No line has the headings USN and Name: give the two columns these names"
PLAIN = "USN,Name\r\n01FE24BCS034,Asha Rao\r\n01FE24BCS035,Ravi K\r\n"


def rows(data: bytes) -> list[tuple[str, str]]:
    return [(row.user_id, row.name) for row in parse(data).rows]


@pytest.mark.parametrize("text", [
    PLAIN,
    PLAIN.replace("\r\n", "\n"),
    PLAIN.replace("\r\n", "\r"),                                                      # an old Mac's
    PLAIN.replace(",", ";"),                                                          # Excel in a comma decimal locale
    PLAIN.replace(",", "\t"),                                                         # "Text (Tab delimited)"
    PLAIN.removesuffix("\r\n"),
    "01FE24BCS034,Asha Rao\r\n01FE24BCS035,Ravi K\r\n",                               # no header: USN, then name
    "usn , NAME\r\n 01fe24bcs034 ,  Asha   Rao\r\n01fe24bcs035,Ravi\u00a0K\r\n",      # capitals, spaces, a no-break space
    "Name of the Student,Student USN,USN\r\nAsha Rao,x,01FE24BCS034\r\nRavi K,y,01FE24BCS035\r\n",
    "KLE Tech,,,\r\n5th Semester A,,,\r\n,,,\r\nSl No,USN,Student Name,Phone\r\n1,01FE24BCS034,Asha Rao,99\r\n"
    ",,,\r\n2,01FE24BCS035,Ravi K,98\r\n,,,\r\n,,,\r\n",                              # titles, numbers, blank and filler lines
    'USN,Name\r\n"01FE24BCS034","Asha Rao"\r\n01FE24BCS035,Ravi K,,,\r\n',
    "user_id,name\r\n01FE24BCS034,Asha Rao\r\n01FE24BCS035,Ravi K\r\n",
    "User ID,Name of Student\r\n01FE24BCS034,Asha Rao\r\n01FE24BCS035,Ravi K\r\n",
    "Sl. No,USN No.,Student's Name:\r\n1,01FE24BCS034,Asha Rao\r\n2,01FE24BCS035,Ravi K\r\n",
    "USN Number,Full Name\r\n01FE24BCS034,Asha Rao\r\n01FE24BCS035,Ravi K\r\n",
    "USN.,Student\u2019s Name\r\n01FE24BCS034,Asha Rao\r\n01FE24BCS035,Ravi K\r\n",
], ids=["excel", "lf", "cr", "semicolon", "tab", "no last line end", "no header", "capitals and spaces", "other columns",
        "titles and numbers", "quotes and fillers", "user_id", "User ID", "USN No.", "USN Number", "a curly quote"])
def test_every_way_a_list_is_written_gives_the_same_students(text):
    assert rows(text.encode()) == [ASHA, RAVI]


def test_a_byte_order_mark_is_no_part_of_the_first_cell():
    """Catches utf-8 for utf-8-sig: "CSV UTF-8" of Excel starts with the mark, and without a header the first student's
    USN would be refused; with one, the header would not be found."""
    for text in (PLAIN, PLAIN.partition("\r\n")[2]):
        found = parse(text.encode("utf-8-sig"))
        assert [(row.user_id, row.name) for row in found.rows] == [ASHA, RAVI] and found.read_as == "UTF-8"


def test_plain_csv_is_windows_1252():
    """Excel's plain "CSV" keeps the letters of western Europe in one byte each; the answer says how the file was read."""
    found = parse("USN,Name\r\n01FE24BCS034,José Ñandú\r\n".encode("cp1252"))
    assert (found.rows[0].name, found.read_as) == ("José Ñandú", "Windows-1252")
    assert parse(PLAIN.encode()).read_as == "UTF-8"


def test_names_in_every_script_and_with_commas_are_kept():
    """U+200C and U+200D shape letters in Kannada and stay; quotes keep a comma inside a name."""
    kannada = "\u0ca4\u0ccd\u200c\u0c95\u0cc1 \u0c9c\u0ccd\u200d\u0c9e"
    data = f'USN,Name\r\n1RV24CS001,{kannada}\r\n1RV24CS002,"O\'Neil, Asha ""AJ"" Jr."\r\n'.encode()
    assert rows(data) == [("1RV24CS001", kannada), ("1RV24CS002", 'O\'Neil, Asha "AJ" Jr.')]


def test_each_row_knows_its_line_in_the_file():
    found = parse(b"Title\r\nUSN,Name\r\n\r\n01FE24BCS034,Asha Rao\r\n01FE24BCS035,Ravi K\r\n")
    assert [row.line for row in found.rows] == [4, 5]


def test_a_line_break_in_a_cell_does_not_move_the_lines_below():
    """Catches a refusal that names the student below the one it means: the line is the row that Excel shows."""
    found = parse(b'USN,"Name of the\nStudent"\r\n01FE24BCS034,"Asha\nRao"\r\n\r\n01FE24BCS035,Ravi K\r\n')
    assert [(row.line, row.name) for row in found.rows] == [(2, "Asha Rao"), (4, "Ravi K")]


@pytest.mark.parametrize(("data", "said"), [
    (b"PK\x03\x04rest of a workbook", "this is an Excel workbook: save it as CSV UTF-8 and choose that file"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1old", "this is an Excel workbook: save it as CSV UTF-8 and choose that file"),
    (b"", "the file has no students in it"),
    (b"\r\n,,\r\n", "the file has no students in it"),
    (b"USN,Name\r\n", "the file has no students in it"),
    (b"\xff\xfeU\x00S\x00N\x00", "the file is not text that can be read: save it as CSV UTF-8"),
    (b"USN,Name\r\n01FE24BCS034,A\x00B\r\n", "the file is not text that can be read: save it as CSV UTF-8"),
    (b"USN,Name\r\n01FE24BCS034,Asha\r\nTotal,2\r\n", "line 3: TOTAL is not a USN: it has no digit"),
    (b"USN,Name\r\n01FE 24,Asha\r\n", "line 2: a USN has 3 to 32 letters, digits, dots, dashes or underscores"),
    (b"USN,Name\r\n,Asha\r\n", "line 2: the USN is missing"),
    (b"USN,Name\r\n01FE24BCS034\r\n", "line 2: the name of 01FE24BCS034 is missing"),
    (b"USN,Name\r\n01FE24BCS034,  \r\n", "line 2: the name of 01FE24BCS034 is missing"),
    (b"USN,Name\r\n01FE24BCS034,A\r\n01fe24bcs034,B\r\n", "line 3: 01FE24BCS034 is in the list twice (line 2)"),
    (b"USN,Name\r\n01FE24BCS034,A??a\r\n",
     "line 2: the name of 01FE24BCS034 has a ? in it, which Excel writes for a letter it cannot keep: save the list as CSV "
     "UTF-8"),
    ("USN,Name\r\n01FE24BCS034,A\u202eb\r\n".encode(), "line 2: the name of 01FE24BCS034 has a character that cannot be shown"),
    (b"USN,Name\r\n01FE24BCS034,A\x07b\r\n", "line 2: the name of 01FE24BCS034 has a character that cannot be shown"),
    (b"USN,Name\r\n01FE24BCS034," + b"x" * 101 + b"\r\n", "line 2: the name of 01FE24BCS034 has more than 100 characters"),
    (b"Name,Phone\r\nAsha,99\r\n", "line 1: NAME is not a USN: it has no digit" + UNHEADED),
    (b"Class 5A,,\r\nReg,Pupil\r\n01FE24BCS034,Asha\r\n",
     "line 1: a USN has 3 to 32 letters, digits, dots, dashes or underscores" + UNHEADED),
    (b"01FE24BCS034,Asha\r\nTotal,2\r\n", "line 2: TOTAL is not a USN: it has no digit"),
    (b"101,01FE24BCS034,Asha\r\n102,01FE24BCS035,Ravi\r\n", "line 1: the name of 101 is a USN itself" + UNHEADED),
    (b"01FE24BCS034,Asha\r\n102,01fe24bcs035\r\n", "line 2: the name of 102 is a USN itself" + UNHEADED),
    (b'USN,Name\r\n01FE24BCS034,"Asha\r\n01FE24BCS035,Ravi\r\n', "line 2: a quote is opened and never closed"),
], ids=["xlsx", "xls", "empty", "fillers", "header alone", "utf-16", "nul", "a footer", "a space in a usn", "no usn",
        "one cell", "blank name", "twice", "question marks", "right to left mark", "bell", "long name", "no usn column",
        "unknown headings", "a footer without a header", "roll numbers first", "a usn for a name",
        "open quote"])
def test_a_list_that_cannot_be_used_says_where_and_what_to_do(data, said):
    """All rows or none: the first bad line is named, in the words of the file."""
    with pytest.raises(ApiError) as refused:
        parse(data)
    assert (refused.value.status, refused.value.field, refused.value.error) == (400, "file", said)


def test_500_students_pass_and_one_more_is_refused():
    def of(count: int) -> bytes:
        return ("USN,Name\r\n" + "".join(f"01FE24BCS{n:04d},Student {n}\r\n" for n in range(count))).encode()

    assert ROWS_MAX == 500 and len(rows(of(500))) == 500
    with pytest.raises(ApiError) as refused:
        parse(of(501))
    assert refused.value.error == "the list has more than 500 students: split the class"


@pytest.mark.parametrize("data", [
    b"," * 262_144, b"\r\n" * 131_072, b",\r\n" * 87_381, b'"' * 262_144, b"a" * 262_144, b"1,1\r\n" * 52_428,
    b'"",' * 87_381, b";,\t" * 87_381, "\u00a0".encode() * 131_072, b"USN,Name\r\n1," + b" " * 262_000 + b"x",
], ids=["commas", "line ends", "empty rows", "quotes", "one cell", "rows", "empty quotes", "separators", "spaces",
        "a wide name"])
def test_the_worst_256_kib_are_one_pass(data, monkeypatch):
    """The hostile input budget (D-156): counts, not seconds. The csv reader goes over the text once, stops at the first
    row that is over, and no more than one more cell than a header may hold is looked at in any row."""
    readers: list[int] = []
    real = csv.reader

    def counted(source: io.StringIO, **options: object):
        readers.append(1)
        return real(source, **options)  # type: ignore[call-overload]

    looked: list[int] = []
    clean = classlist.one_line

    def counting(text: str) -> str:
        looked.append(len(text))
        return clean(text)

    monkeypatch.setattr(classlist.csv, "reader", counted)
    monkeypatch.setattr(classlist, "one_line", counting)
    with pytest.raises(ApiError):
        parse(data)
    assert len(readers) <= 1
    assert sum(looked) <= 2 * len(data)
