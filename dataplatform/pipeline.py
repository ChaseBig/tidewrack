"""Bronze, silver and gold tables in DuckDB, which stands in here for Databricks.

    python -m dataplatform.pipeline --out warehouse.duckdb     # build every table into a file

Bronze keeps each delivered record as received (`raw`) beside the fields its contract declares.
A field the contract does not declare stays in `raw` only, and the generated `source_fields` check
fails when a record's fields differ from the contract's.

Silver resolves each result to its newest version. A result is a state machine: the lab sends a
partial, then a final, then corrections, and the messages arrive in any order and more than once.
The lab sends no version number, so `standing_sql` derives one from what an ORU message carries:
its status, the time the lab reported it and its message control id. A partial is version 0, the
final is version 1, and each later report time among the corrections is one version more. Within a
version the message the lab reported first stands, then the lowest message id. Arrival time never decides which message
stands, so silver is the same for every order of the bronze rows; of a message delivered twice,
silver keeps the first arrival stamp. The number the integration assigned is kept beside the
derived one as `integration_version`, and a contract rule fails when the two differ. The
integration restates a correction at a higher number when an earlier-reported one arrives after it,
as a new bronze row, so of the rows one message gave for one result silver takes the highest number.
Each lower version is kept in silver_results_history with the message that superseded it. A delivery is set aside in
quarantine_results with the reason, and reaches no other table, when it names an unknown biomarker
code or requisition, belongs to a requisition of another member, repeats a message id with another
body, matches more than one row of a member, order or catalogue table, or states another reading
than the message that stands for its version, whichever version that is.
Silver also replaces the member id with a salted hash and reads each result text once:
`result_kind` says whether it is a number, a censored value (`<5`, `>=200`), qualitative text or
still pending, and `value` holds the number in the catalog unit for a numeric result and nothing
for any other kind, so a censored bound never enters an average.

Gold stores the aggregates people read. The biomarker summary counts each kind and names its
statistics for what they cover: the mean and median of the numeric results only. Each aggregate
row says how far its data goes (`data_through`), so two versions of a row can be told apart by
whether newer records reached it.

STAGED_SQL, SILVER_SQL and GOLD_SQL hold the statements, one per table, with no test switch in them. A planted
fault is a named text replacement in dataplatform/faults.py, applied to a copy of the statements.
The SQL below is the system under test: dataplatform/oracle.py computes the expected gold rows from
the generator without it.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

import duckdb

from dataplatform.contract import load_contracts
from dataplatform.faults import check_faults, planted
from dataplatform.feed import DAYS, Feed, build_feed
from dataplatform.result_text import BOUND_REACHED_TEXT, CENSORED_TEXT, NUMBER_TEXT, same_answer_sql
from dataplatform.tracking import MEMBER_KEY_SALT

BRONZE = ("bronze_members", "bronze_requisitions", "bronze_results", "bronze_biomarkers", "bronze_biomarker_details", "bronze_events")
# Holds each member's identifiers beside the member key. Nothing in silver or gold reads it (dataplatform/policy.py).
VAULT = ("vault_member_identity",)
SILVER = ("silver_members", "silver_requisitions", "silver_results", "silver_results_history", "quarantine_results", "silver_events")
GOLD = ("gold_biomarker_summary", "gold_member_summary", "gold_booking_funnel", "gold_ai_summary_daily")



def _ts(column: str) -> str:
    return f"CAST(replace({column}, 'Z', '') AS TIMESTAMP)"


def _key(column: str) -> str:
    return f"sha256('{MEMBER_KEY_SALT}' || {column})"


# What one message says about its result. Two messages for one version must agree on all of it.
READING = "{'requisition': requisition_id, 'code': biomarker_code, 'sub_id': observation_sub_id, 'text': result_text, 'unit': unit, 'out_of_range': lab_out_of_range, 'range': reference_range, 'drawn_at': drawn_at}"

# The version of a result a message states. HL7 v2 carries none, so it is read from the status: a
# status never moves backwards, and one correction differs from the next by its report time.
LAB_VERSION = """CASE result_status WHEN 'partial' THEN 0 WHEN 'final' THEN 1
                    WHEN 'corrected' THEN 1 + dense_rank() OVER (PARTITION BY result_id, result_status ORDER BY lab_reported_at) END"""


def standing_sql(messages: str) -> str:
    """Every row of `messages` with its `lab_version` and its `standing` within the result; standing 1 is current.

    `messages` is a relation with result_id, result_status, lab_reported_at and message_id, one row
    per message. The order is the highest version, then the message the lab reported first, because
    a version does not change once sent, then the lowest message id.
    """
    return f"""SELECT *, row_number() OVER (PARTITION BY result_id ORDER BY lab_version DESC NULLS LAST, lab_reported_at, message_id) AS standing
                FROM (SELECT *, {LAB_VERSION} AS lab_version FROM {messages})"""


# Every result message, once per body, routed and ranked within its result. The three result tables read it.
# It is staged as a temporary table of the build's own connection, so the member ids it holds are in no warehouse.
#
# An at-least-once feed repeats a delivery; a copy differs from the first in its arrival stamp only
# and is dropped. `body` is a digest of the record without that stamp and without the integration's
# version number: the integration files a correction again at a higher number when an earlier-reported
# one arrives after it, and of those rows the highest number is its last word. One message id under two
# bodies is not one message, and neither body is believed: both are set aside, so which arrived
# first cannot choose the value. Bodies are counted before any join, so a member, order or
# catalogue row delivered twice is named as that (`dimension_not_unique`) and not as a lab that
# reused a message id. A second message for any version, current or not, is a harmless resend when
# it reads as the message that stands for that version does, and a conflict when it does not: a lab
# that sends two readings for one version has said two things, and history must not keep both. A
# message that cannot be routed has no version, standing or reading.
RESULT_MESSAGES = "result_messages"
STAGED_SQL: dict[str, str] = {
    RESULT_MESSAGES: f"""
            WITH deliveries AS (
                SELECT * EXCLUDE (ingested_at, raw, result_version), min(ingested_at) AS ingested_at, max(result_version) AS result_version
                FROM (SELECT *, sha256(CAST(json_merge_patch(raw, '{{"ingested_at": null, "result_version": null}}') AS VARCHAR)) AS body FROM bronze_results)
                GROUP BY ALL
            ),
            bodies AS (SELECT *, count(*) OVER (PARTITION BY result_id, message_id) AS bodies FROM deliveries),
            routed AS (
                SELECT d.* EXCLUDE (bodies), b.biomarker, b.unit AS catalog_unit, b.si_unit, b.si_factor, range_of.detail_id,
                       CASE WHEN d.bodies > 1 THEN 'message_id_reused'
                            WHEN count(*) OVER (PARTITION BY d.result_id, d.message_id) > 1 THEN 'dimension_not_unique'
                            WHEN b.biomarker_code IS NULL THEN 'unknown_biomarker_code'
                            WHEN q.requisition_id IS NULL THEN 'unknown_requisition'
                            WHEN q.member_id <> d.member_id THEN 'member_mismatch'
                       END AS unroutable
                FROM bodies d
                LEFT JOIN bronze_biomarkers b ON b.biomarker_code = d.biomarker_code
                LEFT JOIN bronze_requisitions q ON q.requisition_id = d.requisition_id
                LEFT JOIN bronze_members ordered_for ON ordered_for.member_id = q.member_id
                LEFT JOIN bronze_biomarker_details range_of ON range_of.biomarker_id = b.biomarker_id AND lower(range_of.sex) IN ('all', ordered_for.sex)
            ),
            routable AS (SELECT *, {READING} AS reading FROM routed WHERE unroutable IS NULL)
            SELECT *,
                   first_value(lab_version) OVER (PARTITION BY result_id ORDER BY standing) AS current_version,
                   reading IS DISTINCT FROM first_value(reading) OVER (PARTITION BY result_id, lab_version ORDER BY standing) AS contradicts_its_version
            FROM ({standing_sql('routable')})
            UNION ALL BY NAME
            SELECT * FROM routed WHERE unroutable IS NOT NULL""",
}

# The lab's reference range read from its free text, in every shape the feed uses: `65 - 99`, `0.40-4.50`, `< 100`,
# `<= 5`, `> OR = 40 mg/dL`, a word such as `NEGATIVE`, or nothing. A unit or a label after the numbers is not read.
# A lab that prints its result in the SI unit prints its range in it too, so the bounds are converted as the value is.
# `inclusive` says whether a stated bound is itself in range: both ends of a closed range, and a bound written with `=`.
RANGE_BOUNDS = rf"""ranged AS (
                SELECT *,
                       regexp_extract(range_text, '^({NUMBER_TEXT})\s*-\s*({NUMBER_TEXT})(?:\s.*)?$', ['low', 'high']) AS between,
                       regexp_extract(range_text, '^([<>])\s*(=|OR\s*=)?\s*({NUMBER_TEXT})(?:\s.*)?$', ['side', 'or_equal', 'bound']) AS beyond
                FROM readings
            ),
            limits AS (
                SELECT *,
                       round(catalog_factor * CAST(nullif(CASE WHEN beyond.side = '>' THEN beyond.bound ELSE between.low END, '') AS DOUBLE), 6) AS range_low,
                       round(catalog_factor * CAST(nullif(CASE WHEN beyond.side = '<' THEN beyond.bound ELSE between.high END, '') AS DOUBLE), 6) AS range_high,
                       between.low <> '' OR beyond.or_equal <> '' AS inclusive
                FROM ranged
            ),
            bounded AS (SELECT *, CASE WHEN range_low IS NULL AND range_high IS NULL THEN range_text END AS range_word FROM limits)"""

# Where a result lies against the lab's own range: inside, outside, or unknown when the two cannot be compared.
# A censored result stands for every value on its side of its bound, so it is inside or outside only when all of
# them are; `<66.3` against `65 - 99` is unknown. A comparison with a bound the range does not have is NULL, which
# a CASE reads as not true, so a missing bound never puts a result outside. A word is inside when it is the range's word
# in another spelling (`NOT  DETECTED`) or another word for nothing found (`NEGATIVE` against `NOT DETECTED`).
RANGE_CALL = f"""CASE
                    WHEN result_kind = 'pending' THEN NULL
                    WHEN range_word IS NOT NULL THEN
                        CASE WHEN result_kind <> 'qualitative' THEN 'unknown' WHEN {same_answer_sql('result_text', 'range_word')} THEN 'inside' ELSE 'outside' END
                    WHEN range_text IS NULL OR result_kind = 'qualitative' THEN 'unknown'
                    WHEN result_kind = 'numeric' THEN
                        CASE WHEN amount < range_low OR amount > range_high OR (NOT inclusive AND amount IN (range_low, range_high)) THEN 'outside' ELSE 'inside' END
                    WHEN result_kind = 'censored_low' THEN
                        CASE WHEN amount < range_low OR (amount = range_low AND NOT (reaches_bound AND inclusive)) THEN 'outside'
                             WHEN range_low IS NULL AND (amount < range_high OR (amount = range_high AND (inclusive OR NOT reaches_bound))) THEN 'inside'
                             ELSE 'unknown' END
                    ELSE
                        CASE WHEN amount > range_high OR (amount = range_high AND NOT (reaches_bound AND inclusive)) THEN 'outside'
                             WHEN range_high IS NULL AND (amount > range_low OR (amount = range_low AND (inclusive OR NOT reaches_bound))) THEN 'inside'
                             ELSE 'unknown' END
                END"""

SILVER_SQL: dict[str, str] = {
    "vault_member_identity": f"""
            SELECT {_key('member_id')} AS member_key, member_id, patient_identifier, email
            FROM bronze_members""",
    "silver_members": f"""
            SELECT {_key('member_id')} AS member_key, sex
            FROM bronze_members""",
    "silver_requisitions": f"""
            SELECT requisition_id, {_key('member_id')} AS member_key, status, type, {_ts('created_at')} AS created_at,
                   {_ts('visit_at')} AS visit_at, visit_utc_offset_minutes, ordered_results
            FROM bronze_requisitions""",
    "silver_results": f"""
            WITH readings AS (
                SELECT *,
                       CASE WHEN result_text IS NULL THEN 'pending'
                            WHEN regexp_full_match(result_text, '{NUMBER_TEXT}') THEN 'numeric'
                            WHEN regexp_full_match(result_text, '<{CENSORED_TEXT}') THEN 'censored_low'
                            WHEN regexp_full_match(result_text, '>{CENSORED_TEXT}') THEN 'censored_high'
                            ELSE 'qualitative'
                       END AS result_kind,
                       round(CAST(nullif(regexp_extract(result_text, '{NUMBER_TEXT}'), '') AS DOUBLE) * CASE WHEN unit = si_unit THEN si_factor ELSE 1 END, 6) AS amount,
                       regexp_matches(result_text, '^[<>]{BOUND_REACHED_TEXT}') AS reaches_bound,
                       CASE WHEN unit = si_unit THEN si_factor ELSE 1 END AS catalog_factor,
                       nullif(trim(reference_range), '') AS range_text
                FROM {RESULT_MESSAGES}
                WHERE standing = 1
            ),
            {RANGE_BOUNDS},
            judged AS (SELECT *, {RANGE_CALL} AS range_call FROM bounded)
            SELECT result_id, requisition_id, {_key('member_id')} AS member_key, biomarker, observation_sub_id,
                   message_id, lab_version AS result_version, result_version AS integration_version, result_status, result_text, result_kind,
                   unit AS lab_unit,
                   CASE WHEN unit = si_unit THEN catalog_unit ELSE unit END AS unit,
                   CASE WHEN result_kind = 'numeric' THEN amount END AS value,
                   lab_out_of_range AS out_of_range,
                   result_kind = 'pending' AS pending,
                   range_text AS reference_range, range_low, range_high, range_word, range_call, detail_id,
                   {_ts('drawn_at')} AS drawn_at, drawn_utc_offset_minutes, added_by_lab,
                   {_ts('lab_reported_at')} AS lab_reported_at,
                   {_ts('ingested_at')} AS ingested_at
            FROM judged""",
    # `superseded_by` is the message that stands for the next version the result has: what an auditor follows from a value
    # that was replaced to the value that replaced it.
    "silver_results_history": f"""
            WITH standing_of_each_version AS (
                SELECT result_id, lab_version, arg_min(message_id, standing) AS message_id
                FROM {RESULT_MESSAGES} WHERE unroutable IS NULL GROUP BY result_id, lab_version
            ),
            followed AS (
                SELECT result_id, lab_version, lead(message_id) OVER (PARTITION BY result_id ORDER BY lab_version) AS superseded_by
                FROM standing_of_each_version
            )
            SELECT m.result_id, m.message_id, m.lab_version AS result_version, m.result_version AS integration_version, m.result_status, m.current_version,
                   m.result_text, m.unit, m.lab_out_of_range AS out_of_range,
                   {_ts('m.lab_reported_at')} AS lab_reported_at,
                   {_ts('m.ingested_at')} AS ingested_at,
                   f.superseded_by
            FROM {RESULT_MESSAGES} m JOIN followed f ON f.result_id = m.result_id AND f.lab_version = m.lab_version
            WHERE m.standing > 1 AND m.lab_version <> m.current_version AND NOT m.contradicts_its_version""",
    # One row per delivery set aside: a delivery that matched two rows of a dimension is routed twice and stored once.
    "quarantine_results": f"""
            SELECT DISTINCT message_id, result_id, body, unroutable AS reason, requisition_id, biomarker_code, {_ts('ingested_at')} AS ingested_at
            FROM {RESULT_MESSAGES}
            WHERE unroutable IS NOT NULL
            UNION ALL
            SELECT message_id, result_id, body, 'version_conflict', requisition_id, biomarker_code, {_ts('ingested_at')}
            FROM {RESULT_MESSAGES}
            WHERE contradicts_its_version""",
    # A retried event repeats its body; only the collector's arrival stamp may differ, and the copy is dropped. The order of
    # the keys in its properties says nothing, so a retry that serialised them again is the same body; the properties
    # compare as their sorted entries.
    # One event id under two bodies is not one event, and both are kept, so the key check fails instead of a clock choosing.
    "silver_events": f"""
            WITH ranked AS (
                SELECT *, row_number() OVER (
                           PARTITION BY event_id, json_merge_patch(raw, '{{"received_at": null, "properties": null}}'),
                                        list_sort(map_entries(CAST(json(properties) AS MAP(VARCHAR, JSON))))
                           ORDER BY received_at) AS rn
                FROM bronze_events
            )
            SELECT event_id, event, version, member_key, {_ts('occurred_at')} AS occurred_at, {_ts('received_at')} AS received_at,
                   json_extract_string(properties, '$.surface') AS surface, json_extract_string(properties, '$.result_id') AS result_id, properties
            FROM ranked WHERE rn = 1""",
}

GOLD_SQL: dict[str, str] = {
    "gold_biomarker_summary": """
            SELECT biomarker,
                   count(*) AS results,
                   count(DISTINCT member_key) AS members,
                   count(*) FILTER (WHERE out_of_range) AS out_of_range,
                   count(*) FILTER (WHERE result_kind = 'pending') AS pending,
                   count(*) FILTER (WHERE result_kind = 'numeric') AS numeric_results,
                   count(*) FILTER (WHERE result_kind = 'censored_low') AS censored_low,
                   count(*) FILTER (WHERE result_kind = 'censored_high') AS censored_high,
                   count(*) FILTER (WHERE result_kind = 'qualitative') AS qualitative,
                   -- Summed as exact decimals: a parallel sum of doubles can differ in its last bit from one build to the next.
                   CAST(round(avg(CAST(value AS DECIMAL(18, 6))) FILTER (WHERE result_kind = 'numeric'), 6) AS DOUBLE) AS mean_of_numeric,
                   round(median(value) FILTER (WHERE result_kind = 'numeric'), 6) AS median_of_numeric,
                   max(ingested_at) AS data_through
            FROM silver_results GROUP BY biomarker""",
    "gold_member_summary": """
            SELECT m.member_key, m.sex, count(DISTINCT q.requisition_id) AS requisitions, count(r.result_id) AS results,
                   count(*) FILTER (WHERE r.out_of_range) AS out_of_range, count(*) FILTER (WHERE r.pending) AS pending,
                   max(r.drawn_at) AS last_drawn_at, max(r.ingested_at) AS data_through
            FROM silver_members m
            JOIN silver_requisitions q ON q.member_key = m.member_key
            JOIN silver_results r ON r.requisition_id = q.requisition_id
            GROUP BY ALL""",
    "gold_booking_funnel": """
            WITH stages(stage, step, event) AS (
                VALUES ('viewed_result', 1, 'result_viewed'), ('opened_ai_summary', 2, 'ai_summary_opened'),
                       ('started_booking', 3, 'booking_started'), ('completed_booking', 4, 'booking_completed')
            )
            SELECT s.stage, s.step, count(DISTINCT e.member_key) AS members, count(e.event_id) AS events, max(e.occurred_at) AS data_through
            FROM stages s LEFT JOIN silver_events e ON e.event = s.event
            GROUP BY s.stage, s.step""",
    "gold_ai_summary_daily": """
            SELECT CAST(occurred_at AS DATE) AS day, count(*) AS opens
            FROM silver_events WHERE event = 'ai_summary_opened' GROUP BY day""",
}


def staged_sql(faults: frozenset[str] = frozenset()) -> dict[str, str]:
    """The statements staged for silver to read, with any planted fault applied to them."""
    return planted(STAGED_SQL, faults)


def silver_sql(faults: frozenset[str] = frozenset()) -> dict[str, str]:
    """The vault and silver statements, with any planted fault applied to them."""
    return planted(SILVER_SQL, faults)


def gold_sql(faults: frozenset[str] = frozenset()) -> dict[str, str]:
    """The gold statements, with any planted fault applied to them."""
    return planted(GOLD_SQL, faults)


def load_bronze(con: duckdb.DuckDBPyConnection, bronze: dict[str, list[dict[str, Any]]]) -> None:
    """Land each table's records as NDJSON and read them back: the record as received, then its declared fields."""
    contracts = load_contracts()
    with tempfile.TemporaryDirectory(prefix="bronze-") as tmp:
        for table in BRONZE:
            path = Path(tmp) / f"{table}.ndjson"
            path.write_text("".join(json.dumps(row) + "\n" for row in bronze[table]), encoding="utf-8")
            fields = ", ".join(f"CAST(raw ->> '{name}' AS {kind}) AS {name}" for name, kind in contracts[table].source_fields.items())
            con.execute(
                f"CREATE OR REPLACE TABLE {table} AS SELECT {fields}, raw "
                f"FROM (SELECT CAST(json AS VARCHAR) AS raw FROM read_json_objects('{path}', format = 'newline_delimited'))"
            )


def build_layer(con: duckdb.DuckDBPyConnection, statements: dict[str, str], temporary: bool = False) -> None:
    for table, sql in statements.items():
        con.execute(f"CREATE OR REPLACE {'TEMP ' if temporary else ''}TABLE {table} AS {sql}")


def build_silver(con: duckdb.DuckDBPyConnection, faults: frozenset[str] = frozenset()) -> None:
    """The vault and silver tables from the bronze tables `con` holds, by way of the staged result messages."""
    build_layer(con, staged_sql(faults), temporary=True)
    build_layer(con, silver_sql(faults))


def build(faults: frozenset[str] = frozenset(), feed: Optional[Feed] = None, database: str = ":memory:") -> duckdb.DuckDBPyConnection:
    """Every layer, from a fresh feed unless one is given. Returns the open connection."""
    faults = check_faults(faults)
    feed = feed or build_feed(faults)
    con = duckdb.connect(database)
    load_bronze(con, feed.bronze)
    build_silver(con, faults)
    build_layer(con, gold_sql(faults))
    return con


def rows(con: duckdb.DuckDBPyConnection, table: str) -> list[dict[str, Any]]:
    """Every row of a table as dicts, in a stable order."""
    rel = con.execute(f"SELECT * FROM {table} ORDER BY ALL")
    names = [d[0] for d in rel.description]
    return [dict(zip(names, r, strict=True)) for r in rel.fetchall()]


def json_rows(con: duckdb.DuckDBPyConnection, table: str) -> list[dict[str, Any]]:
    """`rows` with dates and timestamps as ISO text, so a stored version, a snapshot and a fresh build compare equal."""
    out: list[dict[str, Any]] = json.loads(json.dumps(rows(con, table), default=str))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the bronze, silver and gold tables.")
    parser.add_argument("--out", type=Path, required=True, help="DuckDB file to write (replaced)")
    parser.add_argument("--fault", action="append", default=[], help="plant a data fault (repeatable)")
    parser.add_argument("--day", type=int, choices=DAYS, default=1, help="how many deliveries of the synthetic feed bronze holds")
    args = parser.parse_args(argv)
    args.out.unlink(missing_ok=True)
    faults = frozenset(args.fault)
    con = build(faults, feed=build_feed(faults, day=args.day), database=str(args.out))
    for table in (*BRONZE, *VAULT, *SILVER, *GOLD):
        (count,) = con.execute(f"SELECT count(*) FROM {table}").fetchall()[0]
        print(f"{table:<26} {count:>6} rows")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
