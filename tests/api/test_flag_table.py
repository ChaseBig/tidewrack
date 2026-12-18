"""Flags for hand-typed results, with no shared classifier between the app and the test.

Every other flag test takes its expected value from `generator/` and `oracles/`. This
file was written when the app classified with `oracles/` too, so a wrong rule there could
pass on both sides. The app now reads ranges and results with its own code
(app/flagging.py, compared with the answer key in test_flag_differential.py), and these
rows stay as a third source that neither of the two wrote.

The rows below were typed by hand from how a lab report reads. Each one is sent through
the lab feed as a new result and read back from the results API. This file imports
nothing from `oracles/` or `generator/`, and the last test checks that it stays that way.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Iterator, Optional

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

TOKEN = "flag-table-feed-value"

# (reference range as the lab prints it, result as the lab prints it, flag the member should see)
ROWS: list[tuple[Optional[str], str, str]] = [
    # A two-sided range includes both of its ends.
    ("65-99", "82", "in_range"),
    ("65-99", "65", "in_range"),
    ("65-99", "99", "in_range"),
    ("65-99", "100", "above"),
    ("65-99", "64", "below"),
    ("3.5 - 5.3 mmol/L", "5.4", "above"),
    # One-sided ranges: "<5.7" excludes 5.7, "> OR = 40" includes 40.
    ("<5.7", "5.6", "in_range"),
    ("<5.7", "5.7", "above"),
    ("> OR = 40 mg/dL", "40", "in_range"),
    ("> OR = 40 mg/dL", "39", "below"),
    ("< OR = 5.0", "5.0", "in_range"),
    # Censored results. "<20" means somewhere under 20, so it sits inside "<20" and "<100".
    ("<20", "<20", "in_range"),
    ("<100", "<20", "in_range"),
    ("< 150", ">300", "above"),
    ("> OR = 60", "<15", "below"),
    # "<50" against 40-100 could be 30 or 45, so the app must not pick a side.
    ("40-100", "<50", "indeterminate"),
    # Words.
    ("NEGATIVE", "NEGATIVE", "qualitative_match"),
    ("NEGATIVE", "POSITIVE", "qualitative_mismatch"),
    ("NOT DETECTED", "DETECTED", "qualitative_mismatch"),
    ("NEGATIVE", "3.2", "indeterminate"),
    # Titers compare by dilution: 1:80 is a stronger reaction than 1:40.
    ("<1:40", "1:80", "above"),
    ("<1:40", "<1:40", "in_range"),
    # No range printed: the app must not call the result in range.
    (None, "12.5", "no_range"),
    # Quest's inclusive form in a result: "> OR = 60" is 60 or more. "< OR = 5" may be 5 itself, which "< 5" leaves out.
    ("> OR = 60 mL/min/1.73m2", "> OR = 60", "in_range"),
    ("65 - 99", "> OR = 400", "above"),
    ("< 5", "< OR = 5", "indeterminate"),
    ("65 - 99", "< OR = 64.9", "below"),
    # The same number in the result and in a cutoff that points the same way. The result may be the number itself, so
    # it is in range where the cutoff takes the number in and is not placed where the cutoff leaves it out.
    ("> 20", "> OR = 20", "indeterminate"),
    (">= 20", "> OR = 20", "in_range"),
    ("< OR = 5", "< OR = 5", "in_range"),
    ("<= 5", "< OR = 5", "in_range"),
    # The same number in a cutoff that points the other way. Every value the result allows is out of range where the
    # cutoff leaves the number out; where it takes the number in, the number itself is in range and the rest is not.
    ("< 20", "> OR = 20", "above"),
    ("< OR = 20", "> OR = 20", "indeterminate"),
    ("> 5", "< OR = 5", "below"),
    ("> OR = 5", "< OR = 5", "indeterminate"),
    # Against a two-sided range, which includes both of its ends. On the end the result points away from, the bare
    # sign is wholly out of range and Quest's form is not, because it may be the end itself.
    ("65 - 99", ">99", "above"),
    ("65 - 99", "> OR = 99", "indeterminate"),
    ("65 - 99", "<65", "below"),
    ("65 - 99", "< OR = 65", "indeterminate"),
    # On the other end and inside the range, the result allows values in range and values past the end it points to.
    ("65 - 99", "> OR = 65", "indeterminate"),
    ("65 - 99", "> OR = 82", "indeterminate"),
    ("65 - 99", "< OR = 99", "indeterminate"),
    ("65 - 99", "< OR = 82", "indeterminate"),
    # "OR =" after a sign that has its own "=" says "or equal" twice. No range or result in the member data this repo
    # was built from has such a form, so the text is taken as garbled and is not read, in a result or in a range; each
    # row would be in range if the extra words were ignored.
    ("<= 5", "<= OR = 5", "indeterminate"),
    (">= 20", ">= OR = 20", "indeterminate"),
    ("<= OR = 5", "4", "indeterminate"),
    (">= OR = 20", "25", "indeterminate"),
    ("=< OR = 5", "4", "indeterminate"),
    ("=> OR = 20", "25", "indeterminate"),
    # Urine microscopy: only a cutoff with no lower end gives a word a number. Under "5 or fewer" nothing seen is a
    # count of zero, which is in range. "2 or more" has a lower end, so the word is not placed against it.
    ("< OR = 5 /HPF", "NONE SEEN", "in_range"),
    ("> OR = 2", "NONE SEEN", "indeterminate"),
    # A word after a censored number: NEG leaves the number to decide, DETECTED overrules it.
    ("<1.0", "<1.0 NEG", "in_range"),
    ("<20 NOT DETECTED", "<20 DETECTED", "qualitative_mismatch"),
    # A dipstick grade where nothing is expected.
    ("NEGATIVE", "3+", "qualitative_mismatch"),
    # Quest's mark for a calculated result, and a Z score with its sign printed apart.
    ("2.0 - 5.0 (calc)", "5.1", "above"),
    ("< 130 mg/dL (calc)", "129", "in_range"),
    ("-3.7 - + 3.7 SD", "-3.8", "below"),
    # Quest's expected urine color, urine appearance and LDL pattern.
    ("YELLOW", "YELLOW", "qualitative_match"),
    ("CLEAR", "CLOUDY", "qualitative_mismatch"),
    ("A", "B", "qualitative_mismatch"),
    # No range beside words and beside an allergy class.
    (None, "RH(D) POSITIVE", "no_range"),
    (None, "0/1", "no_range"),
    # The lab's own mark: H beside a number inside the range is not overruled, and H beside one above it agrees.
    ("4 - 6", "5.4 H", "indeterminate"),
    ("9 - 46", "52 H", "above"),
    # No result, and a range that is a note and not a range.
    ("65 - 99", "TNP", "indeterminate"),
    ("See Note:", "88.4", "indeterminate"),
    # A titer range with no sign runs up to and including its dilution.
    ("1:40", "1:40", "in_range"),
    ("<1:40", "1:40", "above"),
    # Words after a range that are not a unit: the range has no upper end the app can trust.
    ("65 - 99 OR HIGHER", "150", "indeterminate"),
]

OUT_OF_RANGE = {"above", "below", "qualitative_mismatch"}


@pytest.fixture(scope="module")
def app() -> Iterator[TestClient]:
    with TestClient(create_app(faults=frozenset(), feed_token=TOKEN)) as client:
        yield client


@pytest.fixture(scope="module")
def member(app: TestClient) -> tuple[str, str]:
    """(member id, requisition id) of the seeded reviewed member, read over HTTP."""
    member_id = next(m["id"] for m in app.get("/demo/members").json() if m["label"] == "reviewed")
    requisitions = app.get(f"/members/{member_id}/requisitions", headers={"X-Member-Id": member_id}).json()
    return member_id, requisitions[0]["id"]


def _row(app: TestClient, member_id: str, result_id: str) -> dict[str, Any]:
    rows = app.get(f"/members/{member_id}/results", headers={"X-Member-Id": member_id}).json()
    return next(r for r in rows if r["id"] == result_id)


@pytest.mark.parametrize(("index", "range_text", "result_text", "flag"), [(i, *row) for i, row in enumerate(ROWS)], ids=[f"{r[1]} against {r[0]}" for r in ROWS])
def test_a_hand_typed_result_gets_the_flag_a_reader_expects(
    app: TestClient, member: tuple[str, str], index: int, range_text: Optional[str], result_text: str, flag: str
) -> None:
    member_id, requisition_id = member
    result_id = f"flag-table-{index:02d}"
    message = {
        "message_id": f"flag-table-msg-{index:02d}",
        "member_id": member_id,
        "requisition_id": requisition_id,
        "result_id": result_id,
        "version": 1,
        "status": "final",
        "result": {
            "questBiomarkerId": f"9{index:04d}",
            # An untiered catalog name: a result whose code and name the catalog does not list is withheld for a clinician.
            "biomarkerName": "HDL Cholesterol",
            "dateOfService": "2026-07-15T14:05:00.000Z",
            "testResult": result_text,
            "measurementUnits": None,
            "questReferenceRange": range_text,
            "testResultOutOfRange": flag in OUT_OF_RANGE,
        },
    }
    delivered = app.post("/feed/lab-results", content=json.dumps(message).encode(), headers={"X-Feed-Token": TOKEN, "Content-Type": "application/json"})
    assert delivered.status_code == 202, delivered.text
    assert delivered.json()["outcome"] == "applied"
    shown = _row(app, member_id, result_id)
    assert shown["display"] == result_text
    assert shown["reference_range"] == range_text
    assert shown["flag"] == flag


def test_the_table_covers_every_flag_the_api_can_return() -> None:
    assert {flag for _, _, flag in ROWS} == {"in_range", "above", "below", "qualitative_match", "qualitative_mismatch", "no_range", "indeterminate"}


def test_this_file_shares_no_classifier_with_the_app() -> None:
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & {"oracles", "generator", "tests"}
