"""Company profile of the context's tenant (header and signatures of the official reports, ADR 0007)."""
from __future__ import annotations

from typing import Dict

from app.services.context import ServiceContext

PROFILE_KEYS = ("company_name", "vat_number", "address", "rsga_name", "technical_director")


def load_profile(ctx: ServiceContext) -> Dict[str, str]:
    """The tenant's persisted profile, always the five report keys (blank strings when nothing was saved)."""
    stored = ctx.repos.profiles.get(tenant_id=ctx.tenant_id)
    return {key: str(getattr(stored, key, None) or "") for key in PROFILE_KEYS}


def save_profile(ctx: ServiceContext, company_name: str, vat_number: str = "", address: str = "", rsga_name: str = "",
                 technical_director: str = "") -> Dict[str, str]:
    """Values are stored trimmed. Returns the stored profile."""
    ctx.repos.profiles.save(company_name.strip(), vat_number.strip(), address.strip(), rsga_name.strip(),
                            technical_director.strip(), tenant_id=ctx.tenant_id)
    return load_profile(ctx)
