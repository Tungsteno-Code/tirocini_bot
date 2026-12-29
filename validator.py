"""Anti-hallucination deterministic validator for drafted application emails."""

from __future__ import annotations

import re
from typing import Any


# Patterns that suggest the draft claims personal experience/proficiency with a term.
_CLAIM_CONTEXT_RE = re.compile(
    r"(?i)\b("
    r"esperienz[ae]|competenz[ae]|conoscenz[ae]|padroneggi|utilizz[ao]|sviluppat[ao]|"
    r"lavorat[ao]|progettat[ao]|ho\s+usat[ao]|ho\s+scritto|esperienza\s+con|skills?\s+in|"
    r"experience\s+(?:with|in)|proficient\s+in|built\s+with|worked\s+with|skilled\s+in"
    r")\b"
)


def find_unverified_claims(
    subject: str,
    body: str,
    profile: dict[str, Any],
) -> list[str]:
    """Return suspicious tech/skill terms claimed in the draft that aren't in the user's profile.

    Note: mentioning a company's stack ("mi piacerebbe imparare Docker") is allowed if
    there is no first-person claim phrase nearby; otherwise we flag it so the user sees
    a clear warning right on the Telegram approval card before tapping Invia.
    """
    forbidden = [
        str(term).strip().lower()
        for term in profile.get("forbidden_unverified_claims", [])
        if str(term).strip()
    ]
    if not forbidden:
        return []

    full_text = f"{subject}\n{body}"
    sentences = re.split(r"[.!?\n;]+", full_text)
    flagged: set[str] = set()

    for sentence in sentences:
        low = sentence.lower()
        # Allow explicit learning intent ("vorrei imparare X", "mi piacerebbe approfondire X").
        learning_intent = bool(
            re.search(
                r"(?i)\b(imparar[ea]|approfondir[ea]|avvicinarmi|acquisire|scoprire|"
                r"non\s+ho\s+ancora|learn|explore|grow\s+into)\b",
                low,
            )
        )
        has_claim = bool(_CLAIM_CONTEXT_RE.search(low))
        if not has_claim and learning_intent:
            continue

        for term in forbidden:
            pattern = rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])"
            if re.search(pattern, low):
                if has_claim or not learning_intent:
                    flagged.add(term)

    return sorted(flagged)
