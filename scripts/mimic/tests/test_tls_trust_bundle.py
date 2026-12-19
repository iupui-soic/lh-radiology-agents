"""The trust bundle of the hosted overlay (#189).

`SSL_CERT_FILE` replaces the public CA bundle. Pointed at Caddy's root alone it made every public
https call of a service fail, which is how the notification composer came to fall back to its
template on the demo host. These tests pin the three things the bundle has to do:

  - it verifies a server that Caddy's CA signed, and the public roots are all still in it,
  - nothing but certificates is ever copied out of Caddy's data volume,
  - a bad or missing root never replaces a good bundle.

The handshake test makes its own CA and server certificate with the `openssl` command, so no
private key lives in the repository. The certificate below is a root made for these tests; its
key was thrown away.
"""
import http.server
import os
import pathlib
import shutil
import ssl
import subprocess
import sys
import threading

import certifi
import httpx
import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import tls_trust_bundle as trust  # noqa: E402

FIXTURE_ROOT = """-----BEGIN CERTIFICATE-----
MIIBnzCCAUSgAwIBAgIUP+KQP/0NNQCn3a+3zPzp5pONuHowCgYIKoZIzj0EAwIw
LDEqMCgGA1UEAwwhVGVzdCBmaXh0dXJlIHJvb3QgLSBub3QgYSByZWFsIENBMCAX
DTI2MTIxOTE0NDc0NVoYDzIwNTYxMjExMTQ0NzQ1WjAsMSowKAYDVQQDDCFUZXN0
IGZpeHR1cmUgcm9vdCAtIG5vdCBhIHJlYWwgQ0EwWTATBgcqhkjOPQIBBggqhkjO
PQMBBwNCAARCbSaS3Pw+bqSwcvduoV5ystvoF0/74qO/0phScH2fU7/t3pOC0RU4
nRqVDKsiw2M2hSVPG3mylOsBb5UHky9jo0IwQDAdBgNVHQ4EFgQU00kCZcLvZ9Vi
PaPBeUx5b3FqipEwDwYDVR0TAQH/BAUwAwEB/zAOBgNVHQ8BAf8EBAMCAQYwCgYI
KoZIzj0EAwIDSQAwRgIhAOxUQQjfOAVqQ9o4tJCc8/WXQallWBDFv/SBBoB4PxIq
AiEAxtLteZkd9fBf2fV8VVKXN/4zmEfOCewnYsf5XwS3LYw=
-----END CERTIFICATE-----
"""

# What a key looks like in Caddy's data volume, next to the certificate. Not a real key.
_KEY_BLOCK = "-----BEGIN EC PRIVATE KEY-----\nbm90IGEga2V5\n-----END EC PRIVATE KEY-----\n"


def _subjects(cafile) -> set:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=str(cafile))
    return {(str(c["subject"]), c["serialNumber"]) for c in ctx.get_ca_certs()}


# --- what is in the bundle ------------------------------------------------------------------

def test_the_bundle_keeps_every_public_root_and_adds_the_internal_one(tmp_path):
    out = tmp_path / "trust" / "ca-bundle.crt"
    public, changed = trust.write_bundle(certifi.where(), [FIXTURE_ROOT.strip()], str(out))

    before, after = _subjects(certifi.where()), _subjects(out)
    assert changed and public == len(before) > 50
    assert before < after and len(after) == len(before) + 1


def test_the_root_alone_is_the_defect_this_replaces(tmp_path):
    """The old setting, kept as a test so that nobody goes back to it: one certificate, and not
    one public root."""
    alone = tmp_path / "root.crt"
    alone.write_text(FIXTURE_ROOT)
    assert len(_subjects(alone)) == 1
    assert not _subjects(alone) & _subjects(certifi.where())


def test_a_service_that_does_not_run_as_root_can_read_it(tmp_path):
    out = tmp_path / "ca-bundle.crt"
    trust.write_bundle(certifi.where(), [FIXTURE_ROOT.strip()], str(out))
    assert out.stat().st_mode & 0o777 == 0o644
    assert not list(tmp_path.glob("*.tmp"))


def test_a_second_run_with_the_same_root_changes_nothing(tmp_path):
    out = tmp_path / "ca-bundle.crt"
    trust.write_bundle(certifi.where(), [FIXTURE_ROOT.strip()], str(out))
    first = out.read_text()
    _, changed = trust.write_bundle(certifi.where(), [FIXTURE_ROOT.strip()], str(out))
    assert not changed and out.read_text() == first
    assert first.count(FIXTURE_ROOT.strip()) == 1      # built from the public bundle each time


# --- only certificates leave Caddy's volume -----------------------------------------------------

def test_a_key_beside_the_certificate_is_never_copied(tmp_path):
    root = tmp_path / "root.crt"
    root.write_text(_KEY_BLOCK + FIXTURE_ROOT + _KEY_BLOCK)
    certs = trust.read_root(str(root), 0)
    out = tmp_path / "ca-bundle.crt"
    trust.write_bundle(certifi.where(), certs, str(out))

    assert certs == [FIXTURE_ROOT.strip()]
    assert "PRIVATE KEY" not in out.read_text()


def test_a_file_that_holds_only_a_key_is_not_a_root(tmp_path):
    root = tmp_path / "root.key"
    root.write_text(_KEY_BLOCK)
    with pytest.raises(SystemExit, match="no certificate"):
        trust.read_root(str(root), 0)


# --- a bad or missing root ---------------------------------------------------------------------

def test_a_first_start_waits_for_caddy_to_mint_its_root(tmp_path):
    root = tmp_path / "root.crt"
    naps = []

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            root.write_text(FIXTURE_ROOT)

    assert trust.read_root(str(root), 30, sleep=nap) == [FIXTURE_ROOT.strip()]
    assert len(naps) == 3


def test_a_root_that_never_appears_fails_and_says_where_it_looked(tmp_path):
    ticks = iter(range(100))
    with pytest.raises(SystemExit) as stop:
        trust.read_root(str(tmp_path / "root.crt"), 5, sleep=lambda s: None,
                        clock=lambda: float(next(ticks)))
    assert "root.crt" in str(stop.value) and "is caddy up" in str(stop.value)


def test_a_root_this_container_may_not_read_says_to_run_as_root(tmp_path, monkeypatch):
    def refuse(self, *a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(pathlib.Path, "read_text", refuse)
    with pytest.raises(SystemExit, match="run as root"):
        trust.read_root(str(tmp_path / "root.crt"), 0)


def test_a_broken_root_never_replaces_a_good_bundle(tmp_path):
    out = tmp_path / "ca-bundle.crt"
    trust.write_bundle(certifi.where(), [FIXTURE_ROOT.strip()], str(out))
    good = out.read_text()

    broken = "-----BEGIN CERTIFICATE-----\nbm90IGEgY2VydGlmaWNhdGU=\n-----END CERTIFICATE-----"
    with pytest.raises((SystemExit, ssl.SSLError)):
        trust.write_bundle(certifi.where(), [broken], str(out))

    assert out.read_text() == good
    assert not list(tmp_path.glob("*.tmp"))


def test_main_reads_its_paths_from_the_environment(tmp_path, monkeypatch, capsys):
    root = tmp_path / "root.crt"
    root.write_text(FIXTURE_ROOT)
    out = tmp_path / "shared" / "ca-bundle.crt"
    monkeypatch.setenv("CADDY_ROOT_CERT", str(root))
    monkeypatch.setenv("TRUST_BUNDLE_OUT", str(out))
    monkeypatch.setenv("TRUST_BUNDLE_WAIT_SECONDS", "0")

    assert trust.main() == 0
    said = capsys.readouterr().out
    assert "written" in said and "public roots" in said
    assert trust.fingerprint(FIXTURE_ROOT)[:16] in said
    assert _subjects(out) > _subjects(certifi.where())


# --- the handshake, with a CA and a server made for the test ------------------------------------

def _openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def internal_site(tmp_path):
    """A CA standing in for Caddy's, and an https server on 127.0.0.1 with a certificate from it."""
    if not shutil.which("openssl"):
        pytest.skip("the openssl command is not installed")
    d = tmp_path / "pki"
    d.mkdir()
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    _openssl("req", "-x509", *ec, "-keyout", "root.key", "-out", "root.crt", "-days", "2",
             "-subj", "/CN=Stand-in for Caddy's local authority",
             "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign", cwd=d)
    _openssl("req", *ec, "-keyout", "site.key", "-out", "site.csr", "-subj", "/CN=caddy", cwd=d)
    # The key identifiers are not decoration: Python 3.13 and later verify strictly, and refuse
    # a certificate without them.
    (d / "site.ext").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\n"
                                "basicConstraints=CA:FALSE\n"
                                "keyUsage=critical,digitalSignature\n"
                                "extendedKeyUsage=serverAuth\n"
                                "subjectKeyIdentifier=hash\n"
                                "authorityKeyIdentifier=keyid,issuer\n")
    _openssl("x509", "-req", "-in", "site.csr", "-CA", "root.crt", "-CAkey", "root.key",
             "-CAcreateserial", "-out", "site.crt", "-days", "2", "-extfile", "site.ext", cwd=d)

    class Metadata(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Metadata)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(d / "site.crt"), str(d / "site.key"))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"https://localhost:{server.server_address[1]}/openmrs/ws/fhir2/R4/metadata", d
    finally:
        server.shutdown()
        server.server_close()


def test_httpx_reaches_the_internal_site_with_the_bundle_and_not_without(
        internal_site, tmp_path, monkeypatch):
    """The clients in the services are plain `httpx.AsyncClient(...)` calls with no `verify`, so
    the environment variable is all that tells them what to trust. This is that call."""
    url, pki = internal_site
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        httpx.get(url, timeout=10)

    monkeypatch.setenv("CADDY_ROOT_CERT", str(pki / "root.crt"))
    monkeypatch.setenv("TRUST_BUNDLE_OUT", str(tmp_path / "ca-bundle.crt"))
    assert trust.main() == 0
    monkeypatch.setenv("SSL_CERT_FILE", os.environ["TRUST_BUNDLE_OUT"])

    assert httpx.get(url, timeout=10).text == "ok"
    assert _subjects(os.environ["TRUST_BUNDLE_OUT"]) > _subjects(certifi.where())
