# Hosted-showcase TLS overlay (#75, repo half)

One command turns the dev stack into the hosted posture:

```bash
SIGNOFF_OVERRIDE_TOKEN=<real> A2A_CALLBACK_TOKEN=<real> INTERNAL_API_TOKEN=<real> \
docker compose -f docker-compose.yml -f docker-compose.tls.yml up -d
```

`docker-compose.tls.yml` adds a digest-pinned Caddy in front of everything and rebinds every
other published port to `127.0.0.1`. Off-box, the host exposes **80/443 and nothing else**;
host-side ops tooling (MIMIC ETL → Orthanc, report seeder → fhir2, temporal-ui/jaeger via SSH
tunnel) keeps its localhost ports unchanged.

## The main routes (docker/caddy/Caddyfile)

| Route | Upstream | Auth |
|---|---|---|
| `/openmrs/*` | `openmrs:8080` (RIS UI + fhir2) | OpenMRS's own accounts — radiologists sign under their own identity (#75 item 4); the agents' fhir2 calls carry `FHIR2_BASIC_*` against fhir2 itself. Deliberately **not** behind the proxy login (stacking would break both). |
| `/ingress/signoff/*` (`/ingress` stripped) | `orchestrator:8090` | The #57 override token, app-side. On this route so `SIGNOFF_OVERRIDE_URL` is tappable from a paged clinician's phone (#75 item 5). Only the override page is published; any other `/ingress/` path is a 404, since the rest of the ingress is called in-cluster. |
| `/openmrs/viewer-session`, `/openmrs/viewer-session/me` (prefix stripped) | `worklist-api:8107` | The viewer sign-in bridge (#163). Under `/openmrs` so the OpenMRS session cookie arrives; it turns that session into a viewer pass. |
| everything else | `ohif:80` | The shared proxy-level `basic_auth` by default (`VIEWER_SIGN_IN=shared`, #75 item 3). With `VIEWER_SIGN_IN=openmrs`, the OpenMRS session (#163): `forward_auth` lets a request through when it carries a valid viewer pass; a page load without one goes through the OpenMRS sign-in and back, anything else gets 401. OHIF's nginx already fans out same-origin to `/dicom-web` (Orthanc) and `/reading-api` (worklist-api), so **one sign-in guards the viewer, the images, and the reading worklist**. |

## Knobs (all env, all defaulted for a localhost rehearsal)

- `DEMO_DOMAIN` (default `localhost`) — the public name. On a real FQDN also set `DEMO_TLS` to
  an operator email and Caddy switches from its internal CA to ACME/Let's Encrypt automatically.
- `VIEWER_SIGN_IN` (default `shared`) — how the viewer origin knows who is reading (#163).
  `shared`: the shared proxy login below. `openmrs`: signing in to OpenMRS once opens the
  worklist, the viewer and the images. The viewer pass is a signed cookie that lasts 10 minutes
  and is renewed while someone is using the viewer, so after an OpenMRS logout the viewer keeps
  working for at most 10 minutes, and a viewer left open still lets the OpenMRS session time out.
  A `git pull` never switches a host. To switch, in this order:
  1. In `.env`, keep `VIEWER_SIGN_IN=shared` and set `VIEWER_SIGN_IN_SECRET`.
  2. Deploy `worklist-api` and `ohif` from the same build (`APP_IMAGE_TAG`). Only that
     worklist-api answers the pass check, and only that viewer renews the pass: with an older
     viewer, every image and API fetch gets 401 once the first pass lapses.
  3. Set `VIEWER_SIGN_IN=openmrs`, then run
     `$COMPOSE up -d --no-deps --force-recreate caddy worklist-api referring-role-bootstrap`
     (`$COMPOSE` as in run-book §6a). worklist-api is in the list because `/viewer-session/me`
     reports the setting, and the viewer sends a reader whose OpenMRS session ended to the sign-in
     only when it says `openmrs` (#167). It has to be `up --no-deps`, not `run`: `run` on a one-shot recreates its
     `depends_on` services, `openmrs` and `mariadb` (run-book §6). The bootstrap is a one-shot, so
     the note under the order page's Open images link that the viewer asks for its own sign-in
     only comes off when it runs again, and it shows on the order page once no order page has
     been opened for 100 s, because a running OpenMRS caches settings (or at once after
     `$COMPOSE restart openmrs`). Switching back is the same command, and the note returns,
     because it is written while the setting is empty.

  From then on worklist-api fronts the whole viewer origin, DICOMweb included: while it
  restarts, the viewer answers 502. The sign-in page shows OpenMRS's own login in a frame,
  which works because OpenMRS sends no `X-Frame-Options` today; any later hardening there has
  to use `SAMEORIGIN`, not `DENY`.
- `VIEWER_SIGN_IN_SECRET` (worklist-api, 32+ characters) — signs the viewer pass. Set it on
  every reachable host before switching to `openmrs`: unset means a random key per worklist-api
  start, so after a restart every pass is refused until the viewer renews it.
- `DEMO_PROXY_USER` / `DEMO_PROXY_PASS_HASH` — the shared viewer login, used with
  `VIEWER_SIGN_IN=shared` (the default). Rehearsal default is
  `demo` / `change-me`; generate a real hash with
  `docker run --rm caddy:2.8 caddy hash-password -p '<password>'` and pass it (single-quote it —
  bcrypt hashes contain `$`).
- `RIS_MODULE_PAGES` (worklist-api, off by default) — where an acknowledge link and "My critical
  results" open (#222). Off: the worklist-api's own two pages, under `/openmrs/ack/` and at
  `/openmrs/inbox`. `true`: it sends a browser on to the radiology module's pages, which show the
  same inside the OpenMRS header and footer. The signature of a link is still checked first, so a
  forged one is refused with no sign-in. Set it only once the host runs an o3 image that has the
  two pages, since on an older one those links end at a 404, then run
  `$COMPOSE up -d --no-deps worklist-api` (`$COMPOSE` as in run-book §6a).
- `SIGNOFF_OVERRIDE_TOKEN`, `A2A_CALLBACK_TOKEN`, `INTERNAL_API_TOKEN` — **required**; the
  overlay refuses to start on the dev defaults the base compose ships (`INTERNAL_API_TOKEN` is
  required by both `orchestrator` and `worklist-api`).

## How the services ride https in-cluster (#30's transport condition)

Every long-running service that calls fhir2 gets `FHIR2_BASE_URL=https://caddy/openmrs/ws/fhir2/R4`,
and each plaintext opt-in the base file grants it is **withdrawn** (set to empty):

| Service | What rides the route |
|---|---|
| `orchestrator` | reads, the RIS poller, and the #26 pre-sign write |
| `ehr-assistant` | chart reads |
| `impression-generation` | the signed report's text, read by id |
| `report-verification` | the signed report's text, read by id |
| `communications` | the order's requester, and the #79 chart write when its flag is on |
| `ris-sign-bridge` | the final DiagnosticReport it writes, and its OpenMRS REST calls |
| `ris-presign-bridge` | the AI drafts it reads |

The two agents in the middle and the two bridges were moved in #189. Until then they kept the
base file's plain http on a hosted stack, because they were added after the overlay was written.
`scripts/tests/test_tls_overlay_fhir2_hops.py` now fails when a service that names fhir2 in the
base file is missing here.

**Not on the route.** `referring-role-bootstrap` runs once at stack start and keeps plain http
to OpenMRS: it must not depend on caddy, because a `compose run` on it would then recreate
caddy. `worklist-api` checks an OpenMRS session over the REST API on plain http, which is not
fhir2. The bridges' and bootstraps' MariaDB connections are not fhir2 either.

**What the route covers.** TLS ends at Caddy, and Caddy calls `openmrs:8080` over plain http on
the same compose network. So the route lets the transport guards stay on with no waiver, and it
is the address a fhir2 on another host would need. It does not hide this traffic from someone
who can already read the compose network.

### Trust: one bundle, public roots and Caddy's root

The Caddyfile serves `https://caddy` alongside `https://$DEMO_DOMAIN` exactly so the in-cluster
hostname has a valid cert, as its **own site block pinned to `tls internal`**, never sharing the
public block's tls directive. `DEMO_TLS` only steers the public name: an ACME CA cannot validate
the in-cluster-only name `caddy` (rejectedIdentifier), so `caddy` stays on the internal issuer
regardless of `DEMO_TLS`.

The services trust that issuer through one env var, `SSL_CERT_FILE=/tls-trust/ca-bundle.crt`.
The `ca-bundle` one-shot writes that file (`scripts/mimic/tls_trust_bundle.py`, which is in the
bridge image): the public roots the image ships, then Caddy's root.

- **Why both.** `SSL_CERT_FILE` replaces Python's public CA bundle, it does not add to it. With
  Caddy's root alone a service verifies `https://caddy` and nothing else. On the demo host that
  made every call from `communications` to its hosted model fail, and each composed notification
  fell back to the template (found 2026-12-18, #189). `impression-generation` would have lost
  its LLM drafts the same way.
- **Why not the public certificate.** On a real domain the public name has a Let's Encrypt
  certificate, and a service could call fhir2 at `https://$DEMO_DOMAIN` with no trust setting at
  all. Three reasons it is not done: a rehearsal on `localhost` has no such certificate, so two
  setups would have to be kept and only one rehearsed; the fhir2 hop would stop when a renewal
  from outside fails; and the request would leave the compose network for the host's public
  address unless caddy also took the domain as a network alias.
- **Keys stay with Caddy.** The services mount the `tls-trust` volume, which holds certificates
  only. Until #189 they mounted all of `caddy-data`, where the private keys of the internal CA
  and of the public certificate live. Now only `caddy` and `ca-bundle` mount it, and the script
  copies nothing but CERTIFICATE blocks.

**When the one-shot runs.**

- On a full `up`, the services start after it has finished. On a first start it waits up to
  120 s for Caddy to mint its root.
- After a deploy, run `$COMPOSE up -d --no-deps ca-bundle` (`$COMPOSE` as in run-book §6a), so
  the public roots follow the new image. Never `compose run` it.
- Run it again after anything that makes Caddy mint a new root, such as a removed `caddy-data`
  volume. The services read the file on each request and need no restart.
- `$COMPOSE logs ca-bundle` ends with the count of public roots and the fingerprint of Caddy's
  root. A service started with `--no-deps` before the file exists fails every https call, the
  hosted model included, until the one-shot has run.

**Moving a host that still trusts Caddy's root alone (once).**

1. Deploy a build whose bridge image has the script: `git pull`, the new `APP_IMAGE_TAG`,
   `$COMPOSE pull $APP`.
2. `$COMPOSE up -d --no-deps ca-bundle`, then read its log line and check that it exited 0.
3. `$COMPOSE up -d --no-deps $APP`. The seven services are recreated, because their mounts and
   addresses changed.
4. From inside `communications` and `impression-generation`, fetch
   `https://caddy/openmrs/ws/fhir2/R4/metadata` and one public https address with httpx. Both
   must verify.

## Live-verified (2026-07-19, against the running dev stack)

- Merged-config port audit: the ONLY all-interfaces bindings are caddy's 80/443; every other
  published port is `127.0.0.1`.
- Edge, driven live: `/` without creds → 401; with the rehearsal login → the OHIF viewer;
  `/openmrs/ws/fhir2/R4/metadata` with fhir2 auth → 200; `/ingress/*` → routed to the
  orchestrator (narrowed to `/ingress/signoff/*` since; any other `/ingress/` path → 404);
  plain http → 308 to https.
- In-cluster, driven live: the real `Fhir2Client` in a container on the compose network, with
  `FHIR2_BASE_URL=https://caddy/...` + `SSL_CERT_FILE` and **no insecure opt-in set**, passed the
  #30 write-transport guard and fetched live Patient data through the proxy.
- The missing-secrets refusal fires: `docker compose config` errors without the two tokens.

## Checked for #189 (2026-12-19, a scratch stack on a laptop, not the demo host)

The real overlay and the pinned Caddy image, with a stand-in for OpenMRS behind Caddy:

- On empty volumes the `ca-bundle` one-shot was started before Caddy and waited. It finished one
  second after Caddy started: 113 public roots and Caddy's root.
- `report-verification`, run through the overlay: the real `Fhir2Client` read over
  `https://caddy/...` with the read waiver empty, and the same read over plain http was refused.
  Two public https addresses verified from the same container. It saw one file,
  `/tls-trust/ca-bundle.crt`, and nothing of Caddy's data.
- `ris-presign-bridge`, run through the overlay: its fhir2 and REST addresses were both on
  `https://caddy`, and its client read through them.
- The old setting, same image and network, `SSL_CERT_FILE` at Caddy's root alone: `https://caddy`
  answered, the public address failed with `CERTIFICATE_VERIFY_FAILED`, and the container could
  list the CA's `root.key`.

## Still open on #75 after this overlay (host-side or follow-up)

1. **Least-privilege fhir2 service account** (#30's remaining condition) — an OpenMRS accounts
   task; the env swap here is then one value.
2. **Radiologist OpenMRS accounts** seeded on the demo host.
3. **In-cluster Orthanc auth** — after this overlay Orthanc is loopback+cluster-only, but its
   anonymous mode is unchanged; turning `AuthenticationEnabled` on also means teaching the OHIF
   nginx hop and the ingress reader to send credentials. Follow-up, not a demo blocker.
4. **Host**: the amd64 VM, DNS for `DEMO_DOMAIN`, DUA-compliant access control (#75 item 6).

## Operational notes

- Caddy mints its CA on first start. The `ca-bundle` one-shot waits for it, and on a full `up`
  the fhir2 callers start once the bundle is written.
- `SIGNOFF_OVERRIDE_URL` becomes `https://$DEMO_DOMAIN/ingress/signoff/{workflowId}/override`;
  the proxy strips `/ingress`, so the orchestrator serves the same paths it always did.
- Never `docker compose down` the o3 stack (see docs/o3-dev-stack.md); the overlay changes no
  stateful service. It adds two volumes that can be rebuilt: Caddy's, and `tls-trust`.
