"""
Domain models: frozen, typed mirrors of the dictionaries the platform already passes around.

Prep Step 2 of ADR 0001. Nothing imports this module yet; it only has to round-trip today's shapes:

    FieldValue        {raw_value, normalized_value, status}
    Record            {source_document, source_page, [source_document_id], [record_key], fields, warnings,
                       [children]}
    ChildRecord       {child_key, source_page, fields, warnings}: one line item of a record (ADR 0016)
    ExtractionResult  {schema, module_id, records, total_records, [errors], [processed_documents]}
    DocumentRef       the `st.session_state.indexed_documents[name]` entry {id, chunks, pages, status}

Rules (CLAUDE.md §5 and app/extraction/CLAUDE.md):
- Pure stdlib. No Streamlit, FastAPI, model SDK or `app.*` import: this layer sits below services.
- `from_dict` is strict and never guesses: an unknown status, unknown key, missing key or wrong type
  raises `ValueError` naming `Class.key`. Nothing is coerced ("3" is not 3).
- Keys that some producers omit (`record_key`, `source_document_id`, `children`, `errors`,
  `processed_documents`, `tenant_id`) are `None` here and omitted again by `to_dict()`, so a dict round-trips unchanged.
- `total_records` is derived from `len(records)` on write and never trusted on read.
- The models check structure only. Semantic rules (a derivation never overwrites EXTRACTED/EDITED, an
  ambiguous value is UNCERTAIN) stay in the extraction code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Collection, Dict, List, Mapping, Optional, Tuple, Union

Scalar = Union[str, int, float, None]


class FieldStatus(str, Enum):
    """Contract status of one field value. A new status is an architecture change: ask first."""

    EXTRACTED = "EXTRACTED"
    EDITED = "EDITED"
    CALCULATED = "CALCULATED"
    UNCERTAIN = "UNCERTAIN"
    MISSING = "MISSING"


# ----------------------------------------------------------------------------- validation helpers
def _check_keys(owner: str, data: object, required: Collection[str],
                optional: Collection[str] = ()) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise ValueError(f"{owner}: expected a mapping, got {type(data).__name__}")
    for key in required:
        if key not in data:
            raise ValueError(f"{owner}.{key}: missing key")
    allowed = set(required) | set(optional)
    for key in data:
        if key not in allowed:
            raise ValueError(f"{owner}.{key}: unknown key")
    return data


def _str(owner: str, key: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{owner}.{key}: expected str, got {type(value).__name__}")
    return value


def _opt_str(owner: str, key: str, value: object) -> Optional[str]:
    return None if value is None else _str(owner, key, value)


def _int(owner: str, key: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{owner}.{key}: expected int, got {type(value).__name__}")
    return value


def _opt_int(owner: str, key: str, value: object) -> Optional[int]:
    return None if value is None else _int(owner, key, value)


def _scalar(owner: str, key: str, value: object) -> Scalar:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{owner}.{key}: expected str, number or null, got {type(value).__name__}")
    return value


def _seq(owner: str, key: str, value: object) -> Collection[Any]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{owner}.{key}: expected a list, got {type(value).__name__}")
    return value


def _str_tuple(owner: str, key: str, value: object) -> Tuple[str, ...]:
    return tuple(_str(owner, f"{key}[{i}]", v) for i, v in enumerate(_seq(owner, key, value)))


def _str_map(owner: str, key: str, value: object) -> Dict[str, str]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{owner}.{key}: expected a mapping, got {type(value).__name__}")
    return {_str(owner, key, k): _str(owner, f"{key}[{k!r}]", v) for k, v in value.items()}


# ----------------------------------------------------------------------------- FieldValue
@dataclass(frozen=True)
class FieldValue:
    raw_value: Optional[str]
    normalized_value: Scalar
    status: FieldStatus

    def __post_init__(self) -> None:
        # accepts the exact value string ("EXTRACTED"); anything else raises ValueError
        object.__setattr__(self, "status", FieldStatus(self.status))

    def to_dict(self) -> Dict[str, Any]:
        return {"raw_value": self.raw_value, "normalized_value": self.normalized_value,
                "status": self.status.value}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FieldValue:
        d = _check_keys("FieldValue", data, ("raw_value", "normalized_value", "status"))
        status = d["status"]
        if not isinstance(status, str):
            raise ValueError(f"FieldValue.status: expected one of {[s.value for s in FieldStatus]}, got {status!r}")
        try:
            parsed = FieldStatus(status)
        except ValueError:
            raise ValueError(
                f"FieldValue.status: unknown status {status!r}, expected one of {[s.value for s in FieldStatus]}"
            ) from None
        return cls(_opt_str("FieldValue", "raw_value", d["raw_value"]),
                   _scalar("FieldValue", "normalized_value", d["normalized_value"]), parsed)


# ----------------------------------------------------------------------------- ChildRecord
def _fields_map(owner: str, raw_fields: object) -> Dict[str, FieldValue]:
    if not isinstance(raw_fields, Mapping):
        raise ValueError(f"{owner}.fields: expected a mapping, got {type(raw_fields).__name__}")
    fields: Dict[str, FieldValue] = {}
    for name, fdata in raw_fields.items():
        _str(owner, "fields", name)
        try:
            fields[name] = FieldValue.from_dict(fdata)
        except ValueError as e:
            raise ValueError(f"{owner}.fields[{name!r}]: {e}") from None
    return fields


@dataclass(frozen=True)
class ChildRecord:
    """One line item of a record (e.g. one permit condition with its own due date). `child_key` is assigned once at
    extraction and never reused inside its record, so deadlines and review audit keep their identity through edits."""

    child_key: str
    fields: Mapping[str, FieldValue]
    source_page: Optional[int] = None
    warnings: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))
        object.__setattr__(self, "warnings", tuple(self.warnings))

    def to_dict(self) -> Dict[str, Any]:
        return {"child_key": self.child_key, "source_page": self.source_page,
                "fields": {name: fv.to_dict() for name, fv in self.fields.items()},
                "warnings": list(self.warnings)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChildRecord:
        d = _check_keys("ChildRecord", data, ("child_key", "source_page", "fields", "warnings"))
        key = _str("ChildRecord", "child_key", d["child_key"])
        if not key.strip():
            raise ValueError("ChildRecord.child_key: must not be blank")
        return cls(
            child_key=key,
            fields=_fields_map("ChildRecord", d["fields"]),
            source_page=_opt_int("ChildRecord", "source_page", d["source_page"]),
            warnings=_str_tuple("ChildRecord", "warnings", d["warnings"]),
        )


def _children_map(raw: object) -> Dict[str, Tuple[ChildRecord, ...]]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"Record.children: expected a mapping, got {type(raw).__name__}")
    out: Dict[str, Tuple[ChildRecord, ...]] = {}
    for set_name, items in raw.items():
        _str("Record", "children", set_name)
        if not set_name.strip():
            raise ValueError("Record.children: a child set name must not be blank")
        parsed: List[ChildRecord] = []
        for i, item in enumerate(_seq("Record", f"children[{set_name!r}]", items)):
            try:
                parsed.append(ChildRecord.from_dict(item))
            except ValueError as e:
                raise ValueError(f"Record.children[{set_name!r}][{i}]: {e}") from None
        keys = [c.child_key for c in parsed]
        if len(set(keys)) != len(keys):
            raise ValueError(f"Record.children[{set_name!r}]: duplicate child_key")
        out[set_name] = tuple(parsed)
    return out


# ----------------------------------------------------------------------------- Record
@dataclass(frozen=True)
class Record:
    source_document: str
    source_page: Optional[int]
    fields: Mapping[str, FieldValue]
    warnings: Tuple[str, ...] = ()
    record_key: Optional[str] = None
    source_document_id: Optional[str] = None    # identity of the upload; `source_document` is display only
    #: child sets by name (ADR 0016). Empty for flat schemas and for records stored before child sets existed;
    #: a set that was extracted but found nothing is present with an empty tuple.
    children: Mapping[str, Tuple[ChildRecord, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # frozen is shallow: copy the containers so neither the caller nor the output can alias them
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))
        object.__setattr__(self, "warnings", tuple(self.warnings))
        object.__setattr__(self, "children", MappingProxyType({n: tuple(c) for n, c in self.children.items()}))

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"source_document": self.source_document, "source_page": self.source_page}
        if self.source_document_id is not None:
            out["source_document_id"] = self.source_document_id
        if self.record_key is not None:
            out["record_key"] = self.record_key
        out["fields"] = {name: fv.to_dict() for name, fv in self.fields.items()}
        out["warnings"] = list(self.warnings)
        if self.children:
            out["children"] = {name: [c.to_dict() for c in items] for name, items in self.children.items()}
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Record:
        d = _check_keys("Record", data, ("source_document", "source_page", "fields", "warnings"),
                        ("record_key", "source_document_id", "children"))
        fields = _fields_map("Record", d["fields"])
        return cls(
            source_document=_str("Record", "source_document", d["source_document"]),
            source_page=_opt_int("Record", "source_page", d["source_page"]),
            fields=fields,
            warnings=_str_tuple("Record", "warnings", d["warnings"]),
            record_key=_opt_str("Record", "record_key", d.get("record_key")),
            source_document_id=_opt_str("Record", "source_document_id", d.get("source_document_id")),
            children=_children_map(d["children"]) if "children" in d else {},
        )


# ----------------------------------------------------------------------------- ExtractionResult
@dataclass(frozen=True)
class ExtractionResult:
    schema: str
    module_id: Optional[str]
    records: Tuple[Record, ...] = ()
    errors: Optional[Mapping[str, str]] = None
    processed_documents: Optional[Tuple[str, ...]] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "records", tuple(self.records))
        if self.errors is not None:
            object.__setattr__(self, "errors", MappingProxyType(dict(self.errors)))
        if self.processed_documents is not None:
            object.__setattr__(self, "processed_documents", tuple(self.processed_documents))

    @property
    def total_records(self) -> int:
        return len(self.records)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"schema": self.schema, "module_id": self.module_id,
                               "total_records": self.total_records,
                               "records": [r.to_dict() for r in self.records]}
        if self.errors is not None:
            out["errors"] = dict(self.errors)
        if self.processed_documents is not None:
            out["processed_documents"] = list(self.processed_documents)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExtractionResult:
        d = _check_keys("ExtractionResult", data, ("schema", "module_id", "records"),
                        ("total_records", "errors", "processed_documents"))
        if "total_records" in d:
            _int("ExtractionResult", "total_records", d["total_records"])   # type-checked, then ignored
        records: List[Record] = []
        for i, rdata in enumerate(_seq("ExtractionResult", "records", d["records"])):
            try:
                records.append(Record.from_dict(rdata))
            except ValueError as e:
                raise ValueError(f"ExtractionResult.records[{i}]: {e}") from None
        errors = d.get("errors")
        processed = d.get("processed_documents")
        return cls(
            schema=_str("ExtractionResult", "schema", d["schema"]),
            module_id=_opt_str("ExtractionResult", "module_id", d["module_id"]),
            records=tuple(records),
            errors=None if errors is None else _str_map("ExtractionResult", "errors", errors),
            processed_documents=(None if processed is None
                                 else _str_tuple("ExtractionResult", "processed_documents", processed)),
        )


# ----------------------------------------------------------------------------- DocumentRef
@dataclass(frozen=True)
class DocumentRef:
    """An indexed document. `document_id` is the identity; `name` is a display name only.

    In today's session state the name is the dict key, so `from_dict` takes it separately and
    `to_dict` does not emit it.
    """

    document_id: str
    name: str
    chunks: int
    pages: Tuple[Mapping[str, Any], ...]
    status: str
    tenant_id: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "pages", tuple(MappingProxyType(dict(p)) for p in self.pages))

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.document_id, "chunks": self.chunks,
                               "pages": [dict(p) for p in self.pages], "status": self.status}
        if self.tenant_id is not None:
            out["tenant_id"] = self.tenant_id
        return out

    @classmethod
    def from_dict(cls, name: str, data: Mapping[str, Any]) -> DocumentRef:
        if not isinstance(name, str) or not name:
            raise ValueError("DocumentRef.name: expected a non-empty str")
        d = _check_keys("DocumentRef", data, ("id", "chunks", "pages", "status"), ("tenant_id",))
        pages: List[Mapping[str, Any]] = []
        for i, page in enumerate(_seq("DocumentRef", "pages", d["pages"])):
            if not isinstance(page, Mapping) or not all(isinstance(k, str) for k in page):
                raise ValueError(f"DocumentRef.pages[{i}]: expected a mapping with str keys")
            pages.append(page)
        return cls(
            document_id=_str("DocumentRef", "id", d["id"]),
            name=name,
            chunks=_int("DocumentRef", "chunks", d["chunks"]),
            pages=tuple(pages),
            status=_str("DocumentRef", "status", d["status"]),
            tenant_id=_opt_str("DocumentRef", "tenant_id", d.get("tenant_id")),
        )
