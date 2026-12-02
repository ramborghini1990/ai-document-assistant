"""Constants shared by the service tests (a uniquely named module: `conftest` is already taken by tests/conftest.py)."""
from datetime import date

from fakes_support import VECTOR  # noqa: F401  (single definition, shared with tests/api)

MODULE, SCHEMA = "iso_14001", "personnel_training"
ROUTE = (MODULE, SCHEMA)
TODAY = date(2026, 12, 2)
