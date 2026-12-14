"""Secret redactor: detects credential-like strings and redacts them before anything is written to memory.

Only reports the kind of credential detected; secret values are never returned or printed.
Spanish field labels (`contraseña`, `clave`) and hash context words (`huella`, `suma`, `revisión`) are kept
alongside English patterns so notes in either language are protected without false positives on git hashes.
"""
from __future__ import annotations

import re
from typing import List, Tuple

REDACTED = "[secret redacted]"
LEGACY_REDACTED = "[clave tachada]"
ASSIGNED = "assigned secret value"
PASSWORD = "password"
IN_URL = "credential in URL"
HIGH_ENTROPY = "random secret string"

_HEX = re.compile(r"\b[A-Fa-f0-9]{32,}\b")
_WITH_SLASHES = re.compile(
    r"(?<![\w/.+:@~-])(?=[A-Za-z0-9+/]*\d)(?=[A-Za-z0-9+/]*[a-z])(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+]*/)"
    r"[A-Za-z0-9+/]{40,}={0,2}(?![\w/.+-])"
)
# Words right before a 32+ char hex string that indicate a digest/commit hash rather than a secret key.
_IS_DIGEST = re.compile(
    r"(?i)\b(?:commit|sha-?\d*|hash|md5|checksum|digest|revision|rev|huella|suma|revisi[oó]n)\b[^A-Za-z0-9\n]{0,4}$"
)

PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("API key", re.compile(r"\b(sk|pk|rk)[-_](live|test|proj|ant)?[-_]?[A-Za-z0-9_-]{24,}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("Google token", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("JWT token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("service token", re.compile(
        r"\b(?:hf_[A-Za-z0-9]{30,}|npm_[A-Za-z0-9]{30,}|glpat-[A-Za-z0-9_-]{20,}|sbp_[a-f0-9]{30,}"
        r"|dop_v1_[a-f0-9]{40,}|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}|\d{8,10}:AA[A-Za-z0-9_-]{30,})")),
    # Patterns below preserve `name` (variable name, `Bearer `, URL scheme+user) and redact only `value`.
    (IN_URL, re.compile(r"(?P<name>\b[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]+:)(?P<value>[^\s/@]{3,})(?=@)")),
    ("bearer token", re.compile(r"(?P<name>\bBearer\s+)(?P<value>[A-Za-z0-9._~+/-]{16,}=*)")),
    (ASSIGNED, re.compile(
        r"(?i)(?P<name>\b[A-Za-z0-9_.-]{0,40}(?:password|passwd|contraseña|contrasena|clave|secret|token"
        r"|api[_-]?key|access[_-]?key|private[_-]?key)[A-Za-z0-9_]{0,40}\s*[:=]\s*[\"']?)"
        r"(?P<value>[A-Za-z0-9+/_\-]{16,})")),
    (PASSWORD, re.compile(
        r"(?i)(?P<name>\b(?:password|passwd|pwd|contraseña|contrasena)\s*[:=]\s*[\"']?)(?P<value>[^\s\"']{6,})")),
    (HIGH_ENTROPY, _HEX),
    (HIGH_ENTROPY, re.compile(
        r"(?<![\w/.-])(?=[A-Za-z0-9+]*\d)(?=[A-Za-z0-9+]*[a-z])(?=[A-Za-z0-9+]*[A-Z])[A-Za-z0-9+]{32,}(?![\w/.-])")),
    (HIGH_ENTROPY, _WITH_SLASHES),
]

_PRIVATE_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
_PATH_SEGMENT = re.compile(r"^(?:[A-Za-z][a-z0-9_-]*|[A-Z0-9_-]+)$")


def _looks_like_secret(value: str) -> bool:
    """True if a value assigned to `token=` or `key:` looks like an actual secret rather than a file path,
    env var name (`GITHUB_TOKEN`), or plain hyphenated words."""
    if value.startswith(("/", ".")):
        return False
    if "/" in value and all(_PATH_SEGMENT.match(seg) for seg in value.split("/") if seg):
        return False
    has_digit = any(c.isdigit() for c in value)
    has_mixed_case = any(c.isupper() for c in value) and any(c.islower() for c in value)
    return has_digit or has_mixed_case


def _looks_like_password(value: str) -> bool:
    """Short string after `password:`: redact when it includes digits (`Hello1234`), not plain prose words."""
    return not value.startswith(("/", ".", "[", "<", "`")) and any(c.isdigit() for c in value)


_VALUE_CHECK = {
    ASSIGNED: _looks_like_secret,
    "bearer token": _looks_like_secret,
    PASSWORD: _looks_like_password,
}


def _not_digest(match: re.Match) -> bool:
    return not _IS_DIGEST.search(match.string[max(0, match.start() - 24):match.start()])


def _not_file_path(match: re.Match) -> bool:
    return any("+" in seg or re.search(r"\d[A-Za-z]", seg) for seg in match.group(0).split("/"))


_MATCH_CHECK = {_HEX: _not_digest, _WITH_SLASHES: _not_file_path}


def redact(text: str) -> Tuple[str, List[str]]:
    """Replace every secret-like value in `text` with `[secret redacted]` and return `(redacted_text, kinds)`."""
    kinds: List[str] = []
    for kind, pattern in PATTERNS:
        if kind == "private key":
            pattern = _PRIVATE_BLOCK
        match_check = _MATCH_CHECK.get(pattern)

        def _replace(match: re.Match, kind: str = kind, match_check=match_check) -> str:
            groups = match.groupdict()
            if match_check is not None and not match_check(match):
                return match.group(0)
            if "value" not in groups:
                kinds.append(kind)
                return REDACTED
            check = _VALUE_CHECK.get(kind)
            if check is not None and not check(groups["value"]):
                return match.group(0)
            kinds.append(kind)
            return groups["name"] + REDACTED

        text = pattern.sub(_replace, text)
    return text, kinds


def secret_kind(line: str) -> str:
    """Return the kind of the first secret detected in `line`, or `""` if none."""
    kinds = redact(line)[1]
    return kinds[0] if kinds else ""
