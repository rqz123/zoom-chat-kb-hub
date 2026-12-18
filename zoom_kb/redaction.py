"""Local PII redaction applied before conversation text is sent to OpenAI.

Colleague and customer names stay: owners and customers cannot be extracted
without them. Contact details, secrets and card or ID numbers are replaced.
"""
from __future__ import annotations

import re


REDACTION_LEVEL = "contact-details-and-secrets-v1"

_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    # Query strings and fragments carry access tokens and meeting passcodes.
    ("URLPARAM", re.compile(r"https?://[^\s?#<>\"]+([?#][^\s<>\"]+)"), 1),
    ("SECRET", re.compile(
        r"(?i)(?:\b(?:password|passcode|passwd|pwd|api[ _-]?key|access[ _-]?token|secret)\b|密码|口令|密钥)"
        r"\s*(?:is|为|是)?\s*[:：=]\s*([^\s,，;；]+)"), 1),
    ("SECRET", re.compile(r"\b(?:sk|ghp|xox[abp])[-_][A-Za-z0-9_-]{16,}"), 0),
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), 0),
    ("CARD", re.compile(r"(?<![\w-])\d{4}([ -])\d{4}\1\d{4}\1\d{4}(?![\w-])"), 0),
    ("IDNUM", re.compile(r"(?<!\w)\d{17}[\dXx](?!\w)"), 0),
    ("IDNUM", re.compile(r"(?<![\w-])\d{3}-\d{2}-\d{4}(?![\w-])"), 0),
    ("PHONE", re.compile(r"(?<![\w.])\+\d{1,3}[ .-]?(?:\(\d{1,4}\)[ .-]?)?\d{2,4}(?:[ .-]?\d{2,4}){1,4}(?!\w)"), 0),
    ("PHONE", re.compile(r"(?<![\w.-])(?:\(\d{3}\) ?|\d{3}[-.])\d{3}[-.]\d{4}(?![\w-])"), 0),
    ("PHONE", re.compile(r"(?<![\w.-])1[3-9]\d(?:[ -]?\d{4}){2}(?![\w-])"), 0),
]
_PLACEHOLDER = re.compile(r"\[(URLPARAM|SECRET|EMAIL|CARD|IDNUM|PHONE)_\d+\]")
_NEVER_RESTORED = re.compile(r"\[(?:URLPARAM|SECRET|CARD|IDNUM)_\d+\]")
_LABELS = {
    "URLPARAM": "", "SECRET": "[密码]", "EMAIL": "[邮箱]",
    "CARD": "[卡号]", "IDNUM": "[证件号]", "PHONE": "[电话]",
}


class Redactor:
    """Replaces sensitive values with numbered placeholders and can undo it locally."""

    def __init__(self) -> None:
        self._placeholders: dict[tuple[str, str], str] = {}
        self._originals: dict[str, str] = {}

    def redact(self, text: str) -> str:
        for kind, pattern, group in _PATTERNS:
            def replace(match: re.Match[str], kind: str = kind, group: int = group) -> str:
                value = match.group(group)
                if _PLACEHOLDER.search(value):
                    return match.group(0)
                start, end = match.start(group) - match.start(), match.end(group) - match.start()
                whole = match.group(0)
                return whole[:start] + self._placeholder(kind, value) + whole[end:]

            text = pattern.sub(replace, text)
        return text

    def _placeholder(self, kind: str, value: str) -> str:
        key = (kind, value)
        if key not in self._placeholders:
            number = sum(1 for existing in self._placeholders if existing[0] == kind) + 1
            placeholder = f"[{kind}_{number}]"
            self._placeholders[key] = placeholder
            self._originals[placeholder] = value
        return self._placeholders[key]

    def restore_quote(self, quote: str) -> str:
        """Return the original wording, cut so that secrets never reach the output."""
        longest = max(_NEVER_RESTORED.split(quote), key=len)
        return _PLACEHOLDER.sub(lambda match: self._originals.get(match.group(0), match.group(0)), longest)


def generalize(text: str) -> str:
    """Make text safe to show: placeholders and raw contact details become labels."""
    return _PLACEHOLDER.sub(lambda match: _LABELS[match.group(1)], Redactor().redact(text))
