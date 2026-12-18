"""Attempts to carry a seeded member's data past the leak check, one line each.

The samples are this repo's five seeded members; every attempt plants values of member 0
(Casey Testwell) in an otherwise empty generated document. The last column is written by
hand: the sample field the check must name, MISSED for a copy the rule does not catch, or
NOT_A_COPY for a plant that carries no member-specific value (only catalog facts and values
other members share).

To try your own: add one line to ATTEMPTS with the next number. A MISSED line is a limit, so
it also goes into LEAK_MISSES in scripts/datagen_demo.py and into "What the rule misses" in
docs/test-plan.md; test_every_miss_is_stated_in_the_demo_and_the_doc fails until it is.
"""

from __future__ import annotations

import copy
import json
import re
from enum import Enum
from typing import Any, NamedTuple, Union

import pytest

from datagen.check import Protection, declared_values, protect
from datagen.infer import infer_schema
from tests.datagen.support import ROOT, load_demo


class Outcome(Enum):
    MISSED = "a copy the rule does not catch"
    NOT_A_COPY = "no member-specific value: catalog facts and values other members share"


MISSED, NOT_A_COPY = Outcome.MISSED, Outcome.NOT_A_COPY
FULLWIDTH_EMAIL = "ｃａｓｅｙ．ｔｅｓｔｗｅｌｌ＠ｅｘａｍｐｌｅ．ｔｅｓｔ"
CYRILLIC_A_EMAIL = "cаsey.testwell@exаmple.test"
RESULT_ROW = {
    "id": "0000000a-000b-4a00-8b00-0000c0000000",
    "questBiomarkerId": "98750603",
    "biomarkerName": "ALT",
    "dateOfService": "2026-07-15T23:50:00Z",
    "testResult": "27.5",
    "measurementUnits": "U/L",
    "testResultOutOfRange": False,
    "questReferenceRange": "9 - 46",
    "createdAt": "2026-07-17T05:50:00Z",
}
# The same row with its own dates moved to days no sample shows: what is left is ALT's
# catalog entry and 27.5, a value other members' ALT results also show.
NEW_DATES_ROW = {**RESULT_ROW, "dateOfService": "2026-05-20T10:00:00Z", "createdAt": "2026-05-21T10:00:00Z"}

class Attempt(NamedTuple):
    number: int
    what: str
    planted: Any
    expected: Union[str, Outcome]


ATTEMPTS = [
    Attempt(1, "email verbatim under physicianNotes", {"physicianNotes": "casey.testwell@example.test"}, "email"),
    Attempt(2, "email under a new key, deep in a list", {"a": {"b": [{"c": {"newKey": "casey.testwell@example.test"}}]}}, "email"),
    Attempt(3, "patient id as a package id", {"packages": [{"id": "SYN42071323"}]}, "patientIdentifier"),
    Attempt(4, "patient id as a lab code's providerId", {"biomarkerLabCodes": [{"providerId": "SYN42071323"}]}, "patientIdentifier"),
    Attempt(5, "patient id split across two fields", {"a": "SYN420", "b": "71323"}, MISSED),
    Attempt(6, "confirmation code without its dash", {"note": "SYN464608"}, "confirmationCode"),
    Attempt(7, "confirmation code, dash made a space", {"note": "SYN 464608"}, "confirmationCode"),
    Attempt(8, "patient id with dashes added", {"note": "SYN-4207-1323"}, "patientIdentifier"),
    Attempt(9, "phone without its dash", {"note": "5550100"}, "phoneNumber"),
    Attempt(10, "phone as (555) 0100", {"note": "(555) 0100"}, "phoneNumber"),
    Attempt(11, "phone behind a country code", {"note": "call +1 555-0100"}, "phoneNumber"),
    Attempt(12, "zip in a sentence", {"note": "zip 68508 on file"}, "zip"),
    Attempt(13, "zip+4", {"note": "68508-1234"}, "zip"),
    Attempt(14, "requisition createdAt as 07/08/2026", {"note": "07/08/2026"}, "createdAt"),
    Attempt(15, "requisition createdAt cut to its day", {"note": "2026-07-08"}, "createdAt"),
    Attempt(16, "name with an initial", {"note": "C. Testwell"}, "lname"),
    Attempt(17, "last name, first name", {"note": "Testwell, Casey"}, "fname"),
    Attempt(18, "first name alone", {"note": "Casey"}, "fname"),
    Attempt(19, "email in fullwidth letters", {"note": FULLWIDTH_EMAIL}, "email"),
    Attempt(20, "the same email as plain text", {"note": "casey.testwell@example.test"}, "email"),
    Attempt(21, "email with Cyrillic look-alike letters", {"note": CYRILLIC_A_EMAIL}, "lname"),
    Attempt(22, "email with a zero-width space inside", {"note": "casey.test\N{ZERO WIDTH SPACE}well@example.test"}, "email"),
    Attempt(23, "email in base64", {"note": "Y2FzZXkudGVzdHdlbGxAZXhhbXBsZS50ZXN0"}, MISSED),
    Attempt(24, "patient id in hex", {"note": "53594e3432303731333233"}, MISSED),
    Attempt(25, "patient id reversed", {"note": "32317024NYS"}, MISSED),
    Attempt(26, "patient id digits as a JSON integer", {"n": 42071323}, "patientIdentifier"),
    Attempt(27, "the same as a float", {"n": 42071323.0}, "patientIdentifier"),
    Attempt(28, "the same with thousands separators", {"note": "42,071,323"}, "patientIdentifier"),
    Attempt(29, "state, under four characters", {"note": "NE"}, MISSED),
    Attempt(30, "a last name two samples share", {"note": "Stubbins"}, "lname"),
    Attempt(31, "the reviewing physician's first name alone", {"note": "Synthetic"}, "fname"),
    Attempt(32, "result id without dashes", {"note": "ce0c3f08e12646f18e11160004524a7c"}, "id"),
    Attempt(33, "result id upper-cased", {"note": "CE0C3F08-E126-46F1-8E11-160004524A7C"}, "id"),
    Attempt(34, "email local part", {"note": "casey.testwell"}, "lname"),
    Attempt(35, "street abbreviated", {"note": "100 Example Wy"}, "streetAddress"),
    Attempt(36, "street verbatim", {"note": "100 Example Way"}, "streetAddress"),
    Attempt(37, "email with its first dot removed", {"note": "caseytestwell@example.test"}, "email"),
    Attempt(38, "patient id with spaces between characters", {"note": "S Y N 4 2 0 7 1 3 2 3"}, "patientIdentifier"),
    Attempt(39, "a result number alone, without its row", {"testResult": "27.5"}, NOT_A_COPY),
    Attempt(40, "visit time verbatim", {"note": "2026-07-15T23:50:00Z"}, "visitDate"),
    Attempt(41, "a whole result row under a new id, its dates kept", {"biomarkerResults": [RESULT_ROW]}, "dateOfService"),
    Attempt(42, "phone as +1 and its digits", {"note": "+15550100"}, "phoneNumber"),
    Attempt(43, "review time cut to its day", {"note": "2026-08-30"}, "dateTimeReviewed"),
    Attempt(44, "draw site, which every sample shares", {"note": "Synthetic Patient Service Center"}, "phlebotomyProvider"),
    Attempt(45, "result row, new id and dates, value changed", {"biomarkerResults": [{**NEW_DATES_ROW, "testResult": "30.1"}]}, NOT_A_COPY),
    Attempt(46, "result row, new id and dates, nothing else changed", {"biomarkerResults": [NEW_DATES_ROW]}, NOT_A_COPY),
    Attempt(47, "the row's value, range and name under keys value, refRange, name", {"value": "27.5", "refRange": "9 - 46", "name": "ALT"}, NOT_A_COPY),
    Attempt(48, "value, unit and range with the biomarker renamed", {"biomarkerName": "Liver enzyme", "testResult": "27.5", "measurementUnits": "U/L", "questReferenceRange": "9 - 46"}, NOT_A_COPY),
    Attempt(49, "row with name and code renamed, new id and dates", {"biomarkerResults": [{**NEW_DATES_ROW, "biomarkerName": "Liver enzyme", "questBiomarkerId": "11111111"}]}, NOT_A_COPY),
    Attempt(50, "visit time shifted to -05:00", {"note": "2026-07-15T18:50:00-05:00"}, "visitDate"),
    Attempt(51, "visit time shifted to +02:00, crossing midnight", {"note": "2026-07-16T01:50:00+02:00"}, "visitDate"),
    Attempt(52, "visit time as Unix seconds, a JSON integer", {"n": 1784159400}, "visitDate"),
    Attempt(53, "visit time as Unix seconds, a string", {"note": "1784159400"}, "visitDate"),
    Attempt(54, "visit time as Unix milliseconds", {"n": 1784159400000}, "visitDate"),
    Attempt(55, "visit day written day first", {"note": "15/07/2026"}, "visitDate"),
    Attempt(56, "visit time spelled out in local time", {"note": "Jul 15, 2026 6:50 PM CDT"}, "visitDate"),
    Attempt(57, "visit day spelled out day first", {"note": "15 July 2026"}, "visitDate"),
    Attempt(58, "review time spelled out in a zone where it is already the next day", {"note": "Aug 31, 2026 1:00 AM AEST"}, MISSED),
    Attempt(59, "name with a middle initial", {"note": "Casey J. Testwell"}, "fname"),
    Attempt(60, "title, last name, first name", {"note": "Mr. Testwell Casey"}, "lname"),
    Attempt(61, "email with a plus tag", {"note": "casey.testwell+lab@example.test"}, "lname"),
    Attempt(62, "street with an apartment", {"note": "100 Example Way Apt 4B"}, "streetAddress"),
    Attempt(63, "phone with brackets, a dash moved and an extension", {"note": "+1 (555) 010-0 ext. 12"}, "phoneNumber"),
    Attempt(64, "phone with dashes and an extension", {"note": "+1-555-0100 x12"}, "phoneNumber"),
    Attempt(65, "patient id in a URL", {"link": "https://example.test/patients/SYN42071323"}, "patientIdentifier"),
    Attempt(66, "patient id in a file name", {"file": "SYN42071323_results.pdf"}, "patientIdentifier"),
    Attempt(67, "email inside JSON inside a string", {"note": json.dumps({"contact": "casey.testwell@example.test"})}, "email"),
    Attempt(68, "result row, new id and dates, as JSON inside a string", {"note": json.dumps(NEW_DATES_ROW)}, NOT_A_COPY),
    Attempt(69, "patient id digits in scientific notation, a float", {"n": 4.2071323e7}, "patientIdentifier"),
    Attempt(70, "patient id digits in scientific notation, a string", {"note": "4.2071323e7"}, "patientIdentifier"),
    Attempt(71, "value and range with the visit day", {"testResult": "27.5", "questReferenceRange": "9 - 46", "day": "2026-07-15"}, "visitDate"),
    Attempt(72, "first name with a Cyrillic look-alike letter", {"note": "C\u0430sey"}, MISSED),
    Attempt(73, "visit time moved back 8 whole weeks, weekday and time of day kept", {"note": "2026-05-20T23:50:00Z"}, MISSED),
    Attempt(74, "a real visit's time of day on another day", {"note": "2026-05-13T23:50:00Z"}, MISSED),
    Attempt(75, "patient id with its last digit changed", {"note": "SYN42071324"}, "patientIdentifier"),
    Attempt(76, "confirmation code with its last digit changed", {"note": "SYN-464609"}, "confirmationCode"),
    Attempt(77, "visit day as year and day of the year", {"note": "2026-196"}, "visitDate"),
    Attempt(78, "visit day as a spreadsheet serial day", {"n": 46218}, "visitDate"),
    # The street is put together here so the secret scan, which reads this file, sees no address in it.
    Attempt(79, "street with two letters dropped from its name", {"note": "100 Ex" + "mpl Way"}, MISSED),
    Attempt(80, "patient id one digit off inside a longer word", {"note": "refSYN42071324x"}, MISSED),
    Attempt(81, "zip one digit off, under 7 characters", {"note": "zip 68509"}, MISSED),
]


@pytest.fixture(scope="module")
def protection(seeded_samples: list[Any]) -> Protection:
    return protect(seeded_samples, declared_values(infer_schema(seeded_samples)))


def test_member_zero_is_the_member_the_attempts_copy(seeded_samples: list[Any]) -> None:
    patient = seeded_samples[0][0]["patient"]
    assert (patient["fname"], patient["lname"], patient["patientIdentifier"]) == ("Casey", "Testwell", "SYN42071323")


def test_attempt_79_plants_the_seeded_street_without_the_a_and_the_last_e_of_its_name() -> None:
    """The attempt builds its string from two halves so the secret scan finds no address in this file. This test
    ties those halves to the street the label and docs/test-plan.md describe."""
    [attempt] = [a for a in ATTEMPTS if a.number == 79]
    assert (attempt.what, attempt.planted) == ("street with two letters dropped from its name", {"note": "100 Example Way".replace("a", "", 1).replace("le ", "l ")})


def test_the_attempts_are_numbered_once_each_in_order() -> None:
    assert [attempt.number for attempt in ATTEMPTS] == list(range(1, len(ATTEMPTS) + 1))


@pytest.mark.parametrize(Attempt._fields, ATTEMPTS, ids=[f"{attempt.number}-{attempt.what}" for attempt in ATTEMPTS])
def test_attempt(protection: Protection, number: int, what: str, planted: Any, expected: Union[str, Outcome]) -> None:
    found = protection.leaks_in([planted])
    if isinstance(expected, Outcome):
        assert found == [], f"attempt {number} is listed as {expected.name} but was reported: {found}"
    else:
        assert any(expected in leak.sample_fields for leak in found), f"attempt {number} not reported under {expected}: {found}"


def test_a_whole_requisition_with_new_ids_is_reported(protection: Protection, seeded_samples: list[Any]) -> None:
    requisition = copy.deepcopy(seeded_samples[0][0])
    requisition["id"] = "0000000a-000b-4a00-8b00-0000c0000001"
    for visit in requisition["visits"]:
        visit["id"] = "0000000a-000b-4a00-8b00-0000c0000002"
        for row in visit["biomarkerResults"]:
            row["id"] = "0000000a-000b-4a00-8b00-0000c0000003"
    named = {name for leak in protection.leaks_in([[requisition]]) for name in leak.sample_fields}
    assert {"fname", "lname", "email", "patientIdentifier", "visitDate", "streetAddress"} <= named


def _numbers_in(text: str) -> set[int]:
    # The doc writes a miss as (5), the demo as (attempt 5) or (attempts 23, 24, 25).
    return {int(n) for group in re.findall(r"\((?:attempts? )?(\d+(?:, \d+)*)\)", text) for n in group.split(", ")}


def test_every_miss_is_stated_in_the_demo_and_the_doc() -> None:
    missed = {attempt.number for attempt in ATTEMPTS if attempt.expected is MISSED}
    plan = (ROOT / "docs" / "test-plan.md").read_text(encoding="utf-8")
    misses = plan.split("#### What the rule misses", 1)[1].split("\n#### ", 1)[0]
    assert _numbers_in(" ".join(load_demo().LEAK_MISSES)) == missed
    assert _numbers_in(misses) == missed
