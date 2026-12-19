"""Write the CA bundle that the hosted overlay's services verify https with (#189).

Under `docker-compose.tls.yml` the fhir2 hop rides `https://caddy`, a name only Caddy's own CA
certifies. The services used to trust that CA through `SSL_CERT_FILE` pointed at its root alone.
`SSL_CERT_FILE` REPLACES the public CA bundle, it does not add to it, so those services verified
`https://caddy` and nothing else: a call to a hosted model failed, and the notification composer
fell back to its template without anyone seeing an error.

This one-shot writes one file that holds both: the public roots this image ships (certifi, the
bundle httpx uses when nothing is set) and Caddy's root. Every service points `SSL_CERT_FILE` at
that file.

It is also the only container besides Caddy that mounts Caddy's data volume, where the private
keys of the CA and of the public certificate live. The services mount the volume this writes to,
and only CERTIFICATE blocks are ever copied into it.

    python3 tls_trust_bundle.py

Environment (all optional):
  CADDY_ROOT_CERT            Caddy's root, default /caddy-data/caddy/pki/authorities/local/root.crt
  TRUST_BUNDLE_OUT           the file to write, default /tls-trust/ca-bundle.crt
  TRUST_BUNDLE_WAIT_SECONDS  how long to wait for the root on a first start, default 120
"""
from __future__ import annotations

import hashlib
import os
import re
import ssl
import sys
import time
from pathlib import Path

CADDY_ROOT_CERT = "/caddy-data/caddy/pki/authorities/local/root.crt"
TRUST_BUNDLE_OUT = "/tls-trust/ca-bundle.crt"
WAIT_SECONDS = 120.0

_CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)
_MARKER = "# Caddy's internal CA root, for the in-cluster name https://caddy (#189)"


def certificates(pem: str) -> list[str]:
    """The CERTIFICATE blocks of a PEM text and nothing else, so a key can never be copied."""
    return _CERTIFICATE.findall(pem)


def read_root(path: str, wait_seconds: float, sleep=time.sleep, clock=time.monotonic) -> list[str]:
    """Caddy's root certificate. Caddy mints it on its first start, so a first boot waits for it."""
    deadline = clock() + wait_seconds
    while True:
        try:
            found = certificates(Path(path).read_text())
        except FileNotFoundError:
            found = []
        except PermissionError:
            raise SystemExit(f"tls-trust: cannot read {path}. Caddy keeps its root at mode 600, "
                             "so this one-shot has to run as root.") from None
        if found:
            return found
        if clock() >= deadline:
            raise SystemExit(f"tls-trust: no certificate at {path} after {wait_seconds:g} s. "
                             "Caddy writes it on its first start: is caddy up?")
        sleep(1.0)


def combine(public_pem: str, root_certs: list[str]) -> str:
    """The public roots first, as shipped, then Caddy's root under a marker line."""
    return public_pem.rstrip("\n") + "\n\n" + _MARKER + "\n" + "\n".join(root_certs) + "\n"


def _ca_count(cafile: str) -> int:
    """How many CA certificates Python's ssl loads from a file. Raises if it cannot read it."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=cafile)
    return len(ctx.get_ca_certs())


def write_bundle(public_bundle: str, root_certs: list[str], out: str) -> tuple[int, bool]:
    """Write the bundle next to `out` and move it into place, so a reader never sees half a file.

    Before the move the new file is loaded the way a service will load it. It must hold every
    public root and at least one more CA certificate, or the old file stays and this fails.
    Returns the number of public roots and whether the file changed.
    """
    target = Path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = combine(Path(public_bundle).read_text(), root_certs)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text)
    try:
        public = _ca_count(public_bundle)
        added = _ca_count(str(tmp)) - public
        if public < 1 or added < 1:
            raise SystemExit(f"tls-trust: refusing to write {out}: {public} public roots and "
                             f"{added} added. The root file must hold a CA certificate.")
        changed = not target.exists() or target.read_text() != text
        os.chmod(tmp, 0o644)        # the services may not run as root
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return public, changed


def fingerprint(cert_pem: str) -> str:
    """SHA-256 of the certificate, the value `openssl x509 -fingerprint -sha256` prints."""
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_pem)).hexdigest()


def main() -> int:
    import certifi  # with httpx in every app image; the bundle httpx uses when nothing is set

    root_path = os.environ.get("CADDY_ROOT_CERT") or CADDY_ROOT_CERT
    out = os.environ.get("TRUST_BUNDLE_OUT") or TRUST_BUNDLE_OUT
    wait = float(os.environ.get("TRUST_BUNDLE_WAIT_SECONDS") or WAIT_SECONDS)

    root_certs = read_root(root_path, wait)
    public, changed = write_bundle(certifi.where(), root_certs, out)
    print(f"tls-trust: {out} {'written' if changed else 'unchanged'}: {public} public roots and "
          f"Caddy's root, sha256 {fingerprint(root_certs[0])[:16]}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
