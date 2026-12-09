import json
import re
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from app.extraction.calculators import compute_value, compute_expiry_date
from app.extraction.normalizer import count_standalone_numbers, normalize_date, normalize_number, normalize_plate
from app.extraction.registry import FieldDef, SchemaDef, get_module, resolve_schema

def generate_structured_json(prompt: str, system_instruction: str = "", max_attempts: int = 4,
                             model: Optional[str] = None) -> str:
    """Model call, resolved lazily so importing this module (e.g. for `finalize_record`) never loads the model SDK."""
    from app.ai.gemini import generate_structured_json as _generate
    return _generate(prompt, system_instruction=system_instruction, max_attempts=max_attempts, model=model)


_NULL_TOKENS = {"null", "none", "", "-", "n/a"}
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_DATE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def normalize_field(fdef: FieldDef, raw_value: Any, ok_status: str = "EXTRACTED") -> Dict[str, Any]:
    """Deterministic per-field normalization driven by the declared type in JSON schema."""
    if isinstance(raw_value, list):
        raw_value = "\n".join(str(x) for x in raw_value if x is not None)
    if raw_value is None or str(raw_value).strip().lower() in _NULL_TOKENS:
        return {"raw_value": None, "normalized_value": None, "status": "MISSING"}

    raw = str(raw_value).strip()
    norm: Union[str, float, None]
    if fdef.type == "date":
        norm = normalize_date(raw)
        if not _valid_iso_date(norm):
            return {"raw_value": raw, "normalized_value": None, "status": "UNCERTAIN"}
    elif fdef.type == "number":
        if count_standalone_numbers(raw) > 1:
            # several figures in one value (e.g. 'IVA 22% su 1.234,00'): never pick one, a human decides
            return {"raw_value": raw, "normalized_value": None, "status": "UNCERTAIN"}
        norm = normalize_number(raw)
        if norm is None:
            return {"raw_value": raw, "normalized_value": None, "status": "UNCERTAIN"}
    elif fdef.type == "plate":
        norm = normalize_plate(raw)
    else:
        norm = raw

    return {"raw_value": raw, "normalized_value": norm, "status": ok_status}


def apply_computed(schema: SchemaDef, fields: Dict[str, Any]) -> None:
    numbers = {n: fields.get(n, {}).get("normalized_value") for n in schema.fields}
    for cname, cdef in schema.computed.items():
        value = compute_value(cdef, numbers)
        if value is None:
            fields[cname] = {"raw_value": None, "normalized_value": None, "status": "MISSING"}
        else:
            fields[cname] = {
                "raw_value": f"{value} {cdef.unit}".strip(),
                "normalized_value": value,
                "status": "CALCULATED"
            }


def apply_derived_dates(schema: SchemaDef, fields: Dict[str, Any]) -> List[str]:
    warns = []
    for target, d in schema.derived.items():
        # مقدار چاپ‌شده یا ویرایش دستی هرگز overwrite نمی‌شود
        if (fields.get(target) or {}).get("status") in ("EXTRACTED", "EDITED", "UNCERTAIN"):
            continue
        base = fields.get(d.base_field) or {}
        base_iso = base.get("normalized_value") if base.get("status") in ("EXTRACTED", "EDITED") else None
        text = " ".join(
            str((fields.get(f) or {}).get("normalized_value") or (fields.get(f) or {}).get("raw_value") or "")
            for f in d.text_fields
        )
        res = compute_expiry_date(base_iso, text, d.rules, d.default_months)
        if res.iso_date:
            fields[target] = {
                "raw_value": f"{res.iso_date} ({res.months} mesi · {res.rule_id})",
                "normalized_value": res.iso_date,
                "status": "CALCULATED",
            }
        else:
            fields[target] = {"raw_value": None, "normalized_value": None, "status": "MISSING"}
            if res.reason in ("ambiguous", "no_rule"):
                warns.append(f"derived_{res.reason}:{target}")
    return warns


def required_warnings(schema: SchemaDef, fields: Dict[str, Any]) -> List[str]:
    out = []
    for n in schema.required:
        st = fields.get(n, {}).get("status")
        if st == "MISSING":
            out.append(f"missing_required:{n}")
        elif st == "UNCERTAIN":
            out.append(f"uncertain_required:{n}")
    return out


def finalize_record(schema: SchemaDef, fields: Dict[str, Any]) -> List[str]:
    apply_computed(schema, fields)
    derived_warns = apply_derived_dates(schema, fields)
    return required_warnings(schema, fields) + derived_warns


def is_empty_entry(fields: Dict[str, Any]) -> bool:
    return all(f.get("status") == "MISSING" for f in fields.values())


def _child_warnings(cdef: Any, fields: Dict[str, Any]) -> List[str]:
    out = []
    for n in cdef.required:
        st = (fields.get(n) or {}).get("status")
        if st == "MISSING":
            out.append(f"missing_required:{n}")
        elif st == "UNCERTAIN":
            out.append(f"uncertain_required:{n}")
    return out


def finalize_children(schema: SchemaDef, children: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    """Recompute the warnings of every child in place (a review edit may have changed a required value) and return
    them qualified for the parent record: `missing_required:<set>[<child_key>].<field>`. Children have no computed or
    derived fields, so nothing else is recomputed."""
    parent: List[str] = []
    for set_name, cdef in schema.children.items():
        for child in children.get(set_name) or []:
            child["warnings"] = _child_warnings(cdef, child.get("fields") or {})
            parent.extend(f"{w.split(':', 1)[0]}:{set_name}[{child['child_key']}].{w.split(':', 1)[1]}"
                          for w in child["warnings"])
    return parent


def normalize_children(schema: SchemaDef, raw_children: Any,
                       parent_page: int) -> Dict[str, List[Dict[str, Any]]]:
    """Deterministic normalization of the child sets the model returned (ADR 0016).

    Every declared set is present in the result, empty when the model returned nothing usable; a set the schema does
    not declare, a field it does not declare and an entry that is not an object are ignored. An entry whose every field
    is missing is dropped. `child_key` is `c<n>` by position among the kept entries and is assigned once. A child's own
    page is used when valid, else the record's page."""
    raw_sets = raw_children if isinstance(raw_children, dict) else {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for set_name, cdef in schema.children.items():
        entries = raw_sets.get(set_name)
        kept: List[Dict[str, Any]] = []
        for item in entries if isinstance(entries, list) else []:
            if not isinstance(item, dict):
                continue
            raw_fields = item.get("fields")
            raw_fields = raw_fields if isinstance(raw_fields, dict) else {}
            fields: Dict[str, Any] = {}
            for n, fdef in cdef.fields.items():
                raw_item = raw_fields.get(n)
                raw = raw_item.get("raw_value") if isinstance(raw_item, dict) else raw_item
                fields[n] = normalize_field(fdef, raw)
            if is_empty_entry(fields):
                continue
            try:
                page = int(item.get("source_page") or 0)
            except (TypeError, ValueError):
                page = 0
            kept.append({"child_key": f"c{len(kept) + 1}", "source_page": page if page > 0 else parent_page,
                         "fields": fields, "warnings": _child_warnings(cdef, fields)})
        out[set_name] = kept
    return out


def _children_prompt_parts(schema: SchemaDef) -> Tuple[str, str]:
    """(spec block, per-record JSON shape suffix) of the child sets; both empty for a flat schema."""
    if not schema.children:
        return "", ""
    spec = {
        name: {"description": c.description,
               "fields": {n: f"{f.type} - {f.description}" for n, f in c.fields.items()}}
        for name, c in schema.children.items()
    }
    block = ("\nCHILD RECORD SETS (line items of each record, each with its own fields):\n"
             f"{json.dumps(spec, indent=2, ensure_ascii=False)}\n"
             "For each child set return ONE entry per line item, in document order, with the same 'raw_value' rules as "
             "above. Never merge two line items and never split one; set the entry's own 'source_page'. Return an "
             "empty list when the document has none.\n")
    shape = ', "children": {"<child_set>": [{"source_page": <integer>, "fields": {"<child_field>": {"raw_value": <string or null>}}}]}'
    return block, shape


def _build_prompt(schema: SchemaDef, pages: List[Dict[str, Any]], doc_name: str) -> str:
    fields_spec = {n: f"{f.type} - {f.description}" for n, f in schema.fields.items()}
    children_block, children_shape = _children_prompt_parts(schema)
    corpus = "\n\n".join(
        f"--- [PAGINA {p.get('page_number', 1)}] ---\n{p['text'].strip()}"
        for p in pages if p.get("text", "").strip()
    )
    return f"""
TARGET EXTRACTION SCHEMA: '{schema.name.upper()}'
DESCRIPTION: {schema.description}
SOURCE DOCUMENT: {doc_name}

FIELDS TO EXTRACT:
{json.dumps(fields_spec, indent=2, ensure_ascii=False)}
{children_block}
MANDATORY RULES:
1. Identify every valid record matching this schema.
2. Put the exact textual value as found in the text into 'raw_value'. Copy dates and numbers EXACTLY as written; never reformat, convert or compute.
3. Set 'source_page' (integer) to the page where the record was found.
4. If a field is not present, set 'raw_value' to null.
5. Return a valid JSON object matching this structure:
{{
  "records": [
    {{"source_page": <integer>, "fields": {{"<field_name>": {{"raw_value": <string or null>}}}}{children_shape}}}
  ]
}}

DOCUMENT CONTEXT:
{corpus}
""".strip()


def extract_structured_data(pages: List[Dict[str, Any]], schema_name: str = "scadenziario",
                            module_id: Optional[str] = None, source_document: str = "",
                            source_document_id: Optional[str] = None) -> Dict[str, Any]:
    """Extract the records of one document. `source_document` is the display name; the optional
    `source_document_id` is the identity of the upload and is stamped on every record (never invented)."""
    if source_document_id is not None and not source_document_id.strip():
        raise ValueError("source_document_id must be a non-empty string when given.")
    schema = resolve_schema(schema_name, module_id)
    module = get_module(schema.module_id)
    base = {"schema": schema.name, "module_id": module.module_id}

    if not pages:
        return {**base, "total_records": 0, "records": []}

    raw_json = generate_structured_json(
        _build_prompt(schema, pages, source_document or "n/a"),
        system_instruction=module.system_prompt,
        model=getattr(module, "model", None)
    )

    try:
        data = json.loads(raw_json)
    except Exception as e:
        raise ValueError(f"Failed to parse model JSON extraction output: {e}")

    records = []
    per_page: Dict[int, int] = {}
    for rec in data.get("records") or []:
        raw_fields = rec.get("fields") or {}
        fields = {}
        for n, fdef in schema.fields.items():
            item = raw_fields.get(n)
            raw = item.get("raw_value") if isinstance(item, dict) else item
            fields[n] = normalize_field(fdef, raw)

        warnings = finalize_record(schema, fields)
        try:
            page = int(rec.get("source_page") or 1)
        except (TypeError, ValueError):
            page = 1
        children = normalize_children(schema, rec.get("children"), page) if schema.children else None
        if children is not None:
            warnings = warnings + finalize_children(schema, children)

        # Stable identity of the record inside this document, independent of its field values:
        # page + position among the records the model returned for that page. Review edits keep it.
        per_page[page] = per_page.get(page, 0) + 1
        record: Dict[str, Any] = {
            "source_document": source_document,
            "source_page": page,
            "record_key": f"p{page}-r{per_page[page]}",
            "fields": fields,
            "warnings": warnings
        }
        if children is not None:
            record["children"] = children
        if source_document_id is not None:
            record["source_document_id"] = source_document_id
        records.append(record)

    return {**base, "total_records": len(records), "records": records}


def extract_for_documents(pages_by_document: Dict[str, List[Dict[str, Any]]], schema_name: str,
                          module_id: Optional[str] = None,
                          on_progress: Optional[Callable[[int, int, str, Optional[str]], None]] = None,
                          document_ids: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """One call per document: keeps page numbers unambiguous; one failing file never stops the batch.

    `on_progress(done, total, document, error_or_None)` (optional) is called after each document, from the calling thread.
    `document_ids` (optional) maps each display name to its upload id; when given it must cover every document.
    """
    if document_ids is not None:
        missing = [d for d in pages_by_document if d not in document_ids]
        if missing:
            raise ValueError(f"document_ids is missing an id for: {', '.join(missing)}")
    merged: Dict[str, Any] = {"schema": schema_name, "module_id": module_id, "records": [], "errors": {}}
    total = len(pages_by_document)
    for done, (doc_name, pages) in enumerate(pages_by_document.items(), start=1):
        err: Optional[str] = None
        try:
            if document_ids is None:
                res = extract_structured_data(pages, schema_name, module_id, source_document=doc_name)
            else:
                res = extract_structured_data(pages, schema_name, module_id, source_document=doc_name,
                                              source_document_id=document_ids[doc_name])
            merged["module_id"] = res["module_id"]
            merged["records"].extend(res["records"])
        except Exception as e:
            err = str(e)
            merged["errors"][doc_name] = err
        if on_progress:
            on_progress(done, total, doc_name, err)

    merged["total_records"] = len(merged["records"])
    return merged
