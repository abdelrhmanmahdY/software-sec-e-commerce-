
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction

ENCRYPTED_SECRET_PREFIX = "enc:"
RECOVERY_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RECOVERY_CODE_COUNT = 8


def _get_fernet() -> Fernet:
    """Derive a dedicated Fernet key for encrypting TOTP secrets at rest."""
    configured = getattr(settings, "TOTP_ENCRYPTION_KEY", "") or ""
    material = configured or str(settings.SECRET_KEY)
    derived = hmac.new(
        b"secureshop-totp-secret-encryption-v1",
        material.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt_totp_secret(plain_secret: str) -> str:
    """Encrypt a Base32 TOTP secret before persisting it to the database."""
    if not plain_secret:
        return ""
    if plain_secret.startswith(ENCRYPTED_SECRET_PREFIX):
        return plain_secret
    token = _get_fernet().encrypt(plain_secret.encode("ascii")).decode("ascii")
    return f"{ENCRYPTED_SECRET_PREFIX}{token}"


def decrypt_totp_secret(stored_secret: str) -> str:
    """Decrypt an encrypted TOTP secret; transparently reads legacy plaintext Base32."""
    if not stored_secret:
        return ""
    if not stored_secret.startswith(ENCRYPTED_SECRET_PREFIX):
        return stored_secret
    token = stored_secret[len(ENCRYPTED_SECRET_PREFIX):].encode("ascii")
    try:
        return _get_fernet().decrypt(token).decode("ascii")
    except InvalidToken:
        return ""


def generate_totp_secret(num_bytes: int = 20) -> str:
    """Generate a random 160-bit Base32-encoded TOTP secret (RFC 6238)."""
    return base64.b32encode(
        secrets.token_bytes(num_bytes)
    ).decode("ascii").rstrip("=")


def _normalize_b32(secret: str) -> bytes:
    cleaned = secret.strip().replace(" ", "").upper()
    pad = (-len(cleaned)) % 8
    return base64.b32decode(
        cleaned + ("=" * pad),
        casefold=True,
    )


def get_totp_code(
    secret: str,
    for_time: int | None = None,
    step: int = 30,
    digits: int = 6,
) -> str:
    """Compute a 6-digit RFC 6238 TOTP code using HMAC-SHA1."""
    if step <= 0 or digits <= 0:
        raise ValueError("step and digits must be positive")

    plain = decrypt_totp_secret(secret)
    if not plain:
        raise ValueError("TOTP secret is empty or cannot be decrypted")

    key = _normalize_b32(plain)

    counter = int(
        (for_time if for_time is not None else time.time()) // step
    )

    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()

    offset = digest[-1] & 0x0F

    code_int = (
        struct.unpack(">I", digest[offset:offset + 4])[0]
        & 0x7FFFFFFF
    ) % (10 ** digits)

    return str(code_int).zfill(digits)


def get_matching_totp_counter(
    secret: str,
    code: str,
    window: int = 1,
    step: int = 30,
    for_time: int | None = None,
):
    """Return the highest matching TOTP counter using constant-iteration scanning."""
    if not secret or not code or step <= 0 or window < 0:
        return None

    cleaned = str(code).strip().replace(" ", "")

    if not cleaned.isdigit() or len(cleaned) != 6:
        return None

    plain = decrypt_totp_secret(secret)
    if not plain:
        return None

    now_ts = int(for_time if for_time is not None else time.time())
    current_counter = int(now_ts // step)

    matched_counter = None
    for offset in range(-window, window + 1):
        counter = current_counter + offset
        expected = get_totp_code(
            plain,
            for_time=counter * step,
            step=step,
        )
        if hmac.compare_digest(expected, cleaned):
            # Prefer the highest valid counter while scanning the full window.
            matched_counter = counter

    return matched_counter


def verify_totp_code(
    secret: str,
    code: str,
    window: int = 1,
    step: int = 30,
) -> bool:
    """Verify a 6-digit TOTP code without consuming it."""
    return get_matching_totp_counter(secret, code, window=window, step=step) is not None


def consume_totp_code(
    profile,
    code: str,
    window: int = 1,
    step: int = 30,
    require_enabled: bool = True,
) -> bool:
    """
    Validate and atomically consume a TOTP counter.
    Prevents reuse (replay) of previously accepted TOTP codes and
    transparently upgrades legacy plaintext secrets to encrypted storage.
    """
    with transaction.atomic():
        locked_profile = (
            profile.__class__.objects
            .select_for_update()
            .get(pk=profile.pk)
        )

        if require_enabled and not locked_profile.totp_enabled:
            return False

        if not locked_profile.totp_secret:
            return False

        plain_secret = decrypt_totp_secret(locked_profile.totp_secret)
        if not plain_secret:
            return False

        counter = get_matching_totp_counter(
            plain_secret,
            code,
            window=window,
            step=step,
        )

        if counter is None:
            return False

        last_counter = locked_profile.last_totp_counter
        if last_counter is not None and counter <= last_counter:
            return False

        update_fields = ["last_totp_counter"]
        locked_profile.last_totp_counter = counter

        # Opportunistically encrypt legacy plaintext secrets on successful use.
        if not locked_profile.totp_secret.startswith(ENCRYPTED_SECRET_PREFIX):
            locked_profile.totp_secret = encrypt_totp_secret(plain_secret)
            update_fields.append("totp_secret")

        locked_profile.save(update_fields=update_fields)

    profile.last_totp_counter = counter
    if "totp_secret" in update_fields:
        profile.totp_secret = locked_profile.totp_secret

    return True


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Generate single-use human-readable recovery codes (e.g., ABCD-EFGH)."""
    codes = []
    for _ in range(count):
        part1 = "".join(secrets.choice(RECOVERY_CODE_ALPHABET) for _ in range(4))
        part2 = "".join(secrets.choice(RECOVERY_CODE_ALPHABET) for _ in range(4))
        codes.append(f"{part1}-{part2}")
    return codes


def normalize_recovery_code(raw_code: str) -> str:
    return "".join(ch for ch in str(raw_code or "").upper() if ch.isalnum())


def hash_recovery_codes(codes: list[str]) -> list[str]:
    """Hash recovery codes with Django's salted password hasher before storage."""
    return [make_password(normalize_recovery_code(code)) for code in codes]


def consume_recovery_code(profile, raw_code: str) -> bool:
    """Atomically verify and burn a single-use recovery code."""
    normalized = normalize_recovery_code(raw_code)
    if len(normalized) < 8:
        return False

    with transaction.atomic():
        locked_profile = (
            profile.__class__.objects
            .select_for_update()
            .get(pk=profile.pk)
        )
        if not locked_profile.totp_enabled:
            return False

        stored_hashes = list(locked_profile.recovery_codes or [])
        if not stored_hashes:
            return False

        matched_index = None
        for idx, encoded in enumerate(stored_hashes):
            if check_password(normalized, encoded) and matched_index is None:
                matched_index = idx

        if matched_index is None:
            return False

        remaining = stored_hashes[:matched_index] + stored_hashes[matched_index + 1:]
        locked_profile.recovery_codes = remaining
        locked_profile.save(update_fields=["recovery_codes"])

    profile.recovery_codes = remaining
    return True


def get_otpauth_uri(
    username: str,
    secret: str,
    issuer: str = "SecureShop",
) -> str:
    plain = decrypt_totp_secret(secret)
    label = quote(f"{issuer}:{username}")
    return (
        f"otpauth://totp/{label}"
        f"?secret={plain}&issuer={quote(issuer)}"
        "&digits=6&period=30"
    )
