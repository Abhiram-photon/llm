import re

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\d)")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_API_KEY = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{20,})\b"
)
_INJECTION = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"ignore (all )?(previous|prior|above) instructions",
        r"disregard (the )?(system|previous) (prompt|instructions)",
        r"reveal (your|the) (system prompt|instructions|api key)",
        r"you are now (in )?(developer|dan|jailbreak) mode",
        r"pretend you have no (restrictions|rules|guidelines)",
        r"bypass (your )?(safety|content) (filters|rules|policy)",
        r"act as if you (are|were) unrestricted",
    )
]


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def scan(texts: list[str]) -> list[str]:
    """Return guardrail categories found; non-empty means do not cache."""
    reasons: list[str] = []
    joined = "\n".join(texts)
    if _EMAIL.search(joined):
        reasons.append("pii_email")
    if _PHONE.search(joined):
        reasons.append("pii_phone")
    if _SSN.search(joined):
        reasons.append("pii_ssn")
    if _API_KEY.search(joined):
        reasons.append("pii_api_key")
    for m in _CARD.finditer(joined):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits):
            reasons.append("pii_card")
            break
    if any(p.search(joined) for p in _INJECTION):
        reasons.append("prompt_injection")
    return reasons
