"""A sample date copied as a whole number (datagen.check.whole_number_forms): its spreadsheet serial day, or its year and day of the year, and the numbers that only look like one.

A copy in serial form is the whole number of days since 1899-12-30 in any generated string or number,
standing as whole words: a thousands separator may split it and a fraction (a time of day) may follow
it. A number whose digits equal a serial day only once its decimal point is dropped is not a copy:
generation draws such numbers by chance, and "4621.9" is not day 46219. The year and day of the year
("2026197") is a copy the same way, as a whole number only: seven digits turn up inside drawn lab codes.
A copied timestamp ("202607161405") is still found, through the day's eight digits (datagen.check.date_forms).
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from datagen.check import declared_values, find_leaks
from datagen.generate import generate_documents
from datagen.infer import infer_schema
from tests.datagen.support import copied

# 2026-07-16 is serial day 46219.
SAMPLES = [{"visitDate": "2026-07-16T14:05:00Z"}]


@pytest.mark.parametrize(
    "planted",
    [{"n": 46219}, {"n": 46219.5}, {"note": "day 46219.25 of the sheet"}, {"note": "46,219"}, {"n": "46219."}],
    ids=["the day", "the day with a time", "the day with a time in a note", "the day with a thousands comma", "the day ending a sentence"],
)
def test_a_serial_day_written_as_a_whole_number_of_days_is_a_copy(planted: dict[str, Any]) -> None:
    assert copied(SAMPLES, [planted]) == ["2026-07-16T14:05:00Z"]


@pytest.mark.parametrize(
    "planted",
    [{"n": 4621.9}, {"note": "4621.9"}, {"n": "462.19"}, {"n": 12.46219}, {"note": "ratio 0.46219"}],
    ids=["a decimal whose digits are the day", "the same in text", "the point two places in", "the day as a fraction", "the day after a zero point"],
)
def test_a_number_that_is_a_serial_day_only_without_its_decimal_point_is_not_a_copy(planted: dict[str, Any]) -> None:
    assert copied(SAMPLES, [planted]) == []


@pytest.mark.parametrize(
    "planted",
    [{"note": "2026197"}, {"n": 2026197}, {"note": "day 2026-197"}],
    ids=["in text", "as a number", "split by a dash"],
)
def test_the_year_and_day_of_the_year_written_as_a_whole_number_is_a_copy(planted: dict[str, Any]) -> None:
    assert copied(SAMPLES, [planted]) == ["2026-07-16T14:05:00Z"]


def test_the_year_and_day_of_the_year_inside_a_longer_number_is_not_a_copy() -> None:
    assert copied(SAMPLES, [{"code": "92026197"}, {"n": 20261970}]) == []


@pytest.mark.parametrize("planted", [{"stamp": "202607161405"}, {"stamp": 202607161405}], ids=["in text", "as a number"])
def test_a_copied_timestamp_is_found_by_the_day_it_holds(planted: dict[str, Any]) -> None:
    assert copied(SAMPLES, [planted]) == ["2026-07-16T14:05:00Z"]


NEUTROPHILS = {"biomarkerName": "Neutrophils, Absolute", "questBiomarkerId": "751-8", "measurementUnits": "cells/uL", "questReferenceRange": "1500 - 7800"}
# Absolute neutrophil counts from 1470 to 23400 in one decimal. A draw in that spread may be 4621.8 or 4621.9, which without
# its decimal point is the serial day of 2026-07-15 or 2026-07-16, two of the samples' dates; the cases above pin that
# collision exactly, and this fixture shows the rule reporting nothing on whole generated documents.
COUNTS = ("1470.0", "3200.5", "4621.0", "5120.8", "7800.0", "9400.2", "23400.0")


def _with_neutrophils(samples: list[Any]) -> list[Any]:
    """The seeded samples with an absolute neutrophil count of each of COUNTS in every member's first visit, flagged by its range."""
    out = copy.deepcopy(samples)
    for sample in out:
        visit = sample[0]["visits"][0]
        template = visit["biomarkerResults"][0]
        for n, count in enumerate(COUNTS):
            row = {**template, **NEUTROPHILS, "id": f"{template['id'][:-4]}{n:04d}", "testResult": count,
                   "testResultOutOfRange": not 1500 <= float(count) <= 7800}
            row["biomarkerLabCodes"] = [{**template["biomarkerLabCodes"][0], "externalCode": NEUTROPHILS["questBiomarkerId"]}]
            visit["biomarkerResults"].append(row)
    return out


def test_generated_neutrophil_counts_near_a_serial_day_report_no_copy(seeded_samples: list[Any]) -> None:
    samples = _with_neutrophils(seeded_samples)
    schema = infer_schema(samples)
    # Seed 32 draws the lab code 92026196, which holds 2026196, the year and day of the year of 2026-07-15.
    for seed in (11, 12, 13, 14, 15, 32):
        assert find_leaks(samples, generate_documents(schema, 5, seed), declared_values(schema)) == [], seed
