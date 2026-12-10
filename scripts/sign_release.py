"""Offline release signing. Never distribute the private key with the bot."""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from release_update import https_url, signed_payload, version_tuple
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, PublicFormat, NoEncryption


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    gen = subs.add_parser("keygen")
    gen.add_argument("key", type=Path)
    sign = subs.add_parser("sign")
    sign.add_argument("key", type=Path)
    sign.add_argument("version")
    sign.add_argument("archive", type=Path)
    sign.add_argument("url")
    sign.add_argument("manifest", type=Path)
    a = parser.parse_args()
    if a.cmd == "keygen":
        key = Ed25519PrivateKey.generate()
        raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        fd = os.open(a.key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(raw.hex().encode())
        print("UPDATE_PUBLIC_KEY=" + key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex())
    else:
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(a.key.read_text().strip()))
        version_tuple(a.version)
        manifest = {"version": a.version, "url": https_url(a.url),
                    "sha256": hashlib.sha256(a.archive.read_bytes()).hexdigest()}
        manifest["signature"] = base64.b64encode(key.sign(signed_payload(manifest))).decode()
        a.manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
