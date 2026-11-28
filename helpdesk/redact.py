"""Secret / PII masking. Runs in code BEFORE anything is logged, stored or sent to a model.

Design notes
- Masking is deliberately aggressive: a false positive only hides a harmless word,
  a false negative leaks a credential.
- The raw message is never persisted; only the masked text is.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# (label, compiled regex, group index holding the secret or 0 for whole match)
_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    # "password is X", "old password was X", "pwd: X", "passcode = X"
    ("PASSWORD", re.compile(
        r"\b(?:pass(?:word|wd|code|phrase)?|pwd)\b\s*(?:is|was|=|:|-)\s*[\"']?([^\s\"',;]{3,})",
        re.IGNORECASE), 1),
    # "password Summer@2026" (no connector) - only if token looks like a secret
    ("PASSWORD", re.compile(
        r"\b(?:pass(?:word|wd)?|pwd)\b\s+[\"']?((?=[^\s\"']*[\d@#$%^&*!])[^\s\"',;]{6,})",
        re.IGNORECASE), 1),
    # OTP / verification / MFA codes
    ("OTP", re.compile(
        r"\b(?:otp|one[- ]time (?:pass(?:word|code)?|code)|verification code|auth(?:entication)? code|"
        r"mfa code|2fa code|security code|pin)\b\D{0,15}?(\d{4,8})\b",
        re.IGNORECASE), 1),
    # API keys / tokens
    ("API_KEY", re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{16,}\b"), 0),
    ("API_KEY", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{10,}\b"), 0),
    ("GITHUB_TOKEN", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), 0),
    ("AWS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), 0),
    ("SLACK_TOKEN", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b"), 0),
    ("BEARER_TOKEN", re.compile(r"\bBearer\s+([A-Za-z0-9\-._~+/]{16,}=*)", re.IGNORECASE), 1),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b"), 0),
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), 0),
    # Payment card numbers (13-19 digits, optional separators)
    ("CARD_NUMBER", re.compile(r"\b(?:\d[ -]?){13,19}\b"), 0),
    # Employee ID (PII - not needed by the model)
    ("EMPLOYEE_ID", re.compile(r"\b(?:employee id|emp id|employee number)\s*(?:is|:|=)?\s*([A-Z]{1,3}\d{3,8})\b",
                               re.IGNORECASE), 1),
    ("EMPLOYEE_ID", re.compile(r"\bE\d{4,8}\b"), 0),
]

CREDENTIAL_LABELS = {"PASSWORD", "OTP", "API_KEY", "GITHUB_TOKEN", "AWS_KEY", "SLACK_TOKEN",
                     "BEARER_TOKEN", "JWT", "PRIVATE_KEY", "CARD_NUMBER"}


@dataclass
class RedactionResult:
    text: str
    found: list[str] = field(default_factory=list)  # labels only, never the values

    @property
    def credential_shared(self) -> bool:
        return any(label in CREDENTIAL_LABELS for label in self.found)


def redact(text: str) -> RedactionResult:
    found: list[str] = []
    out = text
    for label, pattern, group in _PATTERNS:
        def _sub(m: re.Match[str], label: str = label, group: int = group) -> str:
            found.append(label)
            if group == 0:
                return f"[{label}]"
            start, end = m.span(group)
            s0 = m.start()
            whole = m.group(0)
            return whole[: start - s0] + f"[{label}]" + whole[end - s0:]
        out = pattern.sub(_sub, out)
    return RedactionResult(text=out, found=sorted(set(found)))
