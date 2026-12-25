"""Create local keys once. Never embed a bearer token in the APK."""
import argparse
import ipaddress
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

PRIVATE = Path(__file__).resolve().parent / "private"
NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def validate_address(value):
    ip = ipaddress.IPv4Address(value)
    if value != "127.0.0.1" and not any(ip in network for network in NETWORKS):
        raise ValueError("Use loopback or this server's private IPv4 address")
    return ip


def initialize(directory, address):
    ip = validate_address(address)
    directory.mkdir(mode=0o700, exist_ok=False)
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Local R1")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    files = {
        "gateway.key": key.private_bytes(serialization.Encoding.PEM,
                                        serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()),
        "gateway.pem": cert.public_bytes(serialization.Encoding.PEM),
        "host.txt": f"{ip}:8443".encode(),
        "admin": secrets.token_hex(32).encode(),
        "pair": secrets.token_hex(32).encode(),
        "asr": secrets.token_hex(32).encode(),
    }
    for name, data in files.items():
        with os.fdopen(os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(data)
    print(f"Ready: https://{ip}:8443/console")
    print("Certificate SHA-256:", cert.fingerprint(hashes.SHA256()).hex(":"))
    print("Read private/admin locally to log in. Keep private/ outside version control.")


def init_asr_token(directory):
    """Safely generate an independent 64-hex private/asr token on an existing installation."""
    if not directory.is_dir():
        raise FileNotFoundError("private/ does not exist; run python setup_r1.py first")
    existing = set()
    for key_name in ("admin", "pair"):
        key_path = directory / key_name
        if key_path.is_file():
            existing.add(key_path.read_text().strip())
    token = secrets.token_hex(32)
    while token in existing:
        token = secrets.token_hex(32)
    with os.fdopen(os.open(directory / "asr", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(token.encode())
    print("Created private/asr for the optional desktop GPU ASR bridge. Keep private/ outside version control.")
    return token


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", default="127.0.0.1", help="Use this server's private IPv4 for a real R1")
    parser.add_argument(
        "--init-asr",
        action="store_true",
        help="Generate only private/asr on an existing installation without touching other keys",
    )
    args = parser.parse_args()
    try:
        if args.init_asr:
            init_asr_token(PRIVATE)
        else:
            initialize(PRIVATE, args.bind)
    except FileNotFoundError as exc:
        parser.error(str(exc))
    except FileExistsError:
        if args.init_asr:
            parser.error("private/asr already exists; refusing to overwrite desktop ASR token")
        parser.error("private/ already exists; refusing to overwrite pairing or signing keys")
