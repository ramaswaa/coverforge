"""Local helper: a throwaway signing key and tokens for the made-up people in the demo."""

import time
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

KEYS = Path(__file__).resolve().parents[1] / ".dev-keys"


def key():
    private = KEYS / "dev.pem"
    if not private.exists():
        KEYS.mkdir(exist_ok=True)
        k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private.touch(mode=0o600)
        private.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
        (KEYS / "dev.pub").write_bytes(k.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    return private.read_bytes()


def headers(sub: str, tenant: str, *roles: str) -> dict[str, str]:
    now = int(time.time())
    claims = {"sub": sub, "tenant": tenant, "roles": roles, "iss": "coverforge-dev", "aud": "coverforge",
              "iat": now, "exp": now + 3600}
    return {"Authorization": "Bearer " + jwt.encode(claims, key(), algorithm="RS256")}


if __name__ == "__main__":
    key()
    print("dev key ready in", KEYS)
