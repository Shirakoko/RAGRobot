"""One claim shape: a sentence plus a quote from one numbered evidence item."""

import json
import re


_UNSAFE = re.compile(r"https?://|\]\s*[([]|<\w|@(?:all|所有人)", re.I)


def quote_in_evidence(quote: str, evidence: str) -> bool:
    """True when quote is a non-empty continuous span of evidence text."""
    quote = quote.strip()
    if not quote:
        return False
    return " ".join(quote.split()) in " ".join(evidence.split())


def verified_claims(content: object, evidence: list[str], *, limit: int, verbatim: bool,
                    max_text: int = 4000) -> list[tuple[str, str, int]]:
    """Return (text, quote, evidence_id) for well-formed claims.

    Text evidence requires quote to occur continuously in that item. Image evidence has no
    text to compare, so quote only has to be a non-empty stated basis.
    """
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, RecursionError, TypeError):
            return []
    if not isinstance(content, dict) or not isinstance(content.get("claims"), list):
        return []
    accepted = []
    seen = set()
    for entry in content["claims"]:
        if not isinstance(entry, dict):
            continue
        text, quote, number = entry.get("text"), entry.get("quote"), entry.get("evidence_id")
        if not isinstance(text, str) or not isinstance(quote, str) or type(number) is not int:
            continue
        if not 1 <= number <= len(evidence):
            continue
        text = " ".join(text.split()).strip()
        quote = quote.strip()
        if not text or len(text) > max_text or not quote or _UNSAFE.search(text) or _UNSAFE.search(quote):
            continue
        if verbatim and not quote_in_evidence(quote, evidence[number - 1]):
            continue
        key = (number, re.sub(r"\W", "", text.casefold()))
        if key in seen:
            continue
        if len(accepted) >= limit:
            break
        seen.add(key)
        accepted.append((text, quote, number))
    return accepted
