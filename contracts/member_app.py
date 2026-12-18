"""The member app's lab-data shapes: requisitions, the biomarker catalog and biomarker details.

These models record the shape the provider's member app returns for a member's own lab data:
field names, types and which fields can be null. They hold no values. The generator's
output and this repo's API are validated against them, so a change that drifts from the
shape fails a test instead of reaching a document.

What the shape says about the data, and what the tests here lean on:

- A result is text. ``testResult`` carries numbers ("94"), censored values ("<20", ">400"),
  qualitative answers ("NEGATIVE", "NONE SEEN", "YELLOW") and mixed forms ("<1.0 NEG").
- The lab's own out-of-range call travels with the result as ``testResultOutOfRange``.
- The reference range is display text (``questReferenceRange``), and is null when the lab
  sent none. Units are null for many results.
- Biomarker details hold a lab range and a separate optimal range per sex, as text, where
  an empty string and null both mean "none". Critical values come in two priority tiers,
  each a list of interval strings ("[300,]", "(,40)") or qualitative answers
  ("Signal Detected", "POSITIVE").
- The member API serves the catalog and the details in two shapes (contracts/shapes.py). In
  one, the ranges and the critical tiers are on the details rows and the ranges again on the
  catalog's sexDetails rows: ``SexDetails``, ``CatalogBiomarker`` and ``BiomarkerDetail``. In
  the other, those rows carry an id, a sex and a description, and the ranges are on the results
  report's sexDetails rows (contracts.results_record.RecordSexDetails): ``SexDescription``,
  ``CatalogBiomarkerWithoutRanges`` and ``BiomarkerDescription``.

Pending results are not in the observed data: every observed requisition was reviewed.
``PendingBiomarkerResult`` is this repo's assumption for that state and is listed in
docs/assumptions.md.
"""

from __future__ import annotations

from typing import Literal, Optional, Union

from pydantic import Field

from contracts.drift import Contract

LabName = Literal["quest"]
RequisitionStatus = Literal["PENDING", "IN_PROGRESS", "RESULTED", "REVIEWED"]
RequisitionType = Literal["ANNUAL", "ADDONS_REQUISITION", "FOLLOW_UP"]
CatalogStatus = Literal["ACTIVE", "DISCONTINUED", "ARCHIVED"]
SexDetail = Literal["All", "Male", "Female"]

# Observed: REVIEWED. PENDING, IN_PROGRESS and RESULTED are this repo's assumption for
# requisitions not yet reviewed.
OBSERVED_REQUISITION_STATUSES = frozenset({"REVIEWED"})


# Strict types and required fields; a field the provider adds is tolerated and reported by
# contracts.drift.unknown_fields, never a failure.
_Strict = Contract


class LabCode(_Strict):
    externalCode: str = Field(min_length=1)
    labName: LabName
    providerId: str = Field(min_length=1)


class BiomarkerResult(_Strict):
    id: str = Field(min_length=1)
    questBiomarkerId: str = Field(min_length=1)
    biomarkerLabCodes: list[LabCode]
    biomarkerName: str = Field(min_length=1)
    dateOfService: str = Field(min_length=1)
    testResult: str = Field(min_length=1)
    measurementUnits: Optional[str]
    testResultOutOfRange: bool
    questReferenceRange: Optional[str]
    createdAt: str = Field(min_length=1)


class PendingBiomarkerResult(_Strict):
    """Assumed shape while a result is not back: no value and no out-of-range call."""

    id: str = Field(min_length=1)
    questBiomarkerId: str = Field(min_length=1)
    biomarkerLabCodes: list[LabCode]
    biomarkerName: str = Field(min_length=1)
    dateOfService: str = Field(min_length=1)
    testResult: None
    measurementUnits: Optional[str]
    testResultOutOfRange: None
    questReferenceRange: Optional[str]
    createdAt: str = Field(min_length=1)


class Package(_Strict):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class Visit(_Strict):
    id: str = Field(min_length=1)
    visitDate: str = Field(min_length=1)
    streetAddress: str
    city: str
    state: str
    zip: str
    confirmationCode: str
    phlebotomyProvider: str
    packages: list[Package]
    biomarkerResults: list[Union[BiomarkerResult, PendingBiomarkerResult]]


class PersonName(_Strict):
    fname: str
    lname: str


class ContactInfo(_Strict):
    email: str
    phoneNumber: str


class Patient(_Strict):
    id: str = Field(min_length=1)
    patientIdentifier: str = Field(min_length=1)
    fname: str
    lname: str
    biologicalSex: str
    patientContactInfo: ContactInfo


class RequisitionGroup(_Strict):
    confirmation: bool


class Requisition(_Strict):
    id: str = Field(min_length=1)
    physicianNotes: Optional[str]
    patientNotes: Optional[list[str]]
    status: RequisitionStatus
    reviewed: bool
    allResultsAvailable: bool
    dateTimeReviewed: Optional[str]
    createdAt: str = Field(min_length=1)
    reviewingPhysician: Optional[PersonName]
    visits: list[Visit]
    patient: Patient
    requisitionGroup: RequisitionGroup
    type: RequisitionType


class Category(_Strict):
    id: str = Field(min_length=1)
    categoryName: str = Field(min_length=1)


class SexDetails(_Strict):
    id: str = Field(min_length=1)
    sex: SexDetail
    oneLineDescription: Optional[str]
    questRefRangeLow: Optional[str]
    questRefRangeHigh: Optional[str]
    optimalRangeLow: Optional[str]
    optimalRangeHigh: Optional[str]


class CatalogBiomarker(_Strict):
    id: str = Field(min_length=1)
    categories: list[Category]
    name: str = Field(min_length=1)
    questBiomarkerCode: Optional[str]
    biomarkerLabCodes: list[LabCode]
    sexDetails: list[SexDetails]
    status: Optional[CatalogStatus]


class SexDescription(_Strict):
    """A catalog sexDetails row where the ranges are on the results report: what the row is, and no range."""

    id: str = Field(min_length=1)
    sex: SexDetail
    oneLineDescription: Optional[str]


class CatalogBiomarkerWithoutRanges(_Strict):
    id: str = Field(min_length=1)
    categories: list[Category]
    name: str = Field(min_length=1)
    questBiomarkerCode: Optional[str]
    biomarkerLabCodes: list[LabCode]
    sexDetails: list[SexDescription]
    status: Optional[CatalogStatus]


class BiomarkerDescription(_Strict):
    """A details row where the ranges are on the results report: it names its catalog entry, and states no range and no critical tier."""

    id: str = Field(min_length=1)
    biomarkerId: str = Field(min_length=1)
    sex: SexDetail
    oneLineDescription: Optional[str]


class Critical(_Strict):
    id: str = Field(min_length=1)
    sexSpecificId: str = Field(min_length=1)
    isPriority1: bool
    priority1Range: Optional[list[str]]
    isPriority2: bool
    priority2Range: Optional[list[str]]


class BiomarkerDetail(_Strict):
    id: str = Field(min_length=1)
    biomarkerId: str = Field(min_length=1)
    sex: SexDetail
    oneLineDescription: Optional[str]
    questRefRangeLow: Optional[str]
    questRefRangeHigh: Optional[str]
    optimalRangeLow: Optional[str]
    optimalRangeHigh: Optional[str]
    critical: Optional[Critical]


def validate_requisitions(payload: object) -> list[Requisition]:
    """Parse a requisitions payload; raises pydantic.ValidationError when a field is missing or retyped."""
    if not isinstance(payload, list):
        raise TypeError("requisitions payload must be a list")
    return [Requisition.model_validate(item) for item in payload]


def validate_catalog(payload: object) -> list[CatalogBiomarker]:
    """Parse a biomarker catalog payload; raises pydantic.ValidationError when a field is missing or retyped."""
    if not isinstance(payload, list):
        raise TypeError("catalog payload must be a list")
    return [CatalogBiomarker.model_validate(item) for item in payload]


def validate_details(payload: object) -> list[BiomarkerDetail]:
    """Parse a biomarker details payload; raises pydantic.ValidationError when a field is missing or retyped."""
    if not isinstance(payload, list):
        raise TypeError("details payload must be a list")
    return [BiomarkerDetail.model_validate(item) for item in payload]
