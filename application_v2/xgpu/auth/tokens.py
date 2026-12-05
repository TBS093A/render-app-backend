"""Bearer secrets are stored only as hashes.

Both user session tokens and server (agent) tokens are long random or signed strings, so a fast
SHA-256 digest is enough: there is nothing to brute-force, and lookups stay a single indexed
equality on the hash.
"""

import hashlib
import secrets


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_secret() -> str:
    return secrets.token_urlsafe(32)
