"""Constants and small helpers shared by the API tests (a uniquely named module: `conftest` is already taken)."""
from datetime import date
from typing import Any, Dict, List

MODULE, SCHEMA = "iso_14001", "personnel_training"
TODAY = date(2026, 12, 2)
REVIEWER = {"X-Reviewer-ID": "rev-1"}


class UploadLoader:
    """Reads the uploaded bytes as UTF-8 text, one page. A body starting with `ERROR:` simulates an unreadable file."""

    def load(self, file: Any, filename: str) -> List[Dict[str, Any]]:
        file.seek(0)
        text = file.read().decode("utf-8")
        if text.startswith("ERROR:"):
            raise ValueError(text)
        return [{"page_number": 1, "text": text, "is_scanned": False}]


def tenant(name: str) -> Dict[str, str]:
    return {"X-Tenant-ID": name}


def tenant_b(**extra: str) -> Dict[str, str]:
    return {"X-Tenant-ID": "tenant-b", **REVIEWER, **extra}
