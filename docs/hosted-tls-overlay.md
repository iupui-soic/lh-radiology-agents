# Hosted-showcase TLS overlay (#75, repo half)

One command turns the dev stack into the hosted posture:

```bash
SIGNOFF_OVERRIDE_TOKEN=<real> A2A_CALLBACK_TOKEN=<real> \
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
- `SIGNOFF_OVERRIDE_TOKEN`, `A2A_CALLBACK_TOKEN` — **required**; the overlay refuses to start on
  the dev defaults the base compose ships.

## How the agents ride https in-cluster (#30's transport condition)

The orchestrator (reads, the RIS poller, and the #26 pre-sign write), communications, and the
EHR assistant get `FHIR2_BASE_URL=https://caddy/openmrs/ws/fhir2/R4` and their plaintext opt-ins
**withdrawn** (set to empty). Trust for Caddy's internal CA is one env var: `SSL_CERT_FILE`
pointed at the CA root on the shared `caddy-data` volume — Python's `ssl` honours it, no image
change. The Caddyfile serves `https://caddy` alongside `https://$DEMO_DOMAIN` exactly so the
in-cluster hostname has a valid cert — as its **own site block pinned to `tls internal`**, never
sharing the public block's tls directive. `DEMO_TLS` only steers the public name: an ACME CA
cannot validate the in-cluster-only name `caddy` (rejectedIdentifier), and `SSL_CERT_FILE`
trusts the internal CA anyway, so `caddy` stays on the internal issuer regardless of `DEMO_TLS`.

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

## Still open on #75 after this overlay (host-side or follow-up)

1. **Least-privilege fhir2 service account** (#30's remaining condition) — an OpenMRS accounts
   task; the env swap here is then one value.
2. **Radiologist OpenMRS accounts** seeded on the demo host.
3. **In-cluster Orthanc auth** — after this overlay Orthanc is loopback+cluster-only, but its
   anonymous mode is unchanged; turning `AuthenticationEnabled` on also means teaching the OHIF
   nginx hop and the ingress reader to send credentials. Follow-up, not a demo blocker.
4. **Host**: the amd64 VM, DNS for `DEMO_DOMAIN`, DUA-compliant access control (#75 item 6).

## Operational notes

- Caddy mints its CA on first start; agents that race it log a transient cert error and their
  pollers retry — self-heals within seconds.
- `SIGNOFF_OVERRIDE_URL` becomes `https://$DEMO_DOMAIN/ingress/signoff/{workflowId}/override`;
  the proxy strips `/ingress`, so the orchestrator serves the same paths it always did.
- Never `docker compose down` the o3 stack (see docs/o3-dev-stack.md); the overlay changes no
  stateful service and adds none.
