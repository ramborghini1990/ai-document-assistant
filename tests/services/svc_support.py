"""Constants shared by the service tests (a uniquely named module: `conftest` is already taken by tests/conftest.py)."""
from datetime import date

MODULE, SCHEMA = "iso_14001", "personnel_training"
ROUTE = (MODULE, SCHEMA)
VECTOR = [1.0, 0.0, 0.0]
TODAY = date(2026, 12, 2)
