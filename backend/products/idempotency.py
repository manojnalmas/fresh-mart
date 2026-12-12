import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Mapping
from enum import Enum
from types import MappingProxyType

from django.core.exceptions import ImproperlyConfigured, PermissionDenied


class IdempotencyInputError(ValueError):
    """Raised when an idempotency input is invalid."""


class UnsupportedFingerprintVersionError(IdempotencyInputError):
    """Raised when no preserved canonicalizer exists for a fingerprint version."""


class SystemOperation(str, Enum):
    """Trusted SYSTEM operations; none have been approved yet."""


CURRENT_FINGERPRINT_VERSION = 2
_MAX_IDEMPOTENCY_TOKEN_BYTES = 128
_MAX_PRINCIPAL_KEY_LENGTH = 160


def validate_idempotency_token(token: object) -> bytes:
    """Validate a printable, case-sensitive ASCII token and encode it."""
    if not isinstance(token, str):
        raise IdempotencyInputError("The idempotency token must be a string.")

    try:
        token_bytes = token.encode("ascii", errors="strict")
    except UnicodeEncodeError as exc:
        raise IdempotencyInputError(
            "The idempotency token must contain ASCII characters only."
        ) from exc

    if not 1 <= len(token_bytes) <= _MAX_IDEMPOTENCY_TOKEN_BYTES:
        raise IdempotencyInputError(
            "The idempotency token must be between 1 and 128 bytes."
        )
    if any(byte < 0x21 or byte > 0x7E for byte in token_bytes):
        raise IdempotencyInputError(
            "The idempotency token must not contain whitespace or control characters."
        )

    return token_bytes


def _validate_principal_key(principal_key: str) -> str:
    try:
        encoded = principal_key.encode("ascii", errors="strict")
    except UnicodeEncodeError as exc:
        raise IdempotencyInputError(
            "Principal keys must contain ASCII characters only."
        ) from exc

    if not encoded or len(encoded) > _MAX_PRINCIPAL_KEY_LENGTH:
        raise IdempotencyInputError(
            "The principal key must be between 1 and 160 ASCII bytes."
        )
    if any(byte < 0x21 or byte > 0x7E for byte in encoded):
        raise IdempotencyInputError(
            "Principal keys must not contain whitespace or control characters."
        )

    return principal_key


def principal_key_for_admin(*, actor: object) -> str:
    """Derive an ADMIN principal from an authenticated, authorized user."""
    if not getattr(actor, "is_authenticated", False):
        raise PermissionDenied("An authenticated user is required.")

    has_perm = getattr(actor, "has_perm", None)
    if not callable(has_perm) or not has_perm("products.adjust_product_stock"):
        raise PermissionDenied(
            "You do not have permission to adjust product stock."
        )

    user_pk = getattr(actor, "pk", None)
    if user_pk is None or isinstance(user_pk, bool):
        raise IdempotencyInputError(
            "The authenticated user must have a valid primary key."
        )

    return _validate_principal_key(f"ADMIN:{user_pk}")


def principal_key_for_system(*, operation: SystemOperation) -> str:
    """Derive a SYSTEM principal only from an approved backend operation."""
    if not SystemOperation.__members__:
        raise ImproperlyConfigured(
            "SYSTEM identity is unavailable because no trusted operations "
            "have been approved."
        )
    if not isinstance(operation, SystemOperation):
        raise IdempotencyInputError(
            "SYSTEM identity must be a trusted SystemOperation."
        )

    return _validate_principal_key(f"SYSTEM:{operation.value}")


def _normalize_string(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value)
    try:
        normalized.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise IdempotencyInputError(
            "JSON strings must contain valid Unicode."
        ) from exc
    return normalized


def _normalize_json_value(value: object) -> object:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _normalize_string(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise IdempotencyInputError(
                "JSON numbers must be finite."
            )
        return value
    if isinstance(value, Mapping):
        normalized_object: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise IdempotencyInputError(
                    "JSON object keys must be strings."
                )
            normalized_key = _normalize_string(key)
            if normalized_key in normalized_object:
                raise IdempotencyInputError(
                    "JSON object keys must not collide after NFC normalization."
                )
            normalized_object[normalized_key] = _normalize_json_value(item)
        return normalized_object
    if isinstance(value, list):
        return [_normalize_json_value(item) for item in value]

    raise IdempotencyInputError(
        f"Unsupported JSON value type: {type(value).__name__}."
    )


def _validate_fingerprint_payload(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise IdempotencyInputError(
            "The fingerprint payload must be a JSON object."
        )

    base_fields = {"product_id", "transaction_type", "reason"}
    has_quantity = "quantity" in payload
    has_actual_stock = "actual_stock" in payload
    expected_fields = base_fields | (
        {"quantity"} if has_quantity else {"actual_stock"}
    )
    if (
        has_quantity == has_actual_stock
        or set(payload) != expected_fields
    ):
        raise IdempotencyInputError(
            "The fingerprint payload must contain product_id, "
            "transaction_type, reason, and exactly one of quantity or actual_stock."
        )

    product_id = payload["product_id"]
    if (
        isinstance(product_id, bool)
        or not isinstance(product_id, int)
        or product_id <= 0
    ):
        raise IdempotencyInputError("product_id must be a positive integer.")

    transaction_type = payload["transaction_type"]
    if not isinstance(transaction_type, str) or not transaction_type:
        raise IdempotencyInputError(
            "transaction_type must be a non-empty string."
        )
    if transaction_type not in {
        "STOCK_IN",
        "STOCK_OUT",
        "ADMIN_ADJUSTMENT",
    }:
        raise IdempotencyInputError(
            "transaction_type must be STOCK_IN, STOCK_OUT, or ADMIN_ADJUSTMENT."
        )
    if (transaction_type == "ADMIN_ADJUSTMENT") != has_actual_stock:
        raise IdempotencyInputError(
            "ADMIN_ADJUSTMENT requires actual_stock; STOCK_IN and STOCK_OUT "
            "require quantity."
        )

    reason = payload["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise IdempotencyInputError("reason must be a non-empty string.")

    value_name = "quantity" if has_quantity else "actual_stock"
    value = payload[value_name]
    if isinstance(value, bool) or not isinstance(value, int):
        raise IdempotencyInputError(f"{value_name} must be an integer.")
    if has_quantity and value <= 0:
        raise IdempotencyInputError("quantity must be positive.")
    if has_actual_stock and value < 0:
        raise IdempotencyInputError("actual_stock must be non-negative.")

    return payload


def _canonicalize_v1(payload: Mapping[str, object]) -> bytes:
    normalized_payload = _normalize_json_value(payload)
    validated_payload = _validate_fingerprint_payload(normalized_payload)
    canonical_document = {
        "fingerprint_version": 1,
        "request": validated_payload,
    }
    canonical_json = json.dumps(
        canonical_document,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return canonical_json.encode("utf-8", errors="strict")


def _normalize_reason_text(reason: str) -> str:
    normalized_line_endings = reason.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\s+", " ", normalized_line_endings).strip()


def _canonicalize_v2(payload: Mapping[str, object]) -> bytes:
    normalized_payload = _normalize_json_value(payload)
    if isinstance(normalized_payload, dict):
        reason = normalized_payload.get("reason")
        if isinstance(reason, str):
            normalized_payload["reason"] = _normalize_reason_text(reason)
    validated_payload = _validate_fingerprint_payload(normalized_payload)
    canonical_document = {
        "fingerprint_version": 2,
        "request": validated_payload,
    }
    canonical_json = json.dumps(
        canonical_document,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return canonical_json.encode("utf-8", errors="strict")


_CANONICALIZERS = {
    1: _canonicalize_v1,
    2: _canonicalize_v2,
}

VERSION_1_TEST_FIXTURE_PAYLOAD = MappingProxyType(
    {
        "product_id": 7,
        "transaction_type": "STOCK_IN",
        "reason": "Initial stock",
        "quantity": 3,
    }
)
VERSION_1_TEST_FIXTURE_SHA256 = (
    "b30cd15043b3bd2f0e427e5dfa6afa3e9140afce7faacda6a8a9f73c1511f7db"
)


def canonical_json_bytes(
    *,
    payload: Mapping[str, object],
    fingerprint_version: int,
) -> bytes:
    """Canonicalize an approved fingerprint payload using a preserved version."""
    if (
        isinstance(fingerprint_version, bool)
        or not isinstance(fingerprint_version, int)
        or fingerprint_version < 1
    ):
        raise UnsupportedFingerprintVersionError(
            f"Unsupported fingerprint version: {fingerprint_version!r}."
        )

    canonicalizer = _CANONICALIZERS.get(fingerprint_version)
    if canonicalizer is None:
        raise UnsupportedFingerprintVersionError(
            f"No canonicalizer is available for fingerprint version "
            f"{fingerprint_version}."
        )
    return canonicalizer(payload)


def fingerprint_new_request(
    *,
    payload: Mapping[str, object],
) -> tuple[int, str]:
    """Fingerprint a new request using and returning the current version."""
    version = CURRENT_FINGERPRINT_VERSION
    canonical_bytes = canonical_json_bytes(
        payload=payload,
        fingerprint_version=version,
    )
    return version, hashlib.sha256(canonical_bytes).hexdigest()


def fingerprint_for_retry(
    *,
    payload: Mapping[str, object],
    stored_fingerprint_version: int,
) -> str:
    """Fingerprint a retry using the version stored with the original request."""
    canonical_bytes = canonical_json_bytes(
        payload=payload,
        fingerprint_version=stored_fingerprint_version,
    )
    return hashlib.sha256(canonical_bytes).hexdigest()
