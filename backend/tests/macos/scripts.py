"""Scripts and certificates exactly as the panel makes them, for a live run on a Mac.

  scripts.py roots <dir>                    full.pem, apple.pem (what Apple devices get), root.key
  scripts.py leaf <dir> <name>              <name>.pem and <name>.key signed by that root
  scripts.py public <dir> <name>            the same from a root the panel has nothing to do with
  scripts.py join <file> <url> <name> <key> [--reauth] [--ca apple.pem]
  scripts.py ca <file> <dir>                what /ca/install.sh serves
"""

import argparse
import datetime
import pathlib

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from app import ca, enroll
from app.config import Settings


def leaf(folder: pathlib.Path, name: str, root_pem: str, key_pem: str) -> None:
    root = x509.load_pem_x509_certificate(root_pem.encode())
    root_key = serialization.load_pem_private_key(key_pem.encode(), None)
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(root.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=90))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(root.public_key()), False)
        .sign(root_key, hashes.SHA256())
    )
    (folder / f"{name}.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (folder / f"{name}.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


p = argparse.ArgumentParser()
p.add_argument("what", choices=["roots", "leaf", "public", "join", "ca"])
p.add_argument("target", type=pathlib.Path)
p.add_argument("args", nargs="*")
p.add_argument("--reauth", action="store_true")
p.add_argument("--ca", type=pathlib.Path)
a = p.parse_args()

if a.what == "roots":
    key_pem, full = ca.build_root("NodeRoost internal CA")
    (a.target / "root.key").write_text(key_pem)
    (a.target / "full.pem").write_text(full)
    (a.target / "apple.pem").write_text(ca._apple_variant(full, key_pem))
elif a.what == "leaf":
    leaf(a.target, a.args[0], (a.target / "full.pem").read_text(), (a.target / "root.key").read_text())
elif a.what == "public":
    ca.public_tlds = lambda: []
    key_pem, root = ca.build_root("Lab public CA", 1)
    (a.target / "public.pem").write_text(root)
    leaf(a.target, a.args[0], root, key_pem)
elif a.what == "join":
    url, name, key = a.args
    a.target.write_text(enroll.build_script(
        "macos", Settings(headscale_server_url=url), key, name, force_reauth=a.reauth,
        ca_pem=a.ca.read_text() if a.ca else ""), encoding="utf-8")
else:
    full, apple = ((pathlib.Path(a.args[0]) / f).read_text() for f in ("full.pem", "apple.pem"))
    a.target.write_text(enroll.ca_install_script(
        "linux", full, "FULL-ROOT", apple, "APPLE-ROOT"), encoding="utf-8")
