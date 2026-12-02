"""Company profile (header and signatures of the official reports). One row per installation for now: the
`company_profile` table is a singleton without `tenant_id` (ADR 0001 follow-up), so no context is taken."""
from __future__ import annotations

from typing import Dict

from app.services import adapters

PROFILE_KEYS = ("company_name", "vat_number", "address", "rsga_name", "technical_director")


def load_profile() -> Dict[str, str]:
    """The persisted profile, always the five report keys (blank strings when nothing was saved)."""
    row = adapters.load_company_profile()
    return {key: str(row.get(key) or "") for key in PROFILE_KEYS}


def save_profile(company_name: str, vat_number: str = "", address: str = "", rsga_name: str = "",
                 technical_director: str = "") -> Dict[str, str]:
    """Values are stored trimmed. Returns the stored profile."""
    adapters.save_company_profile(company_name.strip(), vat_number.strip(), address.strip(), rsga_name.strip(),
                                  technical_director.strip())
    return load_profile()
