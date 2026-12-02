"""Read-only access to the declarative modules and schemas (`schemas/*.json`), so presentation code does not
import the registry."""
from __future__ import annotations

from typing import List

from app.extraction.registry import ModuleDef, get_module, list_modules, reload_registry
from app.storage.errors import NotFound


def modules() -> List[ModuleDef]:
    return list_modules()


def module(module_id: str) -> ModuleDef:
    return get_module(module_id)


def reload_schemas() -> None:
    reload_registry()


def require_module(module_id: str) -> ModuleDef:
    """The module, or `NotFound` for an id that is not in the registry (never remapped or guessed)."""
    for candidate in list_modules():
        if candidate.module_id == module_id:
            return candidate
    raise NotFound(f"module {module_id!r} not found")
