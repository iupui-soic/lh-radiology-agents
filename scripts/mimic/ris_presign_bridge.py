"""fhir2 -> RIS presign bridge (M5 workaround for the o3 module's read-side gap).

The AI's pre-sign impression is written to fhir2 as a `preliminary` DiagnosticReport
stamped with our authorship concept (see docs/presign-concept.md), but the o3
radiology module's Report form reads from its own `radiology_report` mariadb table --
not from fhir2 -- so the DiagnosticReport is a shadow write that never reaches the
"Diagnosis" text field the radiologist actually opens. Without a row in
`radiology_report`, the form shows nothing and the radiologist writes from scratch.

This bridge does the read from the other direction: poll fhir2 for AI-authored
preliminary DiagnosticReports, resolve each to its OpenMRS order, and INSERT/UPDATE
a `radiology_report` row with `report_status='DRAFT'` and the AI's draft as
`report_body`: the whole sectioned report when there is one (#168), or the impression
alone. When the radiologist opens `radiologyReport.form?reportId=<n>`, the Diagnosis
field is already populated -- they edit or accept, hit Complete, and the existing
`ris_sign_bridge` (post-sign direction) flows the sign-off back to fhir2.

Safety rails:
- Only INSERT when no `radiology_report` row exists for the order yet -- never
  create a duplicate.
- Only UPDATE when the existing row is `DRAFT` AND its `report_body` is NULL/empty
  -- never overwrite a radiologist's own text, even if we later have a "better"
  draft. The radiologist's own work is authoritative.
- Only touch rows whose fhir2 DiagnosticReport carries OUR concept stamp -- a
  radiologist's own preliminary draft (different code) is left alone.
- Written rows are stamped to a dedicated service user (`ai-presign-bridge`), not
  to admin -- the audit trail says who wrote the draft.

Best-effort: transient fhir2/db errors are logged and the loop continues. The
radiologist can always write the report by hand; a missing draft is a graceful
degrade, not a broken workflow.

A draft that could not be written is tried again (#201). The poll does not move past
it, so the next cycle reads it again, for up to BRIDGE_MAX_TRIES cycles. After that
the bridge says so in one line that names the draft and the reason, and moves on.
"""
from __future__ import annotations
import html
import os
import time
import uuid

from omrs_client import OmrsClient

POLL_SECONDS = int(os.environ.get("BRIDGE_POLL_SECONDS", "10"))

# How many cycles a draft that could not be written is tried before the bridge gives it up (#201).
# At the default poll that is about five minutes: long enough for an order that was not in the
# table yet, or for a database error to pass, and short enough that a draft that can never be
# written (its order was voided) does not hold the poll at its date for good.
MAX_TRIES = max(1, int(os.environ.get("BRIDGE_MAX_TRIES", "30")))  # below 1 nothing would be logged

# The outcome of a draft whose order is not in the RIS. It is the one outcome that is tried again
# without an error having been raised, so bridge_all looks for it by this name.
NO_ORDER = "no-order"

# The AI authorship stamp -- must match the canonical concept configured on the
# orchestrator via ``FHIR2_PRESIGN_REPORT_CONCEPT`` (see
# libs/radagent-common/radagent_common/fhir_client.py:_presign_report_concept()) and
# the UUID provisioned by docker/openmrs/bootstrap_presign_concept.py. A
# DiagnosticReport without this exact concept code is a human draft (or someone
# else's system) and is NOT ours to touch.
#
# Env var name kept in lockstep with the orchestrator per !107 review: if a
# deployment moves the concept there, the bridge follows via the same knob.
FHIR2_PRESIGN_REPORT_CONCEPT = os.environ.get(
    "FHIR2_PRESIGN_REPORT_CONCEPT",
    "e3641471-3f25-57b4-ab27-a3ebc66e481e",
)

# The concept on the Observation that carries a sectioned draft's full text (#168), which the report's
# `result` points to. Same rule: without it the text is not ours to use. Kept equal to the
# orchestrator's by libs/radagent-common/tests/test_presign_concept_drift.py.
FHIR2_PRESIGN_TEXT_CONCEPT = os.environ.get(
    "FHIR2_PRESIGN_TEXT_CONCEPT",
    "d357eeee-e364-5024-980c-05007385de31",
)

# Service user for audit stamping (!107 review). The `radiology_report` row's
# `creator`, `changed_by` (and the underlying person's `creator`) all point at this
# user's id so a bridge-written draft is distinguishable from an admin-written one
# in the audit trail. Provisioned on first bridge start if missing; the row itself
# is created as a person + person_name + users triple, unretired, no roles assigned
# (this account is never intended for interactive login, only as an authorship
# stamp). Username is overridable via env so a deployment can point at an existing
# service user rather than have the bridge auto-create.
SERVICE_USER_SYSTEM_ID = os.environ.get(
    "RIS_PRESIGN_BRIDGE_USERNAME", "ai-presign-bridge"
)

# NO length clamp on report_body, deliberately (#100). This file briefly carried one, capping
# the body at 240 chars, because OpenMRS core validated RadiologyReport.body against hibernate
# metadata that declared no length and so reported its default of 255: a longer draft populated
# the Diagnosis field and then refused to save, stranding the radiologist. lh-radiology!91 maps
# the property `type="text"` to match the longtext the schema already declares, so that cap is
# gone, and the o3 pin here rides the build that carries it.
#
# A sectioned draft (#168) is longer than fhir2's 1024-character conclusion, and the Observation it
# comes from has no such limit. Do not re-add a clamp: a silent truncation here shortens a report a
# radiologist then signs.


def connect_db():
    """Fresh pymysql connection, matching ris_sign_bridge's config surface.

    ``import pymysql`` lives INSIDE this function on purpose (!107 review round 3):
    the mimic-etl-tests CI lane installs no pymysql (DB-path-only dependency, the
    same treatment omrs_client._db() and ris_sign_bridge.connect() use), and a
    module-level import would fail collection for every test that touches this
    module -- taking the whole test suite down with it.

    ``autocommit=True`` is the default for INSERT/UPDATE of ``radiology_report``
    rows (single-statement, order-scoped, safe under a rare double-fire). The
    initial service-user bootstrap flips this off for the multi-statement
    person + person_name + users triple; see ``ensure_service_user``.
    """
    import pymysql
    return pymysql.connect(
        host=os.environ.get("OMRS_DB_HOST", "mariadb"),
        port=int(os.environ.get("OMRS_DB_PORT", "3306")),
        user=os.environ.get("OMRS_DB_USER", "openmrs"),
        password=os.environ.get("OMRS_DB_PASS", "openmrs"),
        database=os.environ.get("OMRS_DB_NAME", "openmrs"),
        autocommit=True,
    )


def ensure_service_user(conn) -> int:
    """Look up (or provision) the AI presign bridge's service user, return user_id.

    Per !107 review, the `radiology_report` row's audit columns must distinguish a
    bridge write from an admin write. Uses `system_id` as the discriminator (same
    convention `docker/openmrs/bootstrap_presign_concept.py` uses to find admin).

    Provisioning strategy on first bridge start when the user is missing:
      1. INSERT into person (gender='M' is a placeholder; OpenMRS requires a value)
      2. INSERT into person_name (given='AI', family='Presign Bridge')
      3. INSERT into users (system_id, username, person_id -> the row we just made)
    Each INSERT uses admin's user_id (1) as its own `creator` -- the seed superuser
    is the only user guaranteed to exist at bridge boot. From then on, the bridge
    stamps its own writes to the new user.

    The three INSERTs run as a single transaction (autocommit temporarily off,
    explicit commit/rollback) per @sunbiz's !107 review: a partial failure would
    otherwise orphan a `person` row -- retry then produces a second orphan and only
    the third try creates a complete triple, leaving two dangling persons in the
    audit tables. With the transaction the retry is clean-slate.

    No role assignment: this account is never intended for interactive login. If a
    deployment provisions the user out-of-band (via bootstrap or by hand) with the
    same system_id, this function finds it and skips the INSERT.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT user_id FROM users WHERE system_id=%s AND retired=0 LIMIT 1",
            (SERVICE_USER_SYSTEM_ID,),
        )
        row = cur.fetchone()
        if row:
            return row[0]

    # Multi-statement bootstrap: switch to explicit transaction so a partial
    # failure rolls back the whole triple rather than orphaning a person row.
    conn.autocommit(False)
    try:
        with conn.cursor() as tx:
            # Create person
            person_uuid = str(uuid.uuid4())
            tx.execute(
                "INSERT INTO person (gender, dead, creator, date_created, uuid, voided) "
                "VALUES ('M', 0, 1, NOW(), %s, 0)",
                (person_uuid,),
            )
            person_id = tx.lastrowid

            # Create person_name
            name_uuid = str(uuid.uuid4())
            tx.execute(
                "INSERT INTO person_name "
                "(person_id, preferred, given_name, family_name, creator, date_created, uuid, voided) "
                "VALUES (%s, 1, %s, %s, 1, NOW(), %s, 0)",
                (person_id, "AI", "Presign Bridge", name_uuid),
            )

            # Create users row
            user_uuid = str(uuid.uuid4())
            tx.execute(
                "INSERT INTO users "
                "(system_id, username, person_id, creator, date_created, uuid, retired) "
                "VALUES (%s, %s, %s, 1, NOW(), %s, 0)",
                (SERVICE_USER_SYSTEM_ID, SERVICE_USER_SYSTEM_ID, person_id, user_uuid),
            )
            new_user_id = tx.lastrowid
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.autocommit(True)

    print(
        f"  provisioned service user system_id={SERVICE_USER_SYSTEM_ID} "
        f"user_id={new_user_id} person_id={person_id}",
        flush=True,
    )
    return new_user_id


def order_id_for_uuid(conn, order_uuid: str):
    """Internal orders.order_id from its uuid -- the join key `radiology_report` needs.

    Returns None if the order is missing or voided; a bridge that can't resolve the
    order simply skips the study rather than writing an orphaned row.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT order_id FROM orders WHERE uuid=%s AND voided=0",
            (order_uuid,),
        )
        row = cur.fetchone()
        return row[0] if row else None


def existing_report(conn, order_id: int):
    """The current radiology_report row for this order, or None.

    Returns (report_id, report_status, report_body, creator, changed_by) so the caller can decide
    whether to skip (radiologist has touched it), REFRESH (a draft we wrote ourselves, now stale),
    UPDATE (empty draft), or INSERT (nothing yet).

    `creator`/`changed_by` are what tell our own draft apart from a radiologist's edit. Without
    them the bridge could only ask "is the body empty", so a draft it had written itself looked
    identical to one a radiologist had typed into, and it backed off forever: 30 studies on the
    demo host were still showing the pre-#103 deterministic template long after the LLM path
    started producing real prose, and nothing would ever have refreshed them.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT report_id, report_status, report_body, creator, changed_by "
            "FROM radiology_report WHERE order_id=%s AND voided=0 "
            "ORDER BY report_id DESC LIMIT 1",
            (order_id,),
        )
        return cur.fetchone()


def insert_draft(conn, order_id: int, body: str, service_user_id: int) -> int:
    """Create a fresh DRAFT radiology_report row so the radiology module's Report
    form shows the AI's Diagnosis text on first open.

    `creator=service_user_id` per !107 review -- the audit trail names the bridge,
    not admin. `voided` defaults to 0 but is set explicitly to be self-documenting.
    """
    row_uuid = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO radiology_report "
            "(order_id, report_status, report_body, creator, date_created, uuid, voided) "
            "VALUES (%s, 'DRAFT', %s, %s, NOW(), %s, 0)",
            (order_id, body, service_user_id, row_uuid),
        )
        return cur.lastrowid


def update_draft_body(
    conn, report_id: int, body: str, service_user_id: int
) -> None:
    """Write a DRAFT row's report_body: either filling an empty one, or refreshing one this
    bridge wrote earlier whose impression has since changed (#106). Never runs on a radiologist's
    text or a non-DRAFT status -- the caller enforces that by checking creator/changed_by; this
    function is dumb on purpose so an accidental call from the wrong branch cannot silently
    overwrite.

    `changed_by=service_user_id` per !107 review -- the audit trail names the
    bridge for the update, not admin.
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE radiology_report "
            "SET report_body=%s, changed_by=%s, date_changed=NOW() "
            "WHERE report_id=%s",
            (body, service_user_id, report_id),
        )


def has_our_stamp(resource: dict) -> bool:
    """Whether this DiagnosticReport was written by our AI presign path.

    The discriminator is the concept code on `code.coding` -- mirrors the
    `_find_presign_draft` check in libs/radagent-common/radagent_common/fhir_client.py.
    A resource without our stamp is either a radiologist's own preliminary draft or
    another system's output; either way, not ours to bridge.
    """
    codes = [c.get("code") for c in ((resource.get("code") or {}).get("coding") or [])]
    return FHIR2_PRESIGN_REPORT_CONCEPT in codes


def draft_body(c: OmrsClient, resource: dict) -> str:
    """What goes into the report form: the whole sectioned draft as HTML (#168), or the conclusion
    as it is when the draft is an impression alone.

    Raises when the full text cannot be read. The caller then leaves the row as it is and tries
    again, because the conclusion would replace a whole draft with its last section.
    """
    for link in resource.get("result") or []:
        ref = link.get("reference") or ""
        if not ref.startswith("Observation/"):
            continue
        obs = c._fget(ref)
        codes = [x.get("code") for x in ((obs.get("code") or {}).get("coding") or [])]
        text = (obs.get("valueString") or "").strip()
        if FHIR2_PRESIGN_TEXT_CONCEPT in codes and text:
            return as_html(text)
    return (resource.get("conclusion") or "").strip()


def as_html(text: str) -> str:
    """A paragraph per section and a line per region. The editor would run plain text together."""
    return "".join("<p>" + html.escape(section, quote=False).replace("\n", "<br />") + "</p>"
                   for section in text.split("\n\n"))


def service_request_uuid(resource: dict):
    """The ServiceRequest reference this DiagnosticReport is basedOn, or None.

    The reference format is `ServiceRequest/<uuid>` per fhir2's link convention.
    A DiagnosticReport with no basedOn is either an orphaned test or a global
    result; either way we can't route it to a specific order, so we skip it.
    """
    for ref in resource.get("basedOn") or []:
        r = ref.get("reference") or ""
        if r.startswith("ServiceRequest/"):
            return r.split("/", 1)[1]
    return None


def _bundle_next_link(bundle: dict):
    """The absolute URL of the Bundle's `next` page, if the server paged the result.

    Same shape fhir_client._bundle_next_link uses (#12): fhir2 returns a Bundle with a
    `link` array containing `{"relation": "next", "url": "<absolute URL with cursor
    baked in>"}` when there are more pages past `_count`. Absent when we are on the
    last page.
    """
    for link in bundle.get("link", []) or []:
        if isinstance(link, dict) and link.get("relation") == "next":
            return link.get("url")
    return None


def poll_fhir_reports(c: OmrsClient, cursor_iso: str) -> tuple[list, str]:
    """AI-authored preliminary DiagnosticReports updated since `cursor_iso`.

    Returns (matching_reports, latest_lastUpdated_across_all_pages).

    Pagination is real (!107 round 3): fhir2 serves at most `_count` (50) resources per
    page and includes a `next` link when there are more. Fetching only the first page
    and computing high-water from those 50 resources means an AI draft on page 2 could
    have an earlier `lastUpdated` than page 1's max (fhir2's `_sort=_lastUpdated` is
    best-effort, not guaranteed) -- the cursor would advance past that draft on the
    next poll and it would be missed forever. Same shape @sunbiz's #12 acceptance
    fix landed for fhir_client.poll_finalized_reports.

    So: follow every `next` link and compute the high-water as the MAX `lastUpdated`
    across ALL entries seen across ALL pages -- not the last page's max, and not
    just the filtered-match set. Any resource whatsoever moves the cursor past
    itself; matching (preliminary + AI-stamped) only decides which get returned to
    the caller for bridging.

    fhir2 doesn't accept `status` as a search parameter on this build (400s), same
    as the ris_sign_bridge design note observes. So the search is by `_lastUpdated`
    only and both the status filter (`preliminary`) and the AI-stamp filter run
    client-side inside this loop.
    """
    matching: list = []
    high_water = cursor_iso  # only ever moves forward

    # First page: relative fhir2 path via OmrsClient._fget so auth/base URL are set up
    # by the client's own config; subsequent pages come from `next` links which are
    # absolute URLs and go straight through the client's http session.
    bundle = c._fget(
        "DiagnosticReport",
        {"_lastUpdated": f"ge{cursor_iso}", "_sort": "_lastUpdated", "_count": "50"},
    )
    while True:
        for entry in bundle.get("entry", []) or []:
            r = entry.get("resource") or {}
            if r.get("resourceType") != "DiagnosticReport":
                continue

            # Advance high-water from the RAW stream so non-matching resources
            # still move it forward -- otherwise a page of finals or humans'
            # preliminaries would wedge the poll cursor forever. Done before the
            # status/stamp filter on purpose.
            lu = (r.get("meta") or {}).get("lastUpdated")
            if lu and lu > high_water:
                high_water = lu

            # Now filter for what we want to bridge.
            if r.get("status") != "preliminary":
                continue
            if not has_our_stamp(r):
                continue
            matching.append(r)

        next_url = _bundle_next_link(bundle)
        if not next_url:
            break
        # The next link is an absolute URL with its cursor baked into the query
        # string; reuse OmrsClient's http session for its shared auth setup.
        resp = c._http.get(next_url)
        resp.raise_for_status()
        bundle = resp.json()

    return matching, high_water


def bridge_report(conn, c: OmrsClient, resource: dict, service_user_id: int) -> str:
    """Bridge one AI DiagnosticReport into the radiology_report table.

    Returns a short outcome tag for the log line: `no-order`, `skip-touched`,
    `insert`, `update`, or `noop-same-text`. An error goes to the poll loop, which
    logs it and tries this report again in the next cycle. So does `no-order`: the
    draft can reach fhir2 before its order can be found here. Every other tag is a
    final answer.
    """
    fhir_id = resource.get("id") or "?"
    # The body exactly as it is written below. The noop-same-text comparison reads the row back, so
    # a text transformed on write but not on compare would never match, every cycle would report
    # skip-touched, and the bridge would look like it had hit a radiologist's edit.
    draft = draft_body(c, resource)
    if not draft:
        return f"{fhir_id}: skip-empty"

    sr_uuid = service_request_uuid(resource)
    if not sr_uuid:
        return f"{fhir_id}: skip-no-basedOn"

    order_id = order_id_for_uuid(conn, sr_uuid)
    if order_id is None:
        return f"{fhir_id}: {NO_ORDER} (sr={sr_uuid})"

    current = existing_report(conn, order_id)
    if current is None:
        new_id = insert_draft(conn, order_id, draft, service_user_id)
        return f"{fhir_id}: insert -> report_id={new_id} order_id={order_id}"

    report_id, status, body, creator, changed_by = current
    body_stripped = (body or "").strip()

    if body_stripped == draft:
        return f"{fhir_id}: noop-same-text report_id={report_id}"

    # Anything past DRAFT is signed or beyond: hands off, whatever wrote it.
    if status != "DRAFT":
        return f"{fhir_id}: skip-touched report_id={report_id} status={status}"

    # A DRAFT that is OURS and that nobody else has edited is ours to refresh (#106). Deciding on
    # the body alone treated our own earlier write as a radiologist's typing, so a draft went
    # stale the moment the impression changed and stayed stale forever: the demo host sat on 30
    # deterministic-template drafts long after the LLM path (#103) was producing real prose.
    # `creator`/`changed_by` are stamped with the service user by insert_draft/update_draft_body,
    # so ownership is already recorded -- it was simply never read.
    ours = creator == service_user_id and changed_by in (None, service_user_id)
    if body_stripped and not ours:
        # A radiologist created this draft, or edited ours. Their text is never overwritten.
        return f"{fhir_id}: skip-touched report_id={report_id} status={status}"

    update_draft_body(conn, report_id, draft, service_user_id)
    verb = "refresh" if body_stripped else "update"
    return f"{fhir_id}: {verb} report_id={report_id}"


def bridge_all(conn, c: OmrsClient, reports: list, high_water: str, service_user_id: int,
               tries: dict | None = None) -> str:
    """Bridge each report, and return how far the poll may move on: not past a draft that still
    needs another try, so the next cycle reads it again (#168, #201).

    A draft needs another try when its order is not in the RIS yet (`no-order`) or when bridging
    it raised. Before #201 only an error held the poll back, and it held it for good: `no-order`
    let the poll move on and the draft was never looked at again, and a draft that failed every
    time kept the poll at its date for ever.

    `tries` holds, for each draft that could not be written, how often it was tried and why it
    failed last. It is kept per version of a draft (its id and `lastUpdated`), the poll loop owns
    it, and it passes the same dict every cycle. A draft is given up at its MAX_TRIES-th try, with
    one line that names it and the reason, and from then on it does not hold the poll back. If it
    is read again anyway, because an older draft holds the poll or because it is the newest
    report, it is still tried, without another line. A new version of the draft counts from one.

    A draft that is waiting logs on its first try and when its reason changes, not every cycle.
    """
    tries = {} if tries is None else tries
    polled = set()
    for r in reports:
        fhir_id = r.get("id") or "?"
        updated = (r.get("meta") or {}).get("lastUpdated") or ""
        key = (fhir_id, updated)
        polled.add(key)
        try:
            outcome = bridge_report(conn, c, r, service_user_id)
            tag = outcome.split(": ", 1)[-1]
            reason = tag if tag.startswith(NO_ORDER) else None
        except Exception as e:  # noqa: BLE001 -- keep the bridge alive per-item
            reason = f"ERROR {e!r}"
        if reason is None:
            tries.pop(key, None)
            print(f"  {outcome}", flush=True)
            continue
        n, last_reason = tries.get(key, (0, None))
        n += 1
        tries[key] = (n, reason)
        if n < MAX_TRIES:
            high_water = min(high_water, updated)
            if reason != last_reason:
                print(f"  {fhir_id}: {reason}; try {n} of {MAX_TRIES}, trying again each cycle",
                      flush=True)
        elif n == MAX_TRIES:
            print(f"  {fhir_id}: GAVE UP after {n} tries, this draft is not in the RIS: {reason}",
                  flush=True)
    # A draft this poll did not return is behind the poll now, or has a new version.
    for key in [k for k in tries if k not in polled]:
        del tries[key]
    return high_water


def bridge_cycle(conn, c: OmrsClient, cursor_iso: str, service_user_id: int, tries: dict) -> str:
    """One poll and one pass over what it returned. Returns where the next poll starts: the
    newest `lastUpdated` seen on any report, so that reports that are not ours still move the poll
    forward, or the oldest draft that needs another try if that is earlier. Never backwards."""
    reports, high_water = poll_fhir_reports(c, cursor_iso)
    high_water = bridge_all(conn, c, reports, high_water, service_user_id, tries)
    return max(cursor_iso, high_water)


def main() -> None:
    print(f"ris-presign-bridge up; polling every {POLL_SECONDS}s", flush=True)
    print(f"  AI concept stamps: report {FHIR2_PRESIGN_REPORT_CONCEPT}, "
          f"full text {FHIR2_PRESIGN_TEXT_CONCEPT}", flush=True)

    c = OmrsClient()
    conn = None
    service_user_id = None
    # Cursor: a fixed early date on first start, then bumped to the latest
    # lastUpdated we saw. Kept in-memory only -- a restart re-processes from the
    # cursor floor, which is fine because every write path is idempotent
    # (order-scoped INSERT-if-missing, radiologist-touch-preserving UPDATE).
    cursor_iso = os.environ.get("BRIDGE_START_ISO", "2026-01-01T00:00:00.000Z")
    # The tries of each draft that could not be written yet (#201). In memory like the cursor: a
    # restart starts from the cursor floor and counts again.
    tries: dict = {}

    while True:
        try:
            if conn is None:
                conn = connect_db()
            conn.ping()

            if service_user_id is None:
                service_user_id = ensure_service_user(conn)
                print(f"  service user id: {service_user_id}", flush=True)

            cursor_iso = bridge_cycle(conn, c, cursor_iso, service_user_id, tries)
        except Exception as e:  # noqa: BLE001 -- transient outages must not kill the bridge
            print(f"bridge cycle error: {e!r}", flush=True)
            conn = None
            service_user_id = None  # re-run ensure on reconnect
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
