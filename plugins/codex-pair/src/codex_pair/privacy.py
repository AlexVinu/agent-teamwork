"""Shared secret checks for outbound content, previews and diagnostics."""

import base64
import re
import unicodedata
from urllib.parse import unquote

from .files import check

# Keep public endpoint IDs and digests usable. Check the actual local key separately.
CREDENTIAL = re.compile(
    r"-----BEGIN [ A-Z]*PRIVATE KEY-----|\bsk-[a-zA-Z0-9_-]{20,}"
    r"|\bgh[pousr]_[a-zA-Z0-9]{20,}|github_pat_[a-zA-Z0-9_]{20,}"
    r"|\b(?:xox[baprs]-[\w-]{16,}|AIza[\w-]{35}|(?:AKIA|ASIA)[A-Z0-9]{16})"
    r"|\beyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{8,}"
    r"|\b(?:hf_|npm_|glpat-|pypi-|(?:sk|rk)_(?:live|test)_)[a-zA-Z0-9_-]{16,}"
    r"|\b[0-9]{6,12}:[a-zA-Z0-9_-]{32,}"
    r"|(?i:\b(?:bearer|basic)\s+[^\s'\"]{8,}|[a-z][a-z0-9+.-]{0,20}://[^/\s:@]+:[^/\s@]+@"
    r"|teamwork://(?:invite|request)/|https?://(?:127\.0\.0\.1|localhost):\d+/#[-\w]{16,}"
    r"|(?<![a-z0-9])(?:access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|client[_-]?secret"
    r"|private[_-]?key|secret|password|passwd|authorization|auth[_-]?token|token)"
    r"""[\s"']{0,8}[:=]\s*["']?[^\s"'<>{},]{8,})"""
)
ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"))


def secret_check(body, *, key=None):
    check(isinstance(body, str), "Нужен текст")
    text = unicodedata.normalize("NFKC", body).translate(ZERO_WIDTH)
    if "%" in text:
        text = unquote(text)
    text = text.replace('\\"', '"')
    check(not CREDENTIAL.search(text), "Возможный секрет")
    if key is not None:
        raw = key.to_bytes()
        check(
            raw.hex() not in text.lower()
            and base64.b64encode(raw).decode().rstrip("=") not in text
            and base64.urlsafe_b64encode(raw).decode().rstrip("=") not in text,
            "Возможный секрет",
        )


def safe_error(error):
    message = str(error) or type(error).__name__
    try:
        secret_check(message)
        check(not re.search(r"\b[\da-fA-F]{48,}\b", message), "Идентификатор скрыт")
    except ValueError:
        return "Текст ошибки скрыт из-за возможного секрета."
    return " ".join(message.split())[:250]
