import hashlib
import hmac
import secrets
from dataclasses import dataclass

API_KEY_PREFIX_TAG = "gw_live_"


@dataclass(frozen=True)
class GeneratedApiKey:
    plaintext_key: str
    key_prefix: str
    key_hash: str


def hash_api_key(plaintext_key: str, pepper: str) -> str:
    return hmac.new(
        pepper.encode("utf-8"),
        plaintext_key.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_api_key_hash(plaintext_key: str, expected_hash: str, pepper: str) -> bool:
    computed = hash_api_key(plaintext_key, pepper)
    return hmac.compare_digest(computed, expected_hash)


def generate_api_key(pepper: str) -> GeneratedApiKey:
    raw_secret = secrets.token_urlsafe(32)
    plaintext_key = f"{API_KEY_PREFIX_TAG}{raw_secret}"
    key_prefix = plaintext_key[:16]
    key_hash = hash_api_key(plaintext_key, pepper)
    return GeneratedApiKey(
        plaintext_key=plaintext_key,
        key_prefix=key_prefix,
        key_hash=key_hash,
    )