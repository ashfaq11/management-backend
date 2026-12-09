import hashlib
import hmac
import os
import secrets

# scrypt (memory-hard, in the standard library). Parameters are stored in each hash, so they can be raised later:
# a user whose stored hash is weaker than these is re-hashed the next time they sign in.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SCRYPT_MAXMEM = 128 * SCRYPT_N * SCRYPT_R * 2
LEGACY_PBKDF2_MIN = 600_000  # OWASP minimum for PBKDF2-HMAC-SHA256; older hashes (200k) are upgraded on sign-in


def _scrypt(pw: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, maxmem=max(SCRYPT_MAXMEM, 256 * n * r), dklen=32)


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${_scrypt(pw, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P).hex()}"


def verify_password(pw: str, stored: str) -> bool:
    """Checks scrypt hashes and the older `pbkdf2$iterations$salt$hash` format."""
    try:
        parts = stored.split("$")
        if parts[0] == "scrypt" and len(parts) == 6:
            _, n, r, p, salt, dk = parts
            calc = _scrypt(pw, bytes.fromhex(salt), int(n), int(r), int(p))
        elif parts[0] == "pbkdf2" and len(parts) == 4:
            _, it, salt, dk = parts
            calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        else:
            return False
        return hmac.compare_digest(calc.hex(), dk)
    except (ValueError, MemoryError):
        return False


def needs_rehash(stored: str) -> bool:
    parts = stored.split("$")
    if parts[0] == "scrypt" and len(parts) == 6:
        try:
            return (int(parts[1]), int(parts[2]), int(parts[3])) < (SCRYPT_N, SCRYPT_R, SCRYPT_P)
        except ValueError:
            return True
    return True  # pbkdf2 (any iteration count) moves to scrypt


# Verified against when the username does not exist, so "unknown user" costs as much time as "wrong password".
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def verify_dummy(pw: str) -> None:
    verify_password(pw, _DUMMY_HASH)


def idle_minutes() -> int:
    """A session unused for this long is signed out (MANAGEMENT_SESSION_IDLE_MINUTES, default 120)."""
    try:
        return max(5, int(os.environ.get("MANAGEMENT_SESSION_IDLE_MINUTES", "120")))
    except ValueError:
        return 120


def new_token() -> str:
    return secrets.token_urlsafe(32)


def fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
