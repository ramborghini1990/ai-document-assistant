"""
Review round-trip engine:
records -> DataFrame (st.data_editor) -> records (with deterministic re-normalization).
Ensures user manual edits persist into export payloads without hallucination.

Child records (ADR 0016) have a grid of their own per child set: `child_records_to_dataframe` /
the optional `child_frames` of `dataframe_to_records`. Without `child_frames` the children of every record pass
through untouched, so a caller that only knows the record grid cannot lose them.
"""
import copy
import uuid
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple
import pandas as pd
from app.extraction.extractor import finalize_children, finalize_record, is_empty_entry, normalize_field
from app.extraction.registry import SchemaDef

_META = ["_rid", "source_document", "source_page"]
_CHILD_META = ["_rid", "_cid", "source_document", "source_page"]


def _display(fdata: Dict[str, Any]) -> str:
    """Display string of a field for a review grid cell."""
    v = fdata.get("normalized_value")
    if v is None:
        v = fdata.get("raw_value")
    return "" if v is None else str(v)


def records_to_dataframe(records: List[Dict[str, Any]], schema: SchemaDef) -> pd.DataFrame:
    """تبدیل رکوردهای استخراج‌شده به دیتافریم پایدار با شناسه مخفی ردیف (_rid)."""
    rows = []
    for i, rec in enumerate(records):
        row = {
            "_rid": str(i),
            "source_document": rec.get("source_document", ""),
            "source_page": str(rec.get("source_page", ""))
        }
        for n in schema.fields:
            row[n] = _display(rec.get("fields", {}).get(n, {}))
        rows.append(row)
    return pd.DataFrame(rows, columns=_META + list(schema.fields), dtype="object")


def child_records_to_dataframe(records: List[Dict[str, Any]], schema: SchemaDef, set_name: str) -> pd.DataFrame:
    """The review grid of one child set: one row per child, `_rid` = position of its record in `records` (the same
    `_rid` as the record grid), `_cid` = its `child_key`, then the document, its own page and the child fields."""
    cdef = schema.children.get(set_name)
    if cdef is None:
        raise ValueError(f"unknown child set '{set_name}' for schema '{schema.name}'")
    rows = []
    for i, rec in enumerate(records):
        children = rec.get("children")
        for child in ((children or {}).get(set_name) or []) if isinstance(children, dict) else []:
            row = {
                "_rid": str(i),
                "_cid": str(child.get("child_key", "")),
                "source_document": rec.get("source_document", ""),
                "source_page": "" if child.get("source_page") is None else str(child.get("source_page")),
            }
            for n in cdef.fields:
                row[n] = _display((child.get("fields") or {}).get(n, {}))
            rows.append(row)
    return pd.DataFrame(rows, columns=_CHILD_META + list(cdef.fields), dtype="object")


def _cell_text(cell: Any) -> str:
    if cell is None or (not isinstance(cell, str) and pd.isna(cell)):
        return ""
    return str(cell).strip()


def _upload_ids_by_name(original: List[Dict[str, Any]]) -> Dict[str, Set[Optional[str]]]:
    """display name -> the set of upload ids carried by the original records of that name (None = no id)."""
    out: Dict[str, Set[Optional[str]]] = {}
    for rec in original:
        name = rec.get("source_document")
        if not isinstance(name, str) or not name:
            continue
        rid = rec.get("source_document_id")
        out.setdefault(name, set()).add(rid if isinstance(rid, str) and rid.strip() else None)
    return out


def _new_child_key(taken: Set[str]) -> str:
    """Key of a child added by hand: `m` + random hex, so it can never equal an extracted key (`c<n>`) or the key of
    a child deleted earlier (a deadline id derives from the key; reusing one would inherit that alert history)."""
    while True:
        key = f"m{uuid.uuid4().hex[:8]}"
        if key not in taken:
            return key


def _rebuild_children(schema: SchemaDef, set_name: str, frame: pd.DataFrame,
                      parents: Dict[int, Tuple[Dict[str, Any], Dict[str, Any]]]) -> None:
    """Rebuild one child set of every record from its grid. Raises ValueError, naming the grid row, for a row that
    points at no record of the grid, names a child the record does not have, or names a child twice: nothing is guessed."""
    cdef = schema.children[set_name]
    by_parent: Dict[int, List[Tuple[int, pd.Series]]] = {}
    for pos, (_, row) in enumerate(frame.iterrows(), start=1):
        rid = _cell_text(row.get("_rid"))
        if not rid.isdigit() or int(rid) not in parents:
            raise ValueError(f"Riga {pos} di '{set_name}': nessun record con _rid {rid!r} nella griglia")
        by_parent.setdefault(int(rid), []).append((pos, row))

    for index, (orig, rec_out) in parents.items():
        old_set = (orig.get("children") or {}).get(set_name)
        old = {k["child_key"]: k for k in (old_set or [])}
        taken: Set[str] = set(old)
        seen: Set[str] = set()
        rebuilt: List[Dict[str, Any]] = []
        for pos, row in by_parent.get(index, []):
            cid = _cell_text(row.get("_cid"))
            prev_child: Optional[Dict[str, Any]] = None
            if cid:
                if cid not in old:
                    raise ValueError(f"Riga {pos} di '{set_name}': la voce {cid!r} non esiste nel record {index}")
                if cid in seen:
                    raise ValueError(f"Riga {pos} di '{set_name}': la voce {cid!r} compare più di una volta")
                seen.add(cid)
                prev_child = old[cid]
            fields: Dict[str, Any] = {}
            for n, fdef in cdef.fields.items():
                text = _cell_text(row.get(n))
                prev = ((prev_child or {}).get("fields") or {}).get(n)
                # an unchanged cell keeps its previous status and raw value; a manual edit becomes EDITED
                if prev is not None and text == _display(prev):
                    fields[n] = dict(prev)
                else:
                    fields[n] = normalize_field(fdef, text or None, ok_status="EDITED")
            if prev_child is None:
                if is_empty_entry(fields):          # a new row left blank is not a record
                    continue
                key = _new_child_key(taken)
                taken.add(key)
                page_text = _cell_text(row.get("source_page"))
                page: Any = int(page_text) if page_text.isdigit() and int(page_text) > 0 else rec_out.get("source_page")
            else:
                key, page = prev_child["child_key"], prev_child.get("source_page")
            rebuilt.append({"child_key": key, "source_page": page, "fields": fields, "warnings": []})
        if old_set is not None or rebuilt:
            rec_out.setdefault("children", {})[set_name] = rebuilt


def dataframe_to_records(df: pd.DataFrame, original: List[Dict[str, Any]], schema: SchemaDef,
                         child_frames: Optional[Mapping[str, pd.DataFrame]] = None) -> List[Dict[str, Any]]:
    """
    Convert the edited DataFrame back into valid records, re-normalizing every cell and recomputing
    the derived fields.

    A row added by hand (no original behind it) that names one of the original documents inherits that
    document's `source_document_id`, so its deadline is removed together with the document. The id is
    inherited only when the name maps to exactly one upload id; otherwise (unknown name, legacy records
    without an id, or several ids) the row gets no id: the name is never used to guess one.

    `child_frames` (optional, set name -> child grid from `child_records_to_dataframe`) carries the edited child
    records. A set that is not given keeps the children of the original record unchanged; without `child_frames` all
    children are kept. A child row added by hand gets a fresh `child_key`; a child row removed from its grid is removed.
    A record added by hand starts with empty child sets (children are added to it in a later review).
    """
    frames: Dict[str, pd.DataFrame] = dict(child_frames or {})
    for set_name, frame in frames.items():
        if set_name not in schema.children:
            raise ValueError(f"unknown child set '{set_name}' for schema '{schema.name}'")
        if not isinstance(frame, pd.DataFrame):
            raise ValueError(f"child frame '{set_name}' must be a DataFrame")

    ids_by_name = _upload_ids_by_name(original)
    out = []
    parents: Dict[int, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    for _, row in df.iterrows():
        rid = _cell_text(row.get("_rid"))
        orig: Optional[Dict[str, Any]] = (
            original[int(rid)] if rid.isdigit() and int(rid) < len(original) else None
        )
        fields = {}
        for n, fdef in schema.fields.items():
            text = _cell_text(row.get(n))
            prev = ((orig or {}).get("fields") or {}).get(n)

            # an unchanged cell keeps its previous status and raw value
            if prev is not None and text == _display(prev):
                fields[n] = dict(prev)
            else:
                # a manual edit promotes the field status to EDITED
                fields[n] = normalize_field(fdef, text or None, ok_status="EDITED")

        # A record stored before a child set existed keeps its conditions in a flat field that the schema no longer
        # declares. Carry it through unchanged, also after a reviewer has added children: a review save must not drop it
        # silently. Exporters read the flat text only while the record has no `children` key; afterwards it stays in
        # storage as history (ADR 0016). Nothing else outside the schema is kept.
        if orig is not None:
            for set_name, cdef in schema.children.items():
                legacy = (orig.get("fields") or {}).get(set_name)
                if cdef.legacy_flat and isinstance(legacy, dict) and set_name not in fields:
                    fields[set_name] = dict(legacy)

        # deterministic recomputation of formulas (e.g. L/100km) and required-field warnings
        warnings = finalize_record(schema, fields)
        page = (orig or {}).get("source_page")
        src_doc = (orig or {}).get("source_document") or _cell_text(row.get("source_document")) or "manual"

        rec_out: Dict[str, Any] = {
            "source_document": src_doc,
            "source_page": page,
            "fields": fields,
            "warnings": warnings
        }
        # the record keeps its identity through edits, so its deadlines keep their ids and alert history
        record_key = (orig or {}).get("record_key")
        if record_key:
            rec_out["record_key"] = record_key
        # same for the upload identity: without it a reviewed record would fall back to name-based deadline ids
        source_document_id = (orig or {}).get("source_document_id")
        if not source_document_id and orig is None:
            known = ids_by_name.get(src_doc, set())
            if len(known) == 1:
                source_document_id = next(iter(known))       # None when that single entry is a legacy record
        if source_document_id:
            rec_out["source_document_id"] = source_document_id
        if orig is not None and isinstance(orig.get("children"), dict):
            rec_out["children"] = copy.deepcopy(orig["children"])      # kept unless a child grid replaces a set
        elif orig is None and schema.children:
            rec_out["children"] = {name: [] for name in schema.children}
        if orig is not None and rid.isdigit() and int(rid) not in parents:
            parents[int(rid)] = (orig, rec_out)
        out.append(rec_out)

    for set_name, frame in frames.items():
        _rebuild_children(schema, set_name, frame, parents)
    for rec_out in out:
        if isinstance(rec_out.get("children"), dict) and schema.children:
            rec_out["warnings"] = rec_out["warnings"] + finalize_children(schema, rec_out["children"])
    return out
