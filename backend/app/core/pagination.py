import base64
import binascii
import json
from collections.abc import Mapping

_CURSOR_VERSION = 1
_MAX_CURSOR_LENGTH = 2048


class InvalidCursor(ValueError):
    pass


def encode_cursor(position: Mapping[str, str]) -> str:
    payload = {"v": _CURSOR_VERSION, "position": dict(position)}
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    return encoded.rstrip(b"=").decode("ascii")


def decode_cursor(cursor: str) -> dict[str, str]:
    if not cursor or len(cursor) > _MAX_CURSOR_LENGTH:
        raise InvalidCursor("Invalid pagination cursor")

    try:
        padded_cursor = cursor + "=" * (-len(cursor) % 4)
        raw_payload = base64.b64decode(padded_cursor.encode("ascii"), altchars=b"-_", validate=True)
        payload = json.loads(raw_payload.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as error:
        raise InvalidCursor("Invalid pagination cursor") from error

    if not isinstance(payload, dict) or payload.get("v") != _CURSOR_VERSION:
        raise InvalidCursor("Invalid pagination cursor")
    position = payload.get("position")
    if not isinstance(position, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in position.items()
    ):
        raise InvalidCursor("Invalid pagination cursor")
    return position
