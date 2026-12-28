from __future__ import annotations

import re


# HDFC writes UPI-NAME-ID@BANK-IFSC-REF-NOTE. Only the name says who was paid; the bank codes are
# shared by strangers, and the category matcher would take them for the same merchant.
HDFC_UPI = re.compile(r"^UPI-(.{3,}?)-[^@]*@.*$")
# ICICI writes UPI/NAME/ID/NOTE/BANK, cutting the ID at 14 characters. The note changes per payment.
ICICI_UPI = re.compile(r"^UPI/(?!P2[AM]/)([^/]*[A-Z][^/]*)/([^/\s]*[@.][^/\s]*|[^/\s]{14,})/.*$")

NOISE_PATTERNS = [
    r"\bUPI/P2[AM]/[A-Z0-9]+/",
    r"\bUPI/[A-Z0-9]+/",
    r"\bUPI/P2[AM]/",
    r"\bUPI/",
    r"\bUPI-",
    r"\bINF/INB/",
    r"\bNEFT[-/]",
    r"\bIMPS[-/]",
    r"\bRTGS[-/]",
    r"\bACH[-/]",
    r"\bPOS\s+",
    r"\bVIN/",
    r"\bREF(?:ERENCE)?(?:\s*NO)?[:\-/]?\s*[A-Z0-9]+",
    r"\bTXN(?:\s*ID)?[:\-/]?\s*[A-Z0-9]+",
    r"\bRRN[:\-/]?\s*[A-Z0-9]+",
    r"\b[0-9]{8,}\b",
]


def clean_merchant_name(narration: str) -> str:
    cleaned = narration.upper()
    cleaned = cleaned.replace("\n", " ")
    cleaned = HDFC_UPI.sub(r"\1", cleaned.strip())
    cleaned = ICICI_UPI.sub(r"\1 \2", cleaned)
    for pattern in NOISE_PATTERNS:
        cleaned = re.sub(pattern, " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[/|*:_-]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.title() if cleaned else "Unknown"
