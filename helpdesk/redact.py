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
    # "password is X", "old password was X", "pwd: X", "passcode = X", and with words in between:
    # "my password now is just X", "the password for the shared mailbox is X" (up to 4 words between
    # the cue and is / was / = / :). Filler words right after the connector ("is now X", "is just X")
    # are skipped so the SECRET is masked, not the filler. A hyphen connects only straight after the
    # cue ("password-X") or as a spaced dash ("pwd - X"): a hyphen INSIDE a word ("one-time",
    # "helpdesk-security@...") is never a connector. Over-masking (e.g. "password reset link is
    # [PASSWORD]") is accepted; leaking is not.
    ("PASSWORD", re.compile(
        r"\b(?:pass(?:word|wd|code|phrase)?|pwd)\b"
        r"(?:-|(?:\s+[\w']+(?:-[\w']+)*){0,4}?(?:\s+(?:is|was)\b|\s*[=:]|\s+-(?=\s)))"
        r"(?:\s+(?:now|just|still|actually|currently|also|simply|really|temporarily))*"
        r"\s*[\"']?([^\s\"',;]{3,})",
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
                     "BEARER_TOKEN", "JWT", "PRIVATE_KEY", "CARD_NUMBER", "POSSIBLE_PASSWORD"}

# ---------------------------------------------------------------- password-shaped tokens
# No cue word needed: any token of 8+ characters using at least 3 of the 4 character classes
# (upper, lower, digit, symbol) is masked as POSSIBLE_PASSWORD. Over-masking is accepted;
# leaking is not. Only these known-safe shapes are left alone:
_MIN_LEN = 8
_SAFE_TOKEN = [
    re.compile(r"^\[[A-Z_]+\]$"),                                   # already-masked placeholder
    re.compile(r"^(?:https?://|www\.)\S+$", re.I),                    # URLs
    re.compile(r"^\S*://\S+$"),                                       # other scheme://... URLs
    re.compile(r"^[A-Z]{2,5}-\d{1,8}$"),                              # ticket IDs (INC-1043, REQ-12)
    re.compile(r"^KB-\d{1,4}$"),                                      # KB article IDs
    re.compile(r"^[a-z]{2,}\.[a-z]$"),                                # directory usernames (priya.k)
    # asset / device tags: ALL-CAPS letter+digit segments joined by hyphens (FL3-PRN-01, MAC-00123,
    # LT-2024-0042). No lowercase allowed, so mixed-case passwords never match this.
    re.compile(r"^(?=[A-Z0-9-]*[A-Z])(?=[A-Z0-9-]*\d)[A-Z0-9]+(?:-[A-Z0-9]+)+$"),
    # product + version names (Windows11, Office365, iPhone15, macOS14, Python3). Explicit prefixes
    # only: a generic "Word2024" shape would also let passwords like "Summer2024" through.
    re.compile(r"^(?:windows|win|office|macos|ios|ipados|iphone|ipad|android|python|java|node|ubuntu|"
               r"chrome|firefox|outlook|teams|excel|sql|server)\d{1,4}$", re.I),
]
_EDGE_PUNCT = "\"'()[]{}<>.,;:?"   # stripped from token edges before checking; "!" is kept (password symbol)
# Markdown emphasis/code delimiters. Ignored ONLY when masking the app's own outgoing reply (an LLM
# rewording writes "**Settings**", "`FL3-PRN-01`"); never for user input, where a trailing "*" can
# be the symbol that makes "summer2024*" password-shaped.
_MARKDOWN = "*_`~"


def _char_classes(tok: str) -> int:
    return (any(c.isupper() for c in tok) + any(c.islower() for c in tok) + any(c.isdigit() for c in tok)
            + any(not c.isalnum() for c in tok))


_PLACEHOLDER = re.compile(r"(\[[A-Z_]+\])")


def _mask_password_shaped(text: str, found: list[str], outgoing: bool = False) -> str:
    def _check(raw: str) -> str:
        core = raw.strip(_EDGE_PUNCT)
        probe = core.strip(_EDGE_PUNCT + _MARKDOWN) if outgoing else core   # what the shape test sees
        if len(probe) < _MIN_LEN or _char_classes(probe) < 3 or any(rx.match(probe) for rx in _SAFE_TOKEN):
            return raw
        found.append("POSSIBLE_PASSWORD")
        start = raw.find(core)
        return raw[:start] + "[POSSIBLE_PASSWORD]" + raw[start + len(core):]

    def _sub(m: re.Match[str]) -> str:
        # A token may already contain a mask from the cue-word patterns ("password-[PASSWORD]",
        # "password:[PASSWORD]"). Split on exact placeholders only, keep them intact, and check the
        # text around them on its own - otherwise the edge-strip eats the closing "]" and the token
        # is re-masked with a stray bracket left behind.
        parts = _PLACEHOLDER.split(m.group(0))
        return "".join(p if _PLACEHOLDER.fullmatch(p) or not p else _check(p) for p in parts)

    return re.sub(r"\S+", _sub, text)


@dataclass
class RedactionResult:
    text: str
    found: list[str] = field(default_factory=list)  # labels only, never the values

    @property
    def credential_shared(self) -> bool:
        return any(label in CREDENTIAL_LABELS for label in self.found)


def redact(text: str, outgoing: bool = False) -> RedactionResult:
    """Mask secrets. outgoing=True is for the app's own reply text (template / KB / LLM rewording):
    Markdown delimiters are ignored by the password-shape check, and the no-connector password rule
    ignores a token whose only symbol is trailing sentence punctuation ("password expired!")."""
    found: list[str] = []
    out = text
    for idx, (label, pattern, group) in enumerate(_PATTERNS):
        def _sub(m: re.Match[str], label: str = label, group: int = group, idx: int = idx) -> str:
            if outgoing and idx == 1 and not re.search(r"[\d@#$%^&*!]", m.group(1).rstrip("!?.").strip(_MARKDOWN)):
                return m.group(0)   # "password expired!" in a reply: sentence punctuation, not a secret
            found.append(label)
            if group == 0:
                return f"[{label}]"
            start, end = m.span(group)
            s0 = m.start()
            whole = m.group(0)
            return whole[: start - s0] + f"[{label}]" + whole[end - s0:]
        out = pattern.sub(_sub, out)
    out = _mask_password_shaped(out, found, outgoing)  # after the cue-word patterns, so their labels win
    return RedactionResult(text=out, found=sorted(set(found)))
