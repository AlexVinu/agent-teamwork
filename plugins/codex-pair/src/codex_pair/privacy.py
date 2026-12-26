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
    r"|(?<![a-fA-F0-9])[a-fA-F0-9]{48}(?![a-fA-F0-9])"
    r"|(?i:\b(?:bearer|basic)[\s+]+[^\s'\"]{8,}|[a-z][a-z0-9+.-]{0,20}://[^/\s:@]+:[^/\s@]+@"
    r"|https?://hooks\.slack(?:-gov)?\.com/services/[\w-]+/[\w-]+/[\w-]{8,}"
    r"|https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]{8,}"
    r"|teamwork://(?:invite|request|project)/|https?://(?:127\.0\.0\.1|localhost):\d+/#[-\w]{16,}"
    r"|(?<![a-z0-9])(?:access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|client[_-]?secret"
    r"|private[_-]?key|secret|password|passwd|authorization|auth[_-]?token|token)"
    r"""[\s"']{0,8}[:=]\s*["']?[^\s"'<>{},]{8,})"""
)
ESCAPE = re.compile(r'\\(?:[uU]([a-fA-F0-9]{4})|x([a-fA-F0-9]{2})|([\\/"\x27]))')


def _decode(match):
    return match[3] or chr(int(match[1] or match[2], 16))


def _forms(body):
    """Scan raw and decoded forms. Never change the bytes sent to a recipient."""
    current = body
    for _ in range(4):
        if not current.isascii():
            current = "".join(
                char
                for char in unicodedata.normalize("NFKC", current)
                if unicodedata.category(char) != "Cf"
            )
        yield current
        if "%" not in current and "\\" not in current:
            return
        text = unquote(current) if "%" in current else current
        text = ESCAPE.sub(_decode, text)
        if current == text:
            return
        current = text


def secret_check(body, *, key=None):
    check(isinstance(body, str), "Нужен текст")
    raw = key.to_bytes() if key is not None else None
    for text in _forms(body):
        check(not CREDENTIAL.search(text), "Возможный секрет")
        if raw is not None:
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
