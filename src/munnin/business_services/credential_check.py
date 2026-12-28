"""Does a text look like it holds a credential?"""

from __future__ import annotations

import re

# Refusing a harmless sentence costs a rewording; a stored credential would reach every
# machine that reads it, and every backup.
_CREDENTIALS = [re.compile(pattern, re.IGNORECASE) for pattern in (
    r"-----BEGIN ",
    r"\b(?:sk|pk|rk)[-_][\w-]{12,}",  # OpenAI, OpenRouter, Stripe
    r"\b(?:gh[a-z]_|github_pat_|glpat-|xox[a-z]-|AKIA|AIza|ya29\.|hf_|npm_)[\w-]{8,}",
    r"\beyJ[\w-]{10,}\.",  # a signed web token
    r"\bbearer\s+[\w.~+/-]{8,}",
    r"://[^\s/:@]+:[^\s/@]+@",  # a login inside an address
    r"\b(?:pass(?:word|wd|phrase|code)|pwd|secret|token|(?:api|access|private)[ _-]?key|"
    r"credentials?)\b[\"']?\s*(?:is|are|=|:)\s*\S",
    r"\bpin(?:\s+code)?\s*(?:is|=|:)?\s*\d{4,}\b",
)]


def looks_like_credential(text: str) -> bool:
    """True for a known key shape, a named secret with a value, or a long random-looking word."""
    if any(pattern.search(text) for pattern in _CREDENTIALS):
        return True
    for word in re.findall(r"[A-Za-z0-9+_-]{20,}", text):
        if sum(c.isdigit() for c in word) < 3 or not re.search("[A-Za-z]", word):
            continue
        unbroken = re.search(r"[A-Za-z0-9]{20,}", word)
        mixed = len(word) >= 32 and re.search("[a-z]", word) and re.search("[A-Z]", word)
        if unbroken or mixed:
            return True
    return False
