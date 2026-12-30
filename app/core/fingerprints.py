"""Stable comparison key. Preserve math operators and case."""
from hashlib import sha256
from unicodedata import normalize


def canonical_text(text: str) -> str:
    return " ".join(normalize("NFKC", text).split())


def fingerprint(text: str) -> str:
    import re
    canonical = re.sub(r"(?<=[一-鿿]),(?=[一-鿿])", "", canonical_text(text)).rstrip("。!?")
    return sha256(canonical.encode("utf-8")).hexdigest()
