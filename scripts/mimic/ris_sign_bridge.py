"""RIS sign -> fhir2 bridge (M4 workaround for the o3 module's broken sign emit).

When a radiologist completes a report, `RadiologyReportServiceImpl.emitFhirDiagnosticReport`
throws `ServiceNotFoundException: FhirDiagnosticReportService` (the fhir2 module's service is
not resolvable from the radiology module on this build), the error is swallowed into a log
line, and the sign never reaches fhir2 -- so the RIS poller never fires and every read parks
at AWAITING_SIGNOFF forever. Found live in the M4 recording rehearsal (2026-07-25); the real
fix belongs in the o3 sibling repo.

Until that lands, this bridge does the emit from outside: poll the module's radiology_report
table for COMPLETED reports, and for each one project the authored diagnosis into the study's
seeded DiagnosticReport (conclusion = RIS text, status = final) -- the same flip the
report_seeder rehearsal cue performs, so the poller and everything post-sign behave
identically to a working module emit. Idempotent: a report whose DiagnosticReport is already
final WITH OUR OWN CONCLUSION is skipped; an already-final report with a DIFFERENT conclusion
is a stale seeded final (a rehearsal `finalize` that predates the read, #102) and is refused
loudly, or projected over when BRIDGE_OVERWRITE_STALE_FINAL is set. Runs as the
`ris-sign-bridge` compose service.
"""
import os
import time
from datetime import datetime, timezone

import httpx

import signed_text
from omrs_client import OmrsClient
from report_text import (FHIR2_CONCLUSION_MAX, clamp_conclusion, has_impression, html_to_lines,
                         strip_html)

POLL_SECONDS = int(os.environ.get("BRIDGE_POLL_SECONDS", "10"))

# fhir2 rejects a DiagnosticReport.conclusion over 1024 chars outright (422; live-bisected:
# 1024 -> 200, 1025 -> 422), and presentedForm does not persist on this build. The clamp
# (report_text.clamp_conclusion, shared with the ETL seed path) keeps FINDINGS onward or the
# IMPRESSION tail, but a silent cut is still not acceptable (#91): the marker below is PREFIXED
# in-band (head-side, since it is the head that was dropped) and the cut is logged loudly.
# The full text goes beside it (signed_text, #168), and that is what verification reads.
# The marker's wording must not change: a report that is already final is recognised as our own
# work by its exact conclusion, so a new wording would refuse every long one signed before it.
TRUNCATION_MARKER = "[TRUNCATED BY ris-sign-bridge: fhir2 caps conclusion at 1024 chars; full text in RIS] "

# fhir2 has answered a lone 401 in the middle of a good run (docs/signoff-link.md), so one refusal of
# the full text does not decide that the sign lands cut.
FULL_TEXT_TRIES = 3
FULL_TEXT_RETRY_SECONDS = 2

# A resolve miss is re-logged on this cadence (~5 min at the default poll): a lost human sign
# is the highest-consequence state this bridge has, and a single line that scrolled away hours
# ago is functionally silence -- while every-cycle logging is one line per 10s per stuck report.
MISS_LOG_EVERY = 30

# A 5xx for the full text is an outage, not a refusal: the sign waits and is tried again each cycle.
# After this many cycles (about five minutes at the default poll, longer than a restart of OpenMRS)
# it lands cut, because a lost sign is worse than a cut one.
FULL_TEXT_OUTAGE_CYCLES = MISS_LOG_EVERY

# What to do with a COMPLETED report whose seeded DiagnosticReport is already final with a
# DIFFERENT conclusion (#102): that final is not our work, it is a leftover rehearsal
# `finalize` (run-book §6) from before the radiologist read the study. "Never overwrite a
# final report" stays the default, so the bridge refuses -- but now loudly and retrying, so a
# `report_seeder.py restage` (which returns the seed to preliminary) lets the sign bridge on
# the next cycle without a container restart. Set to 1/true to project the human sign over the
# stale final instead: the signed read is newer than any seed by construction, but overwriting
# a final chart record is a deliberate per-deployment call, not a silent default.
OVERWRITE_STALE_FINAL = (
    os.environ.get("BRIDGE_OVERWRITE_STALE_FINAL", "").strip().lower() in ("1", "true", "yes"))

# The #105 Class B guard. Three cohort studies reached the host with their IMPRESSION gone --
# head kept, tail dropped exactly at the header. Nothing in this repo makes that shape
# (clamp_conclusion keeps the TAIL and never fires under the cap; strip_html never collapses
# whitespace runs), so it arrived RIS-side. This bridge is the only writer that projects RIS
# text onto a seeded DiagnosticReport, so it is the only place that can turn such a body into
# a destroyed chart narrative -- and it did so unconditionally.
#
# So: never trade an impression for one that has none. Verification parses `conclusion` and the
# flip-to-final rehearsal cues on that section, so losing it degrades both silently. Same
# posture as the stale-final refusal above -- refuse, log loudly, and KEEP RETRYING, so a
# restage or a corrected re-sign bridges on the next cycle with no restart. Set to 1/true when
# a radiologist really does sign a body with no impression and the projection must land anyway.
ALLOW_IMPRESSION_LOSS = (
    os.environ.get("BRIDGE_ALLOW_IMPRESSION_LOSS", "").strip().lower() in ("1", "true", "yes"))

# #159: both refusals above leave the human sign in the RIS and nowhere else, and only this log
# said so. The reading worklist kept the study as "to read", or as "Read" when a rehearsal's
# workflow had already archived it on the stale final, so nobody at the list could tell that a
# sign had been made and stopped. The bridge now puts the refusal on the study's row as a
# SIGN_REFUSED step with a reason code (never report text), and takes it off when the sign lands
# or its report is voided. Best-effort, like every worklist publish: an unreachable worklist-api
# costs the row, never the bridge.
WORKLIST_API_URL = os.environ.get("WORKLIST_API_URL", "http://worklist-api:8107").rstrip("/")
REASON_IMPRESSION_MISSING = "impression_missing"
REASON_STALE_FINAL = "stale_final"


class WorklistRefusals:
    """The refused signs on the worklist, by accession, and the calls that change them (#159).

    The worklist is keyed by StudyInstanceUID and the bridge only has the accession, so the uid
    comes from the worklist's own listing, as `report_seeder.restage` does. A refusal is published
    on its first cycle and again only when its reason changes, not on every 10s retry. A publish
    that fails is tried again on the MISS_LOG_EVERY cadence, so a worklist-api outage does not
    mean a /worklist fetch every cycle.

    The worklist-api serves a refusal over the orchestrator's step, SIGNED included, so only the
    bridge takes one off. A restart must not forget them: the remedies for both refusals
    (BRIDGE_OVERWRITE_STALE_FINAL, BRIDGE_ALLOW_IMPRESSION_LOSS) recreate the container, and the
    sign that then lands has to clear the refusal the previous container put up. So `load()`
    reads the refused rows back from /worklist at the start of each cycle until it gets an
    answer. Only a 2xx is an answer: the worklist-api answers 503 with a JSON body while Orthanc
    is not up, which on a stack restart is exactly when the bridge starts (#192). A clear asked
    for before that answer is held and done once the rows are read. A clear whose DELETE fails is
    sent again on the MISS_LOG_EVERY cadence until the worklist-api takes it."""

    def __init__(self, base_url: str = WORKLIST_API_URL, http=None) -> None:
        self._base = base_url.rstrip("/")
        self._http = http
        self.shown: dict[str, tuple[str, str]] = {}    # accession -> (studyInstanceUID, reason)
        self._tries: dict[str, tuple[str, int]] = {}   # accession -> (reason, attempts) unshown
        self.loaded = False
        self._held: set[str] = set()                   # accessions cleared before load()
        self._clearing: dict[str, tuple[str, int]] = {}  # accession -> (uid, cycles) DELETE failed

    def load(self) -> None:
        """Read the refusals already on the worklist, once: the previous container's."""
        if self.loaded:
            return
        try:
            items = self._worklist_items()
        except Exception as e:  # noqa: BLE001 -- visibility only; tried again next cycle
            print(f"could not read the refused signs already on the worklist: {e!r}", flush=True)
            return
        self.loaded = True
        for row in items:
            accession, uid = row.get("accessionNumber"), row.get("studyInstanceUID")
            if row.get("step") == "SIGN_REFUSED" and accession and uid:
                self.shown.setdefault(accession, (uid, row.get("stepReason") or ""))
        held, self._held = self._held, set()
        for accession in held:
            self.cleared(accession)

    def _client(self):
        if self._http is None:
            import httpx  # same lazy import as report_seeder: tests never need it
            self._http = httpx
        return self._http

    def _worklist_items(self) -> list[dict]:
        """The worklist's rows. Anything but a 2xx raises: the 503 the worklist-api gives while
        Orthanc is down has a JSON body with no `items`, and reading that as an empty worklist
        made a restarted bridge forget every refusal the previous one put up (#192)."""
        resp = self._client().get(f"{self._base}/worklist", timeout=10.0)
        if not 200 <= resp.status_code < 300:
            raise RuntimeError(f"the worklist answered {resp.status_code}")
        return resp.json().get("items", [])

    def _row(self, accession: str) -> tuple[str, str] | None:
        try:
            items = self._worklist_items()
        except Exception as e:  # noqa: BLE001 -- visibility only
            print(f"{accession}: could not read the worklist to show the refused sign: {e!r}",
                  flush=True)
            return None
        row = next((r for r in items if r.get("accessionNumber") == accession), None)
        if not row or not row.get("studyInstanceUID"):
            print(f"{accession}: no worklist row to show the refused sign on", flush=True)
            return None
        return row["studyInstanceUID"], row.get("workflowId") or "ris-sign-bridge"

    def refused(self, accession: str, reason: str) -> None:
        if self.shown.get(accession, (None, None))[1] == reason:
            return
        tried, n = self._tries.get(accession, (reason, 0))
        n = n + 1 if tried == reason else 1
        self._tries[accession] = (reason, n)
        if n != 1 and n % MISS_LOG_EVERY:
            return
        row = self._row(accession)
        if row is None:
            return
        uid, workflow_id = row
        body = {"studyInstanceUID": uid, "workflowId": workflow_id,
                "changedAt": datetime.now(timezone.utc).isoformat(),
                "state": "SIGN_REFUSED", "reason": reason}
        try:
            status = self._client().post(f"{self._base}/state", json=body, timeout=5.0).status_code
        except Exception as e:  # noqa: BLE001 -- visibility only
            print(f"{accession}: could not show the refused sign on the worklist: {e!r}", flush=True)
            return
        if not 200 <= status < 300:
            print(f"{accession}: the worklist answered {status} to the refused sign", flush=True)
            return
        self.shown[accession] = (uid, reason)
        self._tries.pop(accession, None)
        self._clearing.pop(accession, None)   # a late retry must not take the new refusal off
        print(f"{accession}: the worklist now shows the refused sign ({reason})", flush=True)

    def cleared(self, accession: str) -> None:
        """The sign landed, or its report is gone: take the refusal off the row."""
        self._tries.pop(accession, None)
        shown = self.shown.pop(accession, None)
        if shown is None:
            if not self.loaded:
                self._held.add(accession)
            return
        self._delete(accession, shown[0], 0)

    def retry_clears(self) -> None:
        """Send again, every MISS_LOG_EVERY cycles, the clears whose DELETE failed (#192). The
        sign has landed, so nothing else would ever ask for the clear again."""
        for accession, (uid, cycles) in list(self._clearing.items()):
            cycles += 1
            if cycles % MISS_LOG_EVERY:
                self._clearing[accession] = (uid, cycles)
            else:
                self._delete(accession, uid, cycles)

    def _delete(self, accession: str, uid: str, cycles: int) -> None:
        try:
            status = self._client().delete(f"{self._base}/state/{uid}/refusal",
                                           timeout=5.0).status_code
        except Exception as e:  # noqa: BLE001 -- visibility only
            status = repr(e)
        if status == 204:
            if self._clearing.pop(accession, None):
                print(f"{accession}: the refused sign is off the worklist now", flush=True)
            return
        self._clearing[accession] = (uid, cycles)
        print(f"{accession}: could not take the refused sign off the worklist ({status}); "
              f"trying again in {MISS_LOG_EVERY} cycles", flush=True)

    def sweep(self, accessions: set[str]) -> None:
        """Clear the refusals whose report is no longer COMPLETED, because it was voided: a
        restage does that, and it is the remedy for both refusals (run-book section 6)."""
        for accession in [a for a in self.shown if a not in accessions]:
            self.cleared(accession)
        for accession in [a for a in self._tries if a not in accessions]:
            del self._tries[accession]


def _note_miss(missing: dict[int, int], report_id: int, what: str) -> None:
    n = missing[report_id] = missing.get(report_id, 0) + 1
    if n == 1 or n % MISS_LOG_EVERY == 0:
        print(f"report {report_id}: {what}; retrying (attempt {n})", flush=True)


def _fhir_instant(dt) -> str | None:
    """A naive OpenMRS datetime -> a FHIR instant, or None if there is nothing to stamp.

    The module's datetimes carry no timezone and OpenMRS stores them in the server's zone, which
    is UTC on every stack we run (checked against the #70 sign: date_created 19:09 matched the
    19:09Z the bridge and the orchestrator both logged). Treating them as UTC is therefore exact
    here and off by the server offset nowhere we deploy. A deployment that runs OpenMRS on a
    non-UTC server would need this to read that offset instead of assuming it.
    """
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000+00:00")


def _link_full_text(c, report: dict, patient_uuid: str, text: str, when: str | None) -> str | None:
    """Store the full text and point `report` at it. None when fhir2 keeps refusing it (a 4xx), for
    example on a stack whose concept bootstrap never ran (422): the sign then lands cut, as it did
    before #168, because a lost sign is worse than a cut one. An outage raises instead, like the
    report's own save, and the next cycle tries both again. A 5xx on the last try is an outage too:
    fhir2 did not refuse the text, it could not answer."""
    for attempt in range(FULL_TEXT_TRIES):
        if attempt:
            time.sleep(FULL_TEXT_RETRY_SECONDS)
        try:
            ref = signed_text.write(c, patient_uuid, text, when)
        except httpx.HTTPStatusError as e:
            print(f"fhir2 refused a signed report's full text: HTTP {e.response.status_code} "
                  f"(try {attempt + 1} of {FULL_TEXT_TRIES})", flush=True)
            if e.response.status_code >= 500 and attempt == FULL_TEXT_TRIES - 1:
                raise
            continue
        report["result"] = (report.get("result") or []) + [{"reference": ref}]
        return ref
    return None


def completed_reports(conn):
    # p.uuid rides along so the bridged DiagnosticReport can carry the signer as a
    # Practitioner reference (#93): fhir2 maps Practitioner ids to provider uuids.
    #
    # The sign instant (#110) is coalesce(date_changed, date_created), NOT report_date: the
    # module's report_date is a DATE, so it carries the day and drops the time, and a
    # day-precision issued cannot serve the time-in-state metrics that read it. A report is
    # completed once and not edited after, so its last write IS the completion.
    with conn.cursor() as cur:
        cur.execute(
            "select rr.report_id, rr.report_body, o.accession_number, pn.given_name, "
            "pn.family_name, p.uuid, coalesce(rr.date_changed, rr.date_created) "
            "from radiology_report rr "
            "join orders o on o.order_id = rr.order_id "
            "left join provider p on p.provider_id = rr.principal_results_interpreter "
            "left join person_name pn on pn.person_id = p.person_id and pn.voided = 0 "
            "where rr.report_status = 'COMPLETED' and rr.voided = 0")
        return cur.fetchall()


def connect():
    # Imported here, not at module scope: the mimic-etl-tests lane installs no pymysql
    # (DB-path-only dependency, the same treatment omrs_client gives it at _db()), and a
    # module-level import makes every test that touches this module fail to collect.
    import pymysql
    return pymysql.connect(
        host=os.environ.get("OMRS_DB_HOST", "mariadb"),
        port=int(os.environ.get("OMRS_DB_PORT", "3306")),
        user=os.environ.get("OMRS_DB_USER", "openmrs"),
        password=os.environ.get("OMRS_DB_PASS", "openmrs"),
        database=os.environ.get("OMRS_DB_NAME", "openmrs"),
        autocommit=True)


def bridge_cycle(conn, c, bridged: set[int], missing: dict[int, int],
                 refusals: WorklistRefusals | None = None) -> None:
    """One pass over COMPLETED RIS reports. `bridged` holds report_ids DONE (flipped, or found
    already final with our own conclusion); `missing` counts consecutive resolve misses AND
    stale-final refusals per report_id, so each is RETRIED every cycle and logged on the first
    and every MISS_LOG_EVERY-th attempt -- a resolve miss is routinely transient (ETL still
    loading, fhir2 hiccup, order arriving late), a stale final clears on an operator restage,
    and a permanent skip turns either into a silently lost human sign until a container
    restart (#90, #102).

    `refusals` puts the two refusals on the worklist (#159); main() passes one, and without it
    nothing is published."""
    rows = completed_reports(conn)
    if refusals:
        refusals.load()
        refusals.retry_clears()
    for report_id, body, accession, given, family, provider_uuid, signed_at in rows:
        if report_id in bridged:
            continue
        order = c.order_for_accession(accession)
        if not order:
            _note_miss(missing, report_id, f"no order for {accession}")
            continue
        fhir_id = c.find_seeded_report(order["patient_uuid"], order["order_uuid"])
        if not fhir_id:
            _note_miss(missing, report_id, f"no seeded fhir report for {accession}")
            continue
        r = c._fget(f"DiagnosticReport/{fhir_id}")
        signer = f"{given or ''} {family or ''}".strip()
        body_text = strip_html(body)
        conclusion, was_truncated = clamp_conclusion(body_text, reserve=len(TRUNCATION_MARKER))
        if was_truncated:
            conclusion = TRUNCATION_MARKER + conclusion
        if r.get("status") == "final":
            # Two ways a seed gets to final, and only one is ours (#102). Our own write is
            # byte-reproducible from the RIS body (the strip + clamp + marker above), so a
            # matching conclusion is a previous cycle's work: quiet idempotent skip. A
            # differing conclusion is a stale rehearsal finalize that predates the read; the
            # human sign has NOT reached fhir2, and silence here cost a live demo study
            # (s50279568, 2026-08-06).
            stored = r.get("conclusion") or ""
            if stored == conclusion:
                missing.pop(report_id, None)
                bridged.add(report_id)
                if refusals:
                    refusals.cleared(accession)
                continue
            if not was_truncated and strip_html(stored) == conclusion:
                # Also ours -- written by the pre-fixpoint strip_html, which left literal
                # tags in double-encoded bodies (the TinyMCE paste class): running the fixed
                # strip over the stored text lands exactly on today's projection, which no
                # foreign text can do. Re-project it clean rather than skip (the mangle is
                # what parked s56689183 at the verification gate) and rather than refuse
                # (which would page the operator over our own old bug). A stale rehearsal
                # finalize never takes this branch -- its stored narrative strips to itself,
                # not to this body. Truncated writes stay on the refuse path: the marker
                # arithmetic makes the equality unprovable there.
                print(f"report {report_id}: seeded DiagnosticReport/{fhir_id} for {accession} "
                      f"holds our own pre-fixpoint half-stripped write; re-projecting it clean",
                      flush=True)
            elif not OVERWRITE_STALE_FINAL:
                # Not added to `bridged`: keep retrying so a run-book restage (seed back to
                # preliminary) is picked up on the next cycle, and reuse the miss cadence so
                # the refusal stays visible without per-cycle spam.
                _note_miss(missing, report_id,
                           f"seeded DiagnosticReport/{fhir_id} for {accession} is already "
                           f"final with a DIFFERENT conclusion ({len(r.get('conclusion') or '')} "
                           f"chars stored vs {len(body_text)} signed); REFUSING to overwrite -- "
                           f"restage the study or set BRIDGE_OVERWRITE_STALE_FINAL=1")
                if refusals:
                    refusals.refused(accession, REASON_STALE_FINAL)
                continue
            else:
                print(f"report {report_id}: seeded DiagnosticReport/{fhir_id} for {accession} was "
                      f"already final with a different conclusion "
                      f"({len(r.get('conclusion') or '')} chars stored vs {len(body_text)} signed); "
                      f"BRIDGE_OVERWRITE_STALE_FINAL is set, projecting the human sign over it",
                      flush=True)
        if (not ALLOW_IMPRESSION_LOSS and has_impression(r.get("conclusion") or "")
                and not has_impression(conclusion)):
            # Not added to `bridged`: keep retrying, so a corrected re-sign or a restage is
            # picked up without a container restart -- the same cadence as a resolve miss.
            _note_miss(missing, report_id,
                       f"signed body for {accession} has NO IMPRESSION but seeded "
                       f"DiagnosticReport/{fhir_id} does ({len(r.get('conclusion') or '')} chars "
                       f"stored vs {len(conclusion)} signed); REFUSING to overwrite -- this is "
                       f"the #105 Class B shape. Re-sign with the impression, restage the study, "
                       f"or set BRIDGE_ALLOW_IMPRESSION_LOSS=1")
            if refusals:
                refusals.refused(accession, REASON_IMPRESSION_MISSING)
            continue
        issued = _fhir_instant(signed_at)
        # Before the report turns final: verification starts on that, and it reads the full text.
        old_texts = signed_text.unlink(c, r)
        if was_truncated:
            try:
                where = _link_full_text(c, r, order["patient_uuid"], html_to_lines(body), issued)
            except httpx.HTTPStatusError as e:
                # fhir2 answered 5xx to the last try. Nothing is saved yet, so this sign waits for
                # the next cycle and the rows after it are still tried. Not added to `bridged`.
                # `missing` counts the wait together with the row's other misses.
                if missing.get(report_id, 0) + 1 < FULL_TEXT_OUTAGE_CYCLES:
                    _note_miss(missing, report_id,
                               f"fhir2 answered HTTP {e.response.status_code} for the full text of "
                               f"the signed report for {accession}; the sign waits for it")
                    continue
                where = None
            old_texts = [ref for ref in old_texts if ref != where]
            print(f"report {report_id}: signed body is {len(body_text)} chars but fhir2 caps "
                  f"conclusion at {FHIR2_CONCLUSION_MAX}; conclusion keeps the FINDINGS/IMPRESSION "
                  f"end WITH an in-band marker, "
                  + (f"and the full text is {where}" if where else
                     "and fhir2 refused the full text -- verification sees a partial body"),
                  flush=True)
        missing.pop(report_id, None)
        r["conclusion"] = conclusion
        r["status"] = "final"
        # Restamp the sign instant (#110). The flip reuses the study's SEEDED DiagnosticReport, so
        # without this `issued` keeps the ETL seed's timestamp: the #70 hosted run produced a
        # report signed 2026-08-07 carrying issued 2026-07-24. docs/signoff-link.md maps
        # issued -> the poller's signedAt, so every time-in-state and turnaround number computed
        # off a rehearsal (#76) would be wrong by the age of the cohort load, and wrong in the
        # flattering direction. Unlike performer and identifier, `issued` genuinely round-trips on
        # this fhir2 (PUT echo AND readback, probed live 2026-08-07), so this is ours to fix.
        # A row with no timestamp at all leaves the seed value rather than inventing one.
        if issued:
            r["issued"] = issued
        # Stamp the signer as performer (#93): a UI sign attributes the report, so the bridged
        # equivalent must too, or the final chart copy carries no radiologist. Practitioner id =
        # the interpreter's provider uuid in fhir2. A COMPLETED report without an interpreter
        # row still bridges (losing the sign would be worse than losing the attribution), it is
        # just left unstamped and the bridged log line says so.
        # KNOWN LIMIT (live-verified 2026-08-05): this fhir2 build (4.1.0) accepts the PUT and
        # silently DROPS performer AND resultsInterpreter, the same accepts-and-drops family as
        # its identifier handling. The stamp still goes out because it costs nothing and starts
        # working the day the translator does; until then the RIS row
        # (radiology_report.principal_results_interpreter) and this log line are the
        # authoritative attribution record.
        if provider_uuid:
            performer = {"reference": f"Practitioner/{provider_uuid}"}
            if signer:
                performer["display"] = signer
            r["performer"] = [performer]
        c._fput("DiagnosticReport", fhir_id, r)
        signed_text.void(c, old_texts)
        bridged.add(report_id)
        print(f"bridged RIS report {report_id} ({accession}, signed by "
              f"{signer or 'UNKNOWN: no interpreter recorded'}) "
              f"-> DiagnosticReport/{fhir_id} final", flush=True)
        if refusals:
            refusals.cleared(accession)
    if refusals:
        refusals.sweep({row[2] for row in rows})


def main() -> None:
    c = OmrsClient()
    conn = None
    print(f"ris-sign-bridge up; polling every {POLL_SECONDS}s", flush=True)
    bridged: set[int] = set()
    missing: dict[int, int] = {}
    refusals = WorklistRefusals()
    while True:
        try:
            if conn is None:
                conn = connect()
            conn.ping()
            bridge_cycle(conn, c, bridged, missing, refusals)
        except Exception as e:  # noqa: BLE001 -- keep the bridge alive across transient outages
            print(f"bridge cycle error: {e!r}", flush=True)
            conn = None
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
