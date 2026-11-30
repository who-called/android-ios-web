#!/usr/bin/env python3
"""App Store signing for CI, driven by the App Store Connect API (no Mac needed).

From two secrets — an App Store Connect API key and the RSA private key of our
"Apple Distribution" certificate — this script:
  1. finds the Apple Distribution certificate whose public key matches ours,
     or CREATES it (CSR built here from the key) on first run;
  2. writes a PKCS#12 (key + cert) for the keychain;
  3. for each bundle id, reuses or (re)creates an App Store provisioning profile
     named "who-called CI <bundle id>" containing that certificate, and installs
     it where Xcode looks.

It never prints key material. Bundle ids + the App Group must already exist on
the Apple Developer portal (see ios/README.md § Release / TestFlight).

Env:  ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_P8 (PEM text), DIST_KEY_PEM (PEM text),
      P12_PASSWORD, P12_OUT (path)
Args: bundle ids
Deps: pip install pyjwt cryptography
"""
import base64
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

API = "https://api.appstoreconnect.apple.com/v1"
PROFILE_PREFIX = "who-called CI "


def env(name: str) -> str:
    v = os.environ.get(name, "")
    if not v.strip():
        sys.exit(f"[signing] missing env {name}")
    return v


def token() -> str:
    now = int(time.time())
    return jwt.encode(
        {"iss": env("ASC_ISSUER_ID"), "iat": now, "exp": now + 900, "aud": "appstoreconnect-v1"},
        env("ASC_KEY_P8"),
        algorithm="ES256",
        headers={"kid": env("ASC_KEY_ID"), "typ": "JWT"},
    )


def call(method: str, path: str, body=None, query=None):
    url = f"{API}{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token()}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:800]
        sys.exit(f"[signing] {method} {path} → HTTP {e.code}: {detail}")


def same_key(cert_der: bytes, pub) -> bool:
    c = x509.load_der_x509_certificate(cert_der)
    return c.public_key().public_numbers() == pub.public_numbers()


def find_or_create_certificate(key):
    pub = key.public_key()
    res = call("GET", "/certificates", query={
        "filter[certificateType]": "DISTRIBUTION,IOS_DISTRIBUTION", "limit": "200"})
    for c in res.get("data", []):
        content = c["attributes"].get("certificateContent")
        if content and same_key(base64.b64decode(content), pub):
            print(f"[signing] using existing distribution certificate {c['id']} "
                  f"(expires {c['attributes'].get('expirationDate')})")
            return c["id"], base64.b64decode(content)
    print("[signing] no certificate for our key yet → creating an Apple Distribution certificate")
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "who-called CI")]))
           .sign(key, hashes.SHA256()))
    created = call("POST", "/certificates", body={"data": {
        "type": "certificates",
        "attributes": {"certificateType": "DISTRIBUTION",
                       "csrContent": csr.public_bytes(serialization.Encoding.PEM).decode()},
    }})["data"]
    return created["id"], base64.b64decode(created["attributes"]["certificateContent"])


def write_p12(key, cert_der: bytes, out: str, password: str):
    cert = x509.load_der_x509_certificate(cert_der)
    # Legacy PBE (3DES + SHA1 MAC): what macOS `security import` reliably accepts.
    enc = (serialization.PrivateFormat.PKCS12.encryption_builder()
           .kdf_rounds(50000)
           .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC)
           .hmac_hash(hashes.SHA1())
           .build(password.encode()))
    blob = pkcs12.serialize_key_and_certificates(b"who-called CI", key, cert, None, enc)
    pathlib.Path(out).write_bytes(blob)
    os.chmod(out, 0o600)


def bundle_id_resource(identifier: str) -> str:
    res = call("GET", "/bundleIds", query={"filter[identifier]": identifier, "limit": "200"})
    for b in res.get("data", []):
        if b["attributes"]["identifier"] == identifier:
            return b["id"]
    sys.exit(f"[signing] bundle id {identifier} is not registered on the Apple Developer portal "
             f"(Certificates, Identifiers & Profiles → Identifiers) — see ios/README.md")


def install_profile(identifier: str, cert_id: str) -> str:
    name = PROFILE_PREFIX + identifier
    bid = bundle_id_resource(identifier)
    res = call("GET", "/profiles", query={
        "filter[name]": name, "filter[profileType]": "IOS_APP_STORE",
        "include": "certificates", "limit": "50"})
    chosen = None
    for p in res.get("data", []):
        certs = [c["id"] for c in p.get("relationships", {}).get("certificates", {}).get("data", []) or []]
        if p["attributes"]["name"] == name and p["attributes"]["profileState"] == "ACTIVE" and cert_id in certs:
            chosen = p
        else:  # stale (expired / other cert / invalidated after a capability change)
            call("DELETE", f"/profiles/{p['id']}")
    if chosen is None:
        print(f"[signing] creating App Store profile '{name}'")
        chosen = call("POST", "/profiles", body={"data": {
            "type": "profiles",
            "attributes": {"name": name, "profileType": "IOS_APP_STORE"},
            "relationships": {
                "bundleId": {"data": {"type": "bundleIds", "id": bid}},
                "certificates": {"data": [{"type": "certificates", "id": cert_id}]},
            },
        }})["data"]
    else:
        print(f"[signing] reusing App Store profile '{name}'")
    content = base64.b64decode(chosen["attributes"]["profileContent"])
    uuid = chosen["attributes"]["uuid"]
    home = pathlib.Path.home()
    # Xcode ≤15 and Xcode 16+ look in different folders — install in both.
    for d in (home / "Library/MobileDevice/Provisioning Profiles",
              home / "Library/Developer/Xcode/UserData/Provisioning Profiles"):
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{uuid}.mobileprovision").write_bytes(content)
    return name


def main() -> int:
    ids = sys.argv[1:]
    if not ids:
        sys.exit("usage: asc_signing.py <bundle id>...")
    key = serialization.load_pem_private_key(env("DIST_KEY_PEM").encode(), password=None)
    cert_id, cert_der = find_or_create_certificate(key)
    write_p12(key, cert_der, env("P12_OUT"), env("P12_PASSWORD"))
    for i in ids:
        install_profile(i, cert_id)
    print(f"[signing] ready: 1 certificate, {len(ids)} profile(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
