# Critical-value escalation

Every result whose value lies in a critical tier is kept from the member until a clinician releases it, and the release covers only the content the clinician saw: value, unit, range, code and name. That applies to a result from the lab feed, to one stored before the app started or still stored after a restart, and to a row a backfill rewrites. The rewrite keeps the version number, but its new content was never released, so it is withheld at once and alerted at the next `/metrics` scrape or clinician list read. The app also withholds, at priority 1, a result it cannot place in a tier: unreadable text, a negative number, a unit other than the catalog's unit for the biomarker, or an error while placing it. It does the same for a result whose code has no tier when its name is a tiered biomarker's, or when neither its code nor its name is in the catalog. A tiered biomarker's result that arrives under the code or the name of a different, untiered catalog biomarker is shown with no alert, because the app has no way to know it is mislabelled; a medical team must accept that or close it with the lab. The desk alerts the on-call clinician at once, and alerts a backup when nobody acknowledges within the priority's window. A policy can also show a value after a set time (`hold_expires_after`); by default only a release shows it.

One function, `EscalationDesk.may_see`, decides whether the member may see each version, for every member-facing app in the repo: the lab app's `/members/{id}` routes, the member-app mirror under `/api/v1`, and the member gateway in `services/gateway/`. The gateway keeps no results of its own; it reads lab rows through the `MemberGate` of a lab app in its process. `tests/api/test_member_routes_gate.py` walks every GET route of both apps from their routers. When a correction replaces a version that was still withheld, the history route marks that earlier version superseded and keeps it withheld, because no clinician can release it now. The same function, with `EscalationDesk.escalation_open`, decides what a requisition says about review: not reviewed, with no date and no physician, while one of its results is withheld or has an open escalation, and reviewed by the releasing clinician once none has ([The requisition's review fields](#the-requisitions-review-fields)). The action plan is built from the requisitions as that function leaves them, so no member route states a review the requisition route denies ([The action plan](#the-action-plan)).

Withholding fails closed, so some results wait for a clinician without being critical: a tiered biomarker's result with no unit (five in-range results for each seeded member, and ferritin as a sixth for a male one) or with another spelling of the unit ("mg/dl"), a result whose code and name the catalog does not list (none in the seeded data or the generator's feed cases, measured), and every released value after a restart. The catalog's placeholder cutoffs also make LDL from 160 mg/dL and glucose from 250 mg/dL critical, which clinically they are not.

Three things are not built, and a production system is unsafe without them. Escalations and releases live in one process's memory, and the overdue sweep runs only when a request arrives, so with no traffic the backup is never alerted. An alert is a record, and nothing pages a person. Clinician identity is a header checked against a two-entry roster, and nothing verifies it. A medical team decides the tier cutoffs and the acknowledgement windows (placeholders of one hour for priority 1 and four for priority 2). Every cutoff in the fixture catalog is a placeholder, and none is the provider's.

## Proof

- `make critical-demo` runs in under 30 seconds. In order, it shows the critical values stored before startup with their alerts, a seeded glucose 400 as a placeholder on the results page and on the member gateway, the seeded results on both sides of each tier shape as a male and a female member see them, a censored ">512" withheld, the seeded requisition, stored as reviewed, reading as not reviewed with an action plan that waits, an acknowledgement and a release that each name the version, in a second requisition that reads reviewed by the releasing clinician only after the release, the released value rewritten by a backfill and alerted again at the next `/metrics` scrape, which takes the review away, a worse correction that alerts again and needs a new acknowledgement, a history whose unreleased versions are superseded and show no value, the action plan of a member seeded with nothing withheld going from `ready` to waiting while a critical value is withheld and back to `ready` with the release's time, and a failing tier reader that keeps the value back. The app is compared with the timeline oracle after every step. Then it plants six faults and shows the check written for each going red. `tests/quality/test_critical_demo.py` pins every line it prints.
- `make critical-faults` prints the table for every critical-value fault, after the app table. `scripts/fault_demo.py --critical-json critical-fault-demo.json` writes it for the release check's `[critical_faults]` rule.
- `make services-faults` plants each multi-service fault, the gateway's `gateway_shows_held_value` included, and prints which checks catch it and the first problem they report; for that fault, the held value the gateway showed.
- Browser: `tests/e2e/test_member_page.py` checks the placeholder for every result the answer key withholds, and `tests/e2e/test_critical_hold.py` sends a critical glucose to the running server, checks the placeholder, the summary sentence and axe, then acknowledges and releases it by version and checks the value appears.

## Code

| Part | File |
|---|---|
| The fixture catalog's critical objects, checked when the catalog is imported, and the result texts seeded around their bounds | `generator/catalog.py` |
| The app's placement, from the details payload and the catalog's units and names, with `app/flagging.py`'s reader | `app/critical_tiers.py` |
| `may_see`, alerts (`reconcile`), the content digest (`content_of`), the state machine (`TRANSITIONS`), deadlines, backup alerts, the audit trail, the policy | `app/escalation.py` |
| `MemberGate`: finds the caller's record and builds every member view and history from `may_see`; `review_fields`: what each requisition says about review | `app/member_view.py` |
| The member gateway's lab rows, read through the lab app's `MemberGate` | `services/gateway/app.py` |
| Clinician routes, and the roster with each clinician's role and name | `app/clinician_api.py` |
| Versions carry the row's own fields as stored; the feed listener is called after the consumer's lock is released | `app/ingest.py` |
| Placeholder row | `app/web/index.html` |
| Metrics | `app/metrics.py` |
| The answer key's placement and the timeline oracle | `oracles/critical.py`, `oracles/escalation.py` |
| The answer key's withheld results | `generator/member_app.py` (`held_from_the_start`) |
| Checks, fault table, behaviour, route walk and property tests | `tests/api/critical_checks.py`, `tests/api/test_critical_faults.py`, `tests/api/test_escalation.py`, `tests/api/test_member_routes_gate.py`, `tests/api/test_escalation_properties.py`, `tests/api/test_critical_tiers.py`, `tests/oracles/test_critical.py`, `tests/oracles/test_escalation.py` |
| The gateway's check and fault | `tests/services/checks.py` (`gateway_holds_what_the_lab_app_holds`), `services/gateway/faults.py` |
| The catalog's critical objects and three tables of placements, typed by hand | `tests/critical_cases.py` |
| The catalog's checks, and the seeded results against the typed table | `tests/generator/test_critical_seeds.py` |

## The catalog's critical objects

The details payload states a critical object on a details row: for each of two priorities a flag and a list, where the list is made of bracketed intervals or answers in words. That is one of the two shapes I saw the member API answer the details in on my account (`ranges_on_details` in `contracts/shapes.py`). In the other, `ranges_on_report_only`, a details row carries an id, a biomarker id, a sex and a description, and no response states a critical tier. The fixture catalog states nine, in the shapes the member app's payload uses:

| Biomarker and row | Priority 1 | Priority 2 | The shape |
|---|---|---|---|
| Hepatitis C RNA, All | off, null | on, "DETECTED" | Priority 1 off beside one priority 2 word. In the member app's payload this is the commonest critical object by far |
| HIV Ag/Ab Screen, All | off, null | on, "REACTIVE", "REPEATEDLY REACTIVE", "POSITIVE" | Three words in one list |
| Glucose, All | on, "[,40]" with "[400,]" | on, "[250,400)" | A priority 1 list of two entries: a low side and a high side |
| Potassium, All | on, "[,2.5)" with "[6.5,]" | on, "[2.5,3]" | A low side open at its cutoff; a priority 2 entry closed at both ends |
| Platelet Count, All | off, null | on, "[0,20)" | A two-ended entry that starts at zero |
| Ferritin, Male | off, null | on, "(1000,]" | An entry open at its lower end, on a sex-specific row. The Female row has no critical object |
| Hemoglobin A1c, All | off, null | off, "[9,]" | A flag that is off beside a list that is not null. Nothing is critical |
| LDL Cholesterol, All | on, "[190,]" | on, "[160,190)" | One high entry, with priority 2 under it |
| Triglycerides, All | on, "[500,]" | on, "[300,500)" | The same |

Those are shapes, and the numbers in them are placeholders. The member app's payload shows critical objects on Male rows and shows one sex only, so it does not say whether the other sex's row differs. Ferritin's Female row having none is this fixture's choice, made so that a test fails when the app reads a member against the wrong row.

`generator/catalog.py` refuses an entry the payload could not state, when the catalog is imported and with the biomarker's key in the message: a flag that is on beside an empty or null list, an interval that does not parse or contains no value, a word on a biomarker whose results are numbers, an interval on one whose results are words, and a critical object for one sex on a biomarker with one row for every sex.

Each catalog entry lists result texts on both sides of its bounds (32 in all), and each of the three seeded members with critical results ([The seeded members](#the-seeded-members)) gets one result for each under the scenario `critical_bound`, beside the results the range scenarios already seed. For a male member of those three 37 seeded results are withheld from the start, 18 at priority 1 and 19 at priority 2; for a female member 33, 17 and 16. Priority 2 includes two answers in words nobody can place, hepatitis C RNA "POSITIVE" and the HIV screen's "EQUIVOCAL", and the tier's word with two spaces, "REPEATEDLY  REACTIVE". The range's answer with two spaces, "NOT  DETECTED", and hepatitis C RNA "NEGATIVE", which the catalog accepts for the range's answer, are shown. `SEEDED_CASES` in `tests/critical_cases.py` types the placement of each of them, and of every seeded result of these biomarkers that is shown.

## Placement

A result is critical when every value its text allows lies in a critical tier. A plain number allows one value. ">512" allows every value above 512, all of them in the high side of glucose's priority 1, so it is withheld at priority 1. "<20" allows every value from zero up to 20, all of them in its low side "[,40]", so it is withheld too. "<41" may be 40.5, which no tier covers, so it is shown. When the allowed values reach more than one tier, the result takes the most urgent: ">297" reaches both glucose tiers and is priority 1. A value that reaches outside every tier (">200") is shown.

A span of counts ("35-60", "6 - 10") is not one unknown value: it reports every count from its low end to its high end. Since 2026-12-13 it is withheld at the most urgent tier any of its counts reaches, on either side, which is how the flag rule reads a span past a range's bound. "35-60" reaches glucose's low side "[,40]" and is withheld at priority 1, though 41 to 60 is in no tier; "40-60" touches that side's closed end and is withheld too; "200 - 250" touches priority 2's closed start and is priority 2; "300-450" reaches across priority 2 into priority 1 and is priority 1; "41 - 60" and "100-200" reach no tier and are shown. A span with its ends out of order ("60-35") is `unreadable`. Before that date both sides held a span only when every count lay in a tier, so "35-60" was shown.

An answer in words is critical when it is the whole of a tier's word, in any letter case and with any spacing: "Detected" is "DETECTED", and "NOT DETECTED" is not. For a biomarker whose tiers are words only, every other answer is withheld with the cause `unexpected_answer`, unless it is an expected answer, with or without one closing period, or a code that says the lab has no result. The expected answers are the reference range's own and the other spellings of it the catalog accepts (`accepted_answers`, see [Limits](#limits)). The reference range is the one the catalog states for the member's sex, never the one the feed row carries, so a lab row cannot make its own answer expected by printing it as the range. An answer nobody can place may be any of the biomarker's words written another way, so it waits at the most urgent priority those words are listed under, and never at a more urgent one: priority 2 for both word biomarkers in the catalog, whose words are all priority 2. Against hepatitis C RNA (tier "DETECTED", range "NOT DETECTED", accepted "NEGATIVE"): "Not  Detected" is the range's answer and is shown, and so are "NOT DETECTED." with a closing period, "NEGATIVE" and "TNP"; "POSITIVE", "INDETERMINATE", "UNDETECTED", "DETECTED." with a period, "NOT DETECTED.." with two and a blank answer are each withheld at priority 2. Against the HIV screen (tiers "REACTIVE", "REPEATEDLY REACTIVE", "POSITIVE", range "NON-REACTIVE", accepted "NON REACTIVE" and "NONREACTIVE"): "Non Reactive" and "NONREACTIVE" are shown; "WEAKLY REACTIVE", "EQUIVOCAL", "NEGATIVE" and "REACTIVE." are withheld at priority 2. An infectious-disease answer nobody can place does not reach a member unreviewed, and does not page anyone sooner than the tier's own word would. A biomarker with no word tier is not touched by this rule: "INDETERMINATE" for the ANA screen, which has no critical object, is shown, and a word where a tier is numeric stays `unreadable`.

A tier whose flag is off is empty, whatever is still in its list. A member is read against the row for their sex when the biomarker has one, and otherwise against the row for every sex. Nothing is withheld from them for a biomarker whose only critical object is on the other sex's row: a ferritin of 1000.01 ng/mL is withheld for a male member and shown to a female one.

Every tiered quantity is taken to be a concentration, and no concentration is below zero. Each side keeps that as one value (`LEAST_CONCENTRATION` in `app/critical_tiers.py`, `_NO_AMOUNT_BELOW` in `oracles/critical.py`) and rests two rules on it. A number below zero is unreadable. A censored text allows only values from zero up, so "<0.10" allows zero up to 0.10. Against a tier "[0,1)" all of that is in the tier, and the result is withheld. Against "(0,1)", which leaves zero out, it is shown, because a value below the detection limit may be zero. Against "[0.05,1)" it is shown, because zero up to 0.05 is outside. "<0" allows no concentration at all and is unreadable. `TIER_BOUND_CASES` in `tests/critical_cases.py` types each of these rows, with the tier beside the text.

The biomarker is found by its lab code when a tier is keyed by that code. A code is compared with spaces trimmed and a name single-spaced and casefolded. Where placement cannot be done, the result is withheld, at priority 1 for every cause but `unexpected_answer`:

| Cause | When |
|---|---|
| `unreadable` | The reader refuses the text ("1,437", "450 mg/dL", "1e400"), the text is a word, titer or grade where the tiers are numbers ("CRITICAL", "1:80", "inf"), the number is below zero ("-500"), or the text allows no value from zero up ("<0"): the catalog's tiers are concentrations, and no concentration is negative. A code that says there is no result ("TNP") carries no value and is shown |
| `other_unit` | The unit differs from the catalog's unit for the biomarker, a missing unit and "mg/dl" for "mg/dL" included. No conversion is applied: none is stated here with a source |
| `unknown_code` | No tier is keyed by the code, and either the name is a tiered biomarker's, or neither the code nor the name belongs to any catalog biomarker. Glucose 612 under code 483 named "Glucose, Serum", or under code 9733941 named "Glu", is withheld. A name tiered on one sex's row only ("Ferritin") is withheld under an unknown code for a member of either sex, because without the code no row can be chosen. A code or a name of an untiered catalog biomarker is shown, and so is hemoglobin A1c's, whose flags are both off |
| `unexpected_answer` | The biomarker's tiers are words only, and the answer is none of them, not an expected answer for the member's sex with or without one closing period, and not a code that says there is no result. At the most urgent priority the biomarker's words are listed under: an answer nobody can place may be any of them, and is no more urgent than the most urgent |
| `desk_error` | Placing the result raised. The log line names the exception type and the lab code, never the text |

Two rules for an unknown code were measured on the 925 finished seeded results and the 45 results of the generator's feed cases. Withholding every result not named as a tiered biomarker would withhold 525 and 45 of them. Withholding only a result that nothing in the catalog names withholds none, and `test_no_seeded_or_generated_feed_result_is_held_for_a_code_and_name_the_catalog_does_not_list` pins that. The app uses the second rule.

## What withholding costs

Each case below is withheld without being critical. Each is kept because the app cannot tell it from a critical value, and a clinician can release every current version.

| Case | Why it is withheld |
|---|---|
| A tiered biomarker's result with no unit: glucose 82, LDL 80, triglycerides 120, potassium 4.4 and platelets 270 for each seeded member, and ferritin 209 for a male one | Without a unit the scale is unknown. On production data with many unitless results this sends many values to a clinician; that cost stands until a medical team decides otherwise |
| Another spelling of the unit ("mg/dl", "MG/DL") | Units are case-sensitive in UCUM, and the repo has no unit table with a source |
| A code and a name the catalog does not list | It could be a tiered biomarker the lab renamed. None in the seeded data or the generator's feed cases |
| An answer in words that a word tier does not list and that is no expected answer: hepatitis C RNA "POSITIVE" and the HIV screen's "EQUIVOCAL", for each seeded member with critical results | The app cannot tell such an answer from the tier's word written another way, and for an infectious disease a wrong "shown" is the costlier mistake. It waits at priority 2, as the tier's own words do |
| LDL from 160 and glucose from 250 mg/dL, and every other cutoff in the catalog | The catalog fixtures are placeholders until a medical team sets the cutoffs |
| An earlier version that was withheld when a newer one replaced it | No escalation is about it any more, so no clinician can release it. The history route lists it with `superseded: true` and no value; the member sees the current version |
| A released value after a restart | Releases live in memory. The value is withheld and alerted again |
| Every critical value on a gateway started on its own (`make services-up`) | That gateway builds its own lab app and serves no clinician route, so nothing releases a value there |
| A row read in the instant the feed records its correction | The row is decided on its own fields at the new version number, so a released old value read in that instant is withheld for that one read |

## The requisition's review fields

A requisition in the member app's shape says five things about review: `status`, `reviewed`, `dateTimeReviewed`, `reviewingPhysician` (`fname`, `lname`) and `allResultsAvailable`. A member must never read "reviewed" on a requisition one of whose results is withheld as "a clinician is reviewing this result". The rule, decided before the code was written:

| The requisition as the member may see it | What the member reads |
|---|---|
| One or more of its results is withheld, or has an open escalation | `reviewed` false, `dateTimeReviewed` null, `reviewingPhysician` null, `allResultsAvailable` false. `status` is RESULTED where the stored status is REVIEWED, and the stored status otherwise |
| None is withheld or has an open escalation, and no clinician has released a result of it since the app started | The stored fields, unchanged: the review the generator seeded |
| None is withheld or has an open escalation, a clinician has released one or more of its results, and the stored status is REVIEWED | `status` REVIEWED, `reviewed` true, `dateTimeReviewed` the time of the release made last, from the app's clock, and `reviewingPhysician` the roster's name for the clinician who made it. `allResultsAvailable` as stored |
| None is withheld or has an open escalation, a clinician has released one or more of its results, and the stored status is not REVIEWED | The stored fields, unchanged. Releasing one critical value is not the first review of a requisition |

What follows from it:

- A release writes who and when. The desk records the releasing clinician's `fname` and `lname` from the roster and the time on its clock, and the requisition carries them from the read at which nothing of it is withheld any more.
- When one of two withheld results is released, the requisition still reads not reviewed. It reads reviewed when the second is released, with the second release's clinician and time.
- A correction to another critical value, or a row rewritten outside the feed with one, withholds the result again, and the requisition goes back to not reviewed at once, whoever released the earlier version. The next release stamps it again.
- A correction out of every tier shows the value with no release, and the requisition reads as its last release left it, or as stored. A value shown by `hold_expires_after` keeps its escalation open, and the requisition reads not reviewed until a clinician releases it. A row a backfill rewrites out of every tier is shown at once, and its escalation stays open until the next `/metrics` scrape or clinician list read closes it; until then the requisition reads not reviewed.
- "Made last" is the order in which the desk recorded the releases, so a clock moved back cannot make an earlier release the latest.
- After a restart the releases are gone with the rest of the desk's memory: every critical value is withheld again, and every requisition with one reads not reviewed.
- A result the results record hides from the member is no part of what the member reads, so it does not count here.

## The action plan

`GET /members/{id}/action-plan` states a plan status, a reason and `reviewed_at`. It is built from the member's requisitions as the member reads them, with the rule above applied, and never from the stored review. The plan rule itself is unchanged: a requisition whose samples are still out makes the plan `awaiting_results`, one that is resulted and not reviewed makes it `awaiting_clinician_review`, and with every requisition reviewed the plan is `ready`, or `blocked` while a questionnaire section is unfinished, with `reviewed_at` the newest review time among them.

| The member's requisitions as read | What the plan states |
|---|---|
| A result of one is withheld or has an open escalation | `awaiting_clinician_review`, the reason "A clinician is reviewing your results.", `reviewed_at` null, whatever review the store has |
| None is withheld or has an open escalation, and nothing was released since the app started | The plan of the stored review: `ready` or `blocked` with the stored review time |
| None is withheld or has an open escalation, and a clinician released the last withheld result of a requisition stored as reviewed | `ready` or `blocked`, with `reviewed_at` the time of that release when it is the newest review among the member's requisitions |

So a critical value that arrives for a member whose plan is `ready` takes the plan back to `awaiting_clinician_review` at once, a release brings it back with the release's time, and a restart, which forgets every release, takes it away again. A plan written from an earlier review is not shown beside a result no clinician has released: the member reads one answer about review on every route.

## The seeded members

The store seeds five members. Two have no critical result, so their requisitions read as stored and their plans are the plans of the stored review. Three have every seeded critical result, so their requisitions read not reviewed and their plans wait for a clinician.

| Label | Sex | Stored status | Withheld from the start | The requisition reads | The plan |
|---|---|---|---|---|---|
| `reviewed` | male | REVIEWED | none | REVIEWED, 2026-08-30T15:00:00Z, Synthetic Clinician | `ready` |
| `blocked` | female | REVIEWED | none | REVIEWED, the same review | `blocked` |
| `awaiting` | male | RESULTED | 37 | RESULTED, as stored | `awaiting_clinician_review` |
| `drawn_after_midnight` | female | REVIEWED | 33 | RESULTED, not reviewed | `awaiting_clinician_review` |
| `drawn_before_midnight` | male | REVIEWED | 37 | RESULTED, not reviewed | `awaiting_clinician_review` |

A member with nothing withheld is seeded with the same scenarios, less every result the answer key would withhold (`nothing_withheld` in `generator/member_app.py`). Each result that stays keeps the id it had, because the generator draws the id of a result it leaves out before it leaves it out.

## Where the fields come from

The fields are not written into the stored requisition. `MemberGate` derives them at every read from the stored requisition, from `may_see` for each of its results and from the desk's releases, so the lab app's `/members/{id}/requisitions` and the mirror's `/api/v1/requisitions` cannot disagree with the results they list. `/api/v1/results-report` is built from the same view and carries none of the five fields. The member gateway serves no requisition.

## States

`TRANSITIONS` in `app/escalation.py` is the state machine in one table. Any pair it does not list is refused with 409.

| State | Event | Next state | What changes |
|---|---|---|---|
| alerted | acknowledge (naming the current version and priority) | acknowledged | Who and when, the version and priority acknowledged, and the content digest acknowledged |
| acknowledged | release (naming the acknowledged version) | released | That version with that content is shown; the outreach task closes |
| alerted, acknowledged | correction out of every tier | corrected | The new value is shown; the outreach task closes |
| alerted | critical correction | alerted | The on-call clinician is alerted again; the deadline is the earlier of the old one and the correction's time plus the new priority's window |
| acknowledged | critical correction | alerted | The on-call clinician is alerted again; the acknowledgement no longer counts; a new deadline runs from the correction |
| alerted | deadline passed | alerted | The backup is alerted. An acknowledgement at the deadline itself is in time |
| alerted, acknowledged | `hold_expires_after` passes, when the policy sets it | unchanged | The version is shown; the escalation stays open, and its requisition reads not reviewed |

A row rewritten outside the feed under the same version number is a correction to whatever the new content places in, found at the next reconcile. An escalation opens when a critical version with that content has none. The outreach task is a to-do to contact the member, opened with the escalation and closed when it closes. A released or corrected escalation never changes again; a later critical version, or a rewrite of a released row, opens a new one. A redelivered message or an older version changes nothing: the feed consumer reports it as a duplicate or stale, and the desk finds the current version unchanged.

A release covers content. The desk keeps a keyed digest of the code, name, value, unit and range of the version it released (`content_of`), never the value. The key is random for each desk, so the digest says nothing about the value outside the process. The clinician list shows an escalation's value only while the stored row still has the content the escalation is about.

The roster gives `clin-0001` the on-call role and `clin-0002` the backup role. The backup may acknowledge or release only after the desk has alerted the backup about the escalation's latest alert to on-call; a backup alert sent before a worse correction alerted on-call again does not count. Ids are compared character for character.

Every state change, backup alert and expiry under `hold_expires_after` adds an entry to the escalation's audit trail: time, action, actor, state, version and priority. Entries are only ever added, and none carries a result value.

## Policy

| Parameter | Default | Meaning |
|---|---|---|
| `acknowledge_within[1]` | 1 hour | Time from the alert to the acknowledgement for priority 1, before the backup is alerted |
| `acknowledge_within[2]` | 4 hours | The same for priority 2 |
| `hold_expires_after` | none | Time from a version's first alert after which the member sees it without a release. None means only a release shows it |

The app reads these from `DEFAULT_POLICY` in `app/escalation.py` and from nowhere else. A policy is checked when it is built: it needs a window for each priority and no other, every window above zero. Tests and the demo pass their own windows of 30 and 120 minutes; the property test also draws 15 and 60, and 60 and 240.

## What a member sees

| Surface | A withheld version |
|---|---|
| `GET /members/{id}/results` | A placeholder row: name, code and draw date, `held: true`, and null value, unit, range, flag, lab call and reason |
| `GET /members/{id}/results/{result_id}/history` | Every version is listed with its number and status. A withheld one has `held: true` and no value. An earlier withheld version also has `superseded: true`: no clinician can release it now |
| `GET /members/{id}/requisitions` | The row is left out, as a hidden row is, and its requisition reads not reviewed: `status` RESULTED where it was stored as REVIEWED, `reviewed` false, `dateTimeReviewed` and `reviewingPhysician` null, `allResultsAvailable` false |
| `GET /members/{id}/ai-summary` | One sentence says how many results a clinician is reviewing; nothing else about them reaches the summary input |
| `GET /api/v1/requisitions`, `GET /api/v1/results-report` | The row is left out. The requisitions say about review what the lab app's route says; the report carries none of those fields |
| `GET /members/{id}/action-plan` | `awaiting_clinician_review` with `reviewed_at` null while a result of any of the member's requisitions is withheld or has an open escalation ([The action plan](#the-action-plan)) |
| Gateway `GET /members/{id}/overview` and `/page` | The lab row is a placeholder with `held: true` and no value; the page cell reads "Being reviewed by a clinician" |
| Clinician routes | 403 for any caller whose header is not a roster id, before any escalation is looked up. A caller who sends both a member header and a roster id gets the clinician view: the header is not verified |
| Logs | One line per opening with the escalation id, priority and cause, and no value. A failing feed listener is logged with its exception type only |
| `/metrics` | No label on any escalation series, so a member cannot read the priority of their own result there |
| Traces | No new span attribute; the export allowlist in `app/tracing_export.py` applies |

`tests/api/test_member_routes_gate.py` builds the lab app and a gateway that reads through it, gives every stored result a marker text, and walks every GET route each app's router lists, as the member. With `may_see` answering no for every version, no route may serve a marker; with it answering yes, the routes typed in the test as serving results must serve them. A test fails when a module in `app/` or `services/` builds another FastAPI app. The services check `gateway_holds_what_the_lab_app_holds` also releases a seeded value on the lab app and finds it on the gateway.

The FHIR R4 export (`generator/fhir.py`, [fhir-export.md](fhir-export.md)) is built by the generator and served by no route. It writes the payload it is given, so given the stored requisitions it writes a withheld value; it marks a value in a critical tier with the interpretation `HH`, `LL` or `AA` where the lab flagged it, and with the tier's priority. `GET /members/{id}/action-plan` shows no result values.

## Metrics

- `lab_results_critical_escalations_open`: escalations alerted or acknowledged.
- `lab_results_critical_escalations_overdue`: open escalations nobody acknowledged by their deadline.
- `lab_results_critical_time_to_acknowledge_seconds`: from the alert that was acknowledged to the acknowledgement. A clock moved back records zero, never a negative wait.

The two gauges are read under one lock at each scrape.

## How it is tested

- The timeline oracle also says what each requisition reads about review (`reviews_at`), from the stored review, from which of its results the member may not see or have an open escalation, and from the release made last. `Run.disagreements` in `tests/api/critical_checks.py` compares that with the lab app's route and the mirror's after every step of every check, of both property tests and of the demo, for the requisitions of every member the run touched. The oracle is given every result the answer key withholds from the start, since a requisition is not reviewed until each of those is released too. Two checks type the expected fields by hand: the seeded requisition, stored as reviewed with 37 results withheld, and a second requisition through one release of two, the second release by the backup, a critical correction, its release, a correction out of every tier and a restart. A third, `the_action_plan_follows_the_hold`, types the plan of the two members seeded with nothing withheld, one `ready` and one `blocked`: before a critical result arrives, while it is withheld, after its release and after a restart. The oracle says what each member's plan states as well (`plan_of`, from what the member's requisitions read), and `Run.disagreements` compares it with the route at every step. `tests/api/test_member_routes_gate.py` walks every GET route of both apps for the stored review time: with every version withheld no route may state it, nor with every version shown and every escalation open, and with none withheld and none open the two requisition routes and the action plan do.
- The answer key, `oracles/critical.py` and `oracles/escalation.py`, imports nothing from `app/`. Placement is written from the clinical rule with the oracle's own float intervals; the app uses `app/flagging.py`'s decimal spans. The timeline oracle replays starts, deliveries, store writes that bypass the feed, clinician actions and reads in the order they happened, with a clock that may go back, and says what the member may see of every version. A read there is a clinician's list read or a `/metrics` scrape, the two calls that settle every result in the app; a member read settles nothing. A version in the oracle is the number with the text, unit, code and name its delivery carried (a store write keeps the name), and a release covers that whole version.
- Both sides were written by the same author from the same rule. Three expressions are the same on both sides: the deadline after a correction (the earlier of two), the backup rule (a backup alert at or after the alert that stands) and the unit comparison (trimmed, exact). The independence is in the placement arithmetic and in the replay. It catches a slip in one side's arithmetic or state handling, because the two sides then disagree. It does not catch a wrong reading of the rule that both sides share. If both sides read "<0.10" as reaching below zero, both show it against a tier "[0,1)", and every comparison of the app with the oracle passes. A shared misreading is caught only by a row typed by hand with the outcome a clinician expects.
- `tests/critical_cases.py` has those rows in three tables, beside the catalog's nine critical objects typed by hand (`CATALOG_CRITICAL`), which the details payload must state exactly. `MISSED_ALERT_CASES` lists inputs that could leave a critical value with no alert, against the catalog's tiers. `TIER_BOUND_CASES` puts a text against tiers typed in the row, for bounds the catalog does not state: a tier open at zero, one with no lower end, one that starts below zero, and two tiers that meet. `SEEDED_CASES` has one row for every finished seeded result of the seven biomarkers whose critical object is neither LDL's nor triglycerides', 96 rows: the text, the unit, the critical object on the member's own row, the sex or sexes, the placement and the reason. The app's tier reader, the oracle and the app end to end each run every row of all three, and `tests/generator/test_critical_seeds.py` fails when a seeded result of those biomarkers has no row or a row has no seeded result. Through the feed, a `TIER_BOUND_CASES` row's tiers stand as a fixture on TSH, which the catalog leaves untiered.
- The generator's answer key marks each seeded result withheld or not with the oracle's placement, and the app checks in `tests/api/checks.py` grade a withheld row as the placeholder.
- The property tests draw timelines for two members, one male and one female: boundary, censored, other-unit, unreadable and failing texts on glucose's low side and high side, the same ferritin texts for both members (withheld for one and shown to the other), the word tier's answers in the first test, and TSH texts censored below the detection limit against a fixture tier that starts at zero ("[0,0.1)"); next, repeated, older and redelivered versions with lab dates that differ from arrival; rows rewritten outside the feed; acknowledgements and releases by both roles, some naming a version the clinician was not shown; forward and backward clock moves; restarts; three policies and an expiry under `hold_expires_after`. One test compares the app with the oracle after every step; a second also looks for every text the timeline sent or wrote on every member route of both members, wherever the oracle does not show that member a version with it.
- The checks in `tests/api/critical_checks.py` each start a fresh app with a clock the check moves, so no test sleeps.

## Planted faults

Each is planted through `LRD_FAULTS`. `tests/api/test_critical_faults.py` requires each to turn its listed checks red and no other, and `make release-check` reads the same table through `[critical_faults]`.

| Fault | The bug |
|---|---|
| `critical_p2_not_held` | Only priority 1 is withheld |
| `critical_summary_shows_held_value` | The AI summary is built without `may_see` |
| `critical_correction_leaves_open` | A correction out of every tier is ignored |
| `critical_value_in_log` | The opening log line carries the result text |
| `critical_duplicate_opens_alert` | A redelivered message opens a second escalation |
| `critical_member_can_release` | The release route accepts the member who owns the result |
| `critical_backup_one_window_late` | The sweep adds the window to a deadline that already has it |
| `critical_sweep_skips_priority_2` | The sweep looks at priority 1 only |
| `critical_seeded_shown` | Withholding comes from an escalation the feed opened, so stored critical values are shown and nobody is alerted |
| `critical_history_after_correction` | Only the current version is withheld, so history shows unreleased critical versions |
| `critical_release_after_worsening` | A critical correction keeps the acknowledgement, so a release shows a value nobody acknowledged |
| `critical_censored_not_placed` | A censored value is in no tier |
| `critical_desk_error_shows_value` | An error while placing is taken for "not critical" |
| `critical_release_covers_rewritten_row` | A release is keyed by the version number alone, so a backfill's new value under that number is shown and nobody is alerted |
| `critical_requisition_reviewed_while_held` | A requisition keeps its stored review fields while one of its results is withheld, so the member reads "reviewed", a date and a physician beside "a clinician is reviewing this result" |
| `critical_plan_reads_stored_review` | The action plan is built from the stored requisitions, so the member reads `ready` with the stored review time while the requisition route says not reviewed |
| `critical_unexpected_answer_shown` | An answer in words that no word tier names and that is no expected answer is shown, so hepatitis C RNA "POSITIVE" and an HIV screen's "EQUIVOCAL" reach the member unreviewed |

The checks each fault turns red are in `CATCHES` in `tests/api/test_critical_faults.py`. These faults are in `app.logic.CRITICAL_FAULTS`, apart from `KNOWN_FAULTS`, because CI plants every name in `KNOWN_FAULTS` under the browser suite and `tests/api/test_api.py`, and most of these change nothing a seeded member's page shows. The gateway's fault, `gateway_shows_held_value`, is in `services/gateway/faults.py` with the other service faults.

## Limits

- The hold places every result against tiers read from the details payload. Against a member API that serves the details in the `ranges_on_report_only` shape there is no tier to read, so this feature has no input there until the tiers are read from wherever Function keeps them. That is question 8 under [Questions for week one](strategy-plan.md#questions-for-week-one), and `critical_tiers_read` reports `not_served` on such a target ([run-against-function.md](run-against-function.md#two-shapes-of-the-catalog-and-details)).
- The feed is a stand-in. Public sources describe Quest delivering results to an ordering partner as HL7 v2 ORU^R01 messages. This repo's feed takes one JSON message for each version of each result (`POST /feed/lab-results`, `app/ingest.py`), and that message stands in for one OBX segment of an ORU^R01. Its `questBiomarkerId` and `biomarkerName` play the part of the observation identifier (OBX-3), `testResult` of the observation value (OBX-5), `measurementUnits` of the units (OBX-6), `questReferenceRange` of the reference range (OBX-7), and the message's `status` of the observation result status (OBX-11): `final` for F and `corrected` for C. A preliminary result (OBX-11 P) is not modelled: the feed's schema takes those two statuses only, so a message with any other goes to the dead-letter list, and a result that is not back yet is a seeded pending row. The lab's own abnormal flag (OBX-8, where HH and LL mark a value past the lab's panic limits) is not read. The feed carries the lab's out-of-range call as `testResultOutOfRange`, and the critical placement reads neither that nor any flag, so a value the lab marks critical and the details payload's tiers do not cover is shown. The app's feed parses no segments and sends no acknowledgement; the data pipeline's lab feed is HL7 v2.5.1 ORU^R01, read and acknowledged by `dataplatform/oru.py` and `dataplatform/lab_receiver.py` ([data-platform.md](data-platform.md)). The app's feed reads no file drop. The data pipeline reads a batch file of messages handed to it as bytes (`dataplatform/hl7_batch.py`), and no directory is watched. The FHIR R4 export is this repo's own and says nothing about what a lab sends.
- A result outside every tier that the feed adds to a reviewed requisition is shown at once, and the requisition goes on reading reviewed, with the review it had. Only a withheld result, or one with an open escalation, changes what a requisition says.
- A release is forgotten at a restart, because nothing is stored. The three seeded members with critical results therefore read not reviewed, with a plan that waits, at every start.
- Which spellings of a normal answer are shown besides the range's own is a catalog decision for the medical team (`accepted_answers` in `generator/catalog.py`), read by the app and given to the answer key from the same catalog entry. The fixture catalog accepts hepatitis C RNA "NEGATIVE", which the seeded samples show unflagged against "NOT DETECTED", and the HIV screen's "NON REACTIVE" and "NONREACTIVE", the range's answer with a space or nothing in place of its hyphen, which no seeded sample shows. Measured on both sides, for a member of either sex: against hepatitis C RNA, "Not Detected", "not detected", the range's answer with a tab for its space and spaces around it, "NOT DETECTED.", "NEGATIVE", "NEGATIVE.", "TNP", "Test Not Performed", "QNS.", "See Note" and "Specimen Rejected" are shown, and "Not-Detected", "UNDETECTED", "NOT DETECTED..", "INDETERMINATE", "REACTIVE", "<15", "DETECTED <15", "Detected." and "<15 NOT DETECTED" are withheld at priority 2; against the HIV screen, "NON-REACTIVE", "non-reactive", "Non Reactive", "NON REACTIVE.", "NONREACTIVE", "CANCELLED", "pending" and "Test not performed." are shown, "Reactive" is withheld at priority 2 as the tier's word, and "NEGATIVE", "DETECTED", "NOT DETECTED", "NO RESULT" and "0.12" are withheld at priority 2. `WORD_ANSWER_CASES` and `MISSED_ALERT_CASES` in `tests/critical_cases.py` type each of them. A spelling the catalog does not list costs a clinician's time, never a missed alert. The app's out-of-range flag reads words more loosely (hyphens ignored: [docs/test-plan.md](test-plan.md)); the critical rule does not borrow that reading, because a wrong "shown" there reaches a member unreviewed.
- Every tiered quantity is taken to be a concentration, which is never below zero. A quantity that can be negative, such as a base excess, is not modelled: given a tier that starts below zero, its negative results are withheld as unreadable at priority 1, whatever tier they lie in.
- Everything runs in one process. Two app processes would each keep their own escalations and releases. The gateway reads through a lab app in its own process; started on its own, it builds that lab app itself, and no clinician route reaches it.
- The checks need the app in process, because the clock is a Python object the check moves. They do not run against a server over HTTP.
- A value written into the store without the feed is withheld from the moment it is listed, and its alert opens at the next `/metrics` scrape or clinician list read. `test_a_value_written_into_the_store_without_the_feed_is_held_at_once_and_alerted_by_the_next_scrape` reads only routes that do not reconcile.
- Two reconciles running at once, one reading a row before a backfill and one after, can move an escalation between the two contents and back. `may_see` decides on the content each read serves, so neither content is shown unreleased.
- CI's workflow does not yet write `critical-fault-demo.json`, so the release check run in CI reports that rule's file missing until the workflow runs `scripts/fault_demo.py --critical-json critical-fault-demo.json` and stamps it.
