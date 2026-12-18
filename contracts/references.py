"""Id references across the member app's payloads: every id that names another record must find it.

The requisitions, catalog and details payloads are three views of one data set. A result
names its biomarker by lab code, a detail names its catalog entry and is listed under it, a
critical tier names its own detail row, and a results record entry names the result and the
requisition it came from. Shape validation (contracts/member_app.py) passes a payload whose
ids are each well formed and point at nothing, so the references get their own check.

`reference_problems` returns one line per broken reference: the rule and where it broke,
never an id value, so the output is safe to print for a member's own payloads. Rules:

- result-code: a result's ``questBiomarkerId`` is a catalog ``questBiomarkerCode``
- result-lab-code: each of a result's lab codes is a lab code of some catalog entry
- result-own-code: a result's ``questBiomarkerId`` is one of its own lab codes
- detail-biomarker: a detail's ``biomarkerId`` is a catalog ``id``
- detail-listed: a detail's ``id`` is listed in ``sexDetails`` of the catalog entry it names
- critical-self: a critical tier's ``sexSpecificId`` is the ``id`` of the detail it sits in
- one-patient: every requisition of one member carries the same ``patient.id``
- one-provider: results and catalog name one lab ``providerId``
- package-id: a package name carries one id everywhere
- category-id: a category name carries one id everywhere
- unique-id: no two results, visits, requisitions, catalog entries or details share an id
- record-result: a results record point's ``id`` is a result in the requisitions payload
- record-requisition: its ``requisitionId`` is the requisition that holds that result
- record-biomarker: its ``biomarker.id`` and ``biomarkerId`` are a catalog ``id``, and its code is that entry's code
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Iterable, Optional

Payload = list[dict[str, Any]]


def _results(requisitions: Payload) -> Iterable[tuple[dict[str, Any], dict[str, Any]]]:
    for req in requisitions:
        for visit in req.get("visits") or []:
            for result in visit.get("biomarkerResults") or []:
                yield result, req


def _duplicates(kind: str, ids: Iterable[Any]) -> list[str]:
    repeated = sum(1 for n in Counter(ids).values() if n > 1)
    return [f"unique-id: {repeated} {kind} id(s) appear more than once"] if repeated else []


def _one_id_per_name(rule: str, pairs: Iterable[tuple[Any, Any]]) -> list[str]:
    ids_by_name: dict[Any, set[Any]] = defaultdict(set)
    for name, ident in pairs:
        ids_by_name[name].add(ident)
    split = sum(1 for ids in ids_by_name.values() if len(ids) > 1)
    return [f"{rule}: {split} name(s) carry more than one id"] if split else []


def reference_problems(
    requisitions: Payload,
    catalog: Payload,
    details: Payload,
    results_record: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Every broken id reference across the payloads of one member. Empty means all of them resolve."""
    for name, payload in (("requisitions", requisitions), ("catalog", catalog), ("details", details)):
        if not isinstance(payload, list):
            raise TypeError(f"{name} payload must be a list")
    problems: list[str] = []
    codes = {c.get("questBiomarkerCode") for c in catalog}
    lab_codes = {code.get("externalCode") for c in catalog for code in c.get("biomarkerLabCodes") or []}
    catalog_by_id = {c.get("id"): c for c in catalog}
    listed_under = {row.get("id"): c.get("id") for c in catalog for row in c.get("sexDetails") or []}

    for n, (result, _) in enumerate(_results(requisitions)):
        own = {code.get("externalCode") for code in result.get("biomarkerLabCodes") or []}
        if result.get("questBiomarkerId") not in codes:
            problems.append(f"result-code: result {n} names a lab code no catalog entry has")
        if not own <= lab_codes:
            problems.append(f"result-lab-code: result {n} carries a lab code no catalog entry lists")
        if result.get("questBiomarkerId") not in own:
            problems.append(f"result-own-code: result {n} is keyed by a code that is not among its own lab codes")

    for n, detail in enumerate(details):
        if detail.get("biomarkerId") not in catalog_by_id:
            problems.append(f"detail-biomarker: detail {n} names a catalog entry that does not exist")
        elif listed_under.get(detail.get("id")) != detail.get("biomarkerId"):
            problems.append(f"detail-listed: detail {n} is not listed in sexDetails of the catalog entry it names")
        critical = detail.get("critical")
        if critical is not None and critical.get("sexSpecificId") != detail.get("id"):
            problems.append(f"critical-self: the critical tier of detail {n} names another row")

    if len({req.get("patient", {}).get("id") for req in requisitions}) > 1:
        problems.append("one-patient: the requisitions carry more than one patient id")
    providers = {code.get("providerId") for result, _ in _results(requisitions) for code in result.get("biomarkerLabCodes") or []}
    providers |= {code.get("providerId") for c in catalog for code in c.get("biomarkerLabCodes") or []}
    if len(providers) > 1:
        problems.append(f"one-provider: {len(providers)} provider ids across results and catalog")
    problems += _one_id_per_name(
        "package-id", ((p.get("name"), p.get("id")) for req in requisitions for v in req.get("visits") or [] for p in v.get("packages") or [])
    )
    problems += _one_id_per_name("category-id", ((g.get("categoryName"), g.get("id")) for c in catalog for g in c.get("categories") or []))
    problems += _duplicates("result", (r.get("id") for r, _ in _results(requisitions)))
    problems += _duplicates("visit", (v.get("id") for req in requisitions for v in req.get("visits") or []))
    problems += _duplicates("requisition", (req.get("id") for req in requisitions))
    problems += _duplicates("catalog", (c.get("id") for c in catalog))
    problems += _duplicates("detail", (d.get("id") for d in details))

    if results_record is not None:
        requisition_of = {result.get("id"): req.get("id") for result, req in _results(requisitions)}
        entries = results_record.get("data", {}).get("biomarkerResultsRecord")
        if not isinstance(entries, list):
            raise TypeError("results record must carry data.biomarkerResultsRecord as a list")
        for n, entry in enumerate(entries):
            entry_catalog = catalog_by_id.get(entry.get("biomarker", {}).get("id"))
            if entry_catalog is None or entry_catalog.get("questBiomarkerCode") != entry.get("questBiomarkerId"):
                problems.append(f"record-biomarker: record entry {n} names a catalog entry that does not exist or has another code")
            points = [entry.get("currentResult"), entry.get("previousResult"), *(entry.get("pastResults") or []), *(entry.get("biomarkerResults") or [])]
            for point in (p for p in points if p is not None):
                if point.get("id") not in requisition_of:
                    problems.append(f"record-result: record entry {n} names a result the requisitions payload does not have")
                elif requisition_of[point.get("id")] != point.get("requisitionId"):
                    problems.append(f"record-requisition: record entry {n} places a result under another requisition")
                if "biomarkerId" in point and point.get("biomarkerId") != entry.get("biomarker", {}).get("id"):
                    problems.append(f"record-biomarker: record entry {n} carries a result with another biomarker id")
    return problems
