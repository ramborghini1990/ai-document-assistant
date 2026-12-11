"""SQLite -> PostgreSQL migration, pure part (ADR 0005): what is copied, what blocks it, and how a source row compares
with the target.

Rows are plain dicts keyed by column name, in one portable shape for both sides: page text is `str` under `text`,
`deadlines.active` is `bool`, everything else is the stored value. Nothing is recomputed, repaired or guessed. An
`Issue` names a table, a row key (ids and key columns) and column names, never any other stored value.
"""
from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from app.domain.alerts import DeliveryState
from app.domain.jobs import TERMINAL_STATUSES, JobStatus
from app.domain.models import FieldValue, Record
from app.storage import prepare

Row = Dict[str, Any]
Rows = Mapping[str, Sequence[Mapping[str, Any]]]

TEXT, PAGE_TEXT, INT4, INT8, FLAG = "text", "page_text", "int4", "int8", "flag"
_INT_BITS = {INT4: 31, INT8: 63}


@dataclass(frozen=True)
class Column:
    name: str
    kind: str = TEXT
    nullable: bool = False


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: Tuple[Column, ...]
    key: Tuple[str, ...]


def _spec(name: str, key: str, columns: str) -> TableSpec:
    """`columns` is a space-separated list of `name[:kind][?]`; `?` marks a nullable column."""
    out: List[Column] = []
    for item in columns.split():
        body = item.rstrip("?")
        column, _, kind = body.partition(":")
        out.append(Column(column, kind or TEXT, item.endswith("?")))
    return TableSpec(name, tuple(out), tuple(key.split()))


#: Dependency order: a row's parents are always in an earlier table.
TABLES: Tuple[TableSpec, ...] = (
    _spec("users", "tenant_id id", "tenant_id id created_at"),
    _spec("documents", "id", "id tenant_id user_id filename uploaded_at removed_at?"),
    _spec("document_pages", "document_id page_index",
          "tenant_id document_id page_index:int4 page_number:int8 text:page_text extra_json"),
    _spec("extraction_results", "document_id schema_name",
          "tenant_id document_id schema_name module_id? errors_json? processed_json? saved_at"),
    _spec("extraction_records", "id",
          "id tenant_id document_id schema_name position:int4 record_key? source_page:int8? record_json"),
    _spec("review_events", "id",
          "id tenant_id document_id module_id? schema_name record_key? source_page:int8? field_name old_json? new_json "
          "reviewer_id reviewed_at reason?"),
    _spec("deadlines", "id",
          "id tenant_id module_id schema_name field_name description due_date thresholds source_document? "
          "source_page:int8? source_document_id? active:flag created_at"),
    _spec("jobs", "id",
          "id tenant_id kind status requested_by params_json progress_done:int8 progress_total:int8 result_json? "
          "error_code? error_message? created_at started_at? heartbeat_at? finished_at?"),
    _spec("company_profile", "tenant_id",
          "tenant_id company_name vat_number? address? rsga_name? technical_director? updated_at?"),
    _spec("conversations", "id", "id tenant_id user_id document_id? created_at?"),
    _spec("messages", "id", "id tenant_id conversation_id role content:page_text created_at?"),
    _spec("alert_recipients", "id", "id tenant_id channel address active:flag"),
    _spec("alert_log", "id",
          "id tenant_id deadline_id due_date threshold_days:int8 channel recipient status error? sent_at?"),
    _spec("alert_outbox", "id",
          "id tenant_id deadline_id due_date threshold_days:int8 channel recipient status claim_token? claimed_at? "
          "attempts:int8 last_error? created_at updated_at"),
    _spec("kpi_snapshots", "tenant_id month",
          "tenant_id month taken_on active_count:int8 overdue_count:int8 due_soon_count:int8"),
    _spec("erasure_ledger", "id", "id tenant_id subject_kind alias requested_by erased_at counts_json"),
    _spec("model_usage", "tenant_id period kind", "tenant_id period kind used:int8"),
)
SPECS: Mapping[str, TableSpec] = {t.name: t for t in TABLES}
#: `page_text` columns, where NUL is allowed: table -> (portable name, name of the UTF-8 `BYTEA` column in PostgreSQL).
BYTEA_COLUMNS: Mapping[str, Tuple[str, str]] = {
    "document_pages": ("text", "text_utf8"), "messages": ("content", "content_utf8")}

#: Tables compared as whole sets: table -> (parent table, columns that identify one set).
_SETS: Mapping[str, Tuple[str, Tuple[str, ...]]] = {
    "document_pages": ("documents", ("id",)),
    "extraction_records": ("extraction_results", ("document_id", "schema_name")),
}
#: A second uniqueness besides the key: table -> (columns, which rows it covers). A target row that holds the same
#: values under another key is a conflict.
_UNIQUE: Mapping[str, Tuple[Tuple[str, ...], Callable[[Mapping[str, Any]], bool]]] = {
    "alert_recipients": (("tenant_id", "channel", "address"), lambda row: True),
    "alert_log": (("tenant_id", "deadline_id", "due_date", "threshold_days", "channel", "recipient"),
                  lambda row: bool(row["status"] == "sent")),
    "alert_outbox": (("tenant_id", "deadline_id", "due_date", "threshold_days", "channel", "recipient"),
                     lambda row: True),
}
_SET_COLUMNS: Mapping[str, Tuple[str, ...]] = {
    "document_pages": ("document_id",), "extraction_records": ("document_id", "schema_name")}


@dataclass(frozen=True)
class Issue:
    table: str
    key: str
    code: str
    columns: Tuple[str, ...] = ()


@dataclass(frozen=True)
class SourcePlan:
    """The rows to copy, per table, and what the source alone says about them. With `problems` nothing is copied."""

    rows: Mapping[str, Tuple[Row, ...]]
    problems: Tuple[Issue, ...]
    warnings: Tuple[Issue, ...]
    users_without_activity: int
    active_jobs: int


@dataclass(frozen=True)
class Lookup:
    """What to read from the target for one table, and as which tenants: the target shows a transaction the rows of
    one tenant at a time (ADR 0010)."""

    ids: Tuple[str, ...] = ()
    document_ids: Tuple[str, ...] = ()
    scope: Tuple[str, ...] = ()              # tables in `_UNIQUE`: rows that could collide under another key
    tenants: Tuple[str, ...] = ()            # every tenant of the source


@dataclass(frozen=True)
class Comparison:
    to_insert: Mapping[str, Tuple[Row, ...]]
    identical: Mapping[str, int]
    conflicts: Tuple[Issue, ...]
    warnings: Tuple[Issue, ...]


# ----------------------------------------------------------------------------- source checks
def _key_text(spec: TableSpec, row: Mapping[str, Any]) -> str:
    return "/".join(str(row.get(c)) for c in spec.key)


def _shape_problems(spec: TableSpec, key: str, row: Mapping[str, Any]) -> List[Issue]:
    """Values PostgreSQL cannot hold exactly as given."""
    found: List[Issue] = []

    def add(code: str, column: str) -> None:
        found.append(Issue(spec.name, key, code, (column,)))

    for column in spec.columns:
        value = row.get(column.name)
        if column.name == "tenant_id":
            if value is None:
                add("missing_tenant", column.name)
                continue
            if isinstance(value, str) and not value.strip():
                add("blank_tenant", column.name)
                continue
        if value is None:
            if not column.nullable:
                add("missing_value", column.name)
        elif column.kind in (TEXT, PAGE_TEXT):
            if not isinstance(value, str):
                add("wrong_type", column.name)
            elif column.kind == TEXT and "\x00" in value:
                add("nul_character", column.name)
        elif isinstance(value, bool) or not isinstance(value, int):
            add("wrong_type", column.name)
        elif column.kind == FLAG:
            if value not in (0, 1):
                add("wrong_type", column.name)
        elif not -(2 ** _INT_BITS[column.kind]) <= value < 2 ** _INT_BITS[column.kind]:
            add("out_of_range", column.name)
    return found


def _object(value: Any) -> None:
    if not isinstance(value, dict):
        raise ValueError("not an object")


def _list(value: Any) -> None:
    if not isinstance(value, list):
        raise ValueError("not a list")


def _job_status(value: str) -> None:
    JobStatus(value)


def _delivery_state(value: str) -> None:
    DeliveryState(value)


# table -> column -> (the value is JSON text, validator). The validators are the strict readers of the repositories;
# the text itself is never re-serialised.
_CONTENT: Mapping[str, Mapping[str, Tuple[bool, Callable[[Any], object]]]] = {
    "document_pages": {"extra_json": (True, _object)},
    "extraction_results": {"errors_json": (True, _object), "processed_json": (True, _list)},
    "extraction_records": {"record_json": (True, Record.from_dict)},
    "review_events": {"old_json": (True, FieldValue.from_dict), "new_json": (True, FieldValue.from_dict)},
    "deadlines": {"thresholds": (True, lambda v: prepare.thresholds("deadline", v))},
    "jobs": {"status": (False, _job_status), "params_json": (True, _object), "result_json": (True, _object)},
    "erasure_ledger": {"counts_json": (True, _object)},
    "alert_outbox": {"status": (False, _delivery_state)},
    "kpi_snapshots": {"month": (False, prepare.month), "taken_on": (False, prepare.observation_day)},
    "model_usage": {"period": (False, prepare.usage_period)},
}


def _content_problems(table: str, key: str, row: Mapping[str, Any]) -> List[Issue]:
    found: List[Issue] = []
    for column, (is_json, check) in _CONTENT.get(table, {}).items():
        value = row[column]
        if value is None:
            continue
        if is_json:
            try:
                value = json.loads(value)
            except ValueError:
                found.append(Issue(table, key, "invalid_json", (column,)))
                continue
        try:
            check(value)
        except (ValueError, TypeError):
            found.append(Issue(table, key, "invalid_content", (column,)))
    if table == "extraction_records" and not found:
        if json.loads(row["record_json"]).get("source_document_id") != row["document_id"]:
            found.append(Issue(table, key, "other_document_id", ("record_json",)))
    return found


#: Links without a foreign key in PostgreSQL: table -> (column, the table it names).
_LINKS: Mapping[str, Tuple[str, str]] = {
    "deadlines": ("source_document_id", "documents"), "conversations": ("document_id", "documents"),
    "alert_log": ("deadline_id", "deadlines"), "alert_outbox": ("deadline_id", "deadlines")}
#: Tables whose tenant a child or a link is checked against, by their `id`.
_OWNERS: Tuple[str, ...] = ("documents", "deadlines", "conversations")


def _parent_problems(table: str, key: str, row: Mapping[str, Any],
                     owners: Mapping[str, Mapping[Any, Any]]) -> List[Issue]:
    if table in _LINKS:
        # a missing target is legacy data and is copied as stored, a target of another tenant is not
        column, target = _LINKS[table]
        linked = row[column]
        owner = None if linked is None else owners[target].get(linked)
        if isinstance(owner, str) and owner != row["tenant_id"]:
            return [Issue(table, key, "tenant_mismatch", (column,))]
        return []
    if table in ("document_pages", "extraction_results", "review_events"):
        parents, parent_key = owners["documents"], row["document_id"]
    elif table == "extraction_records":
        parents, parent_key = owners["extraction_results"], (row["document_id"], row["schema_name"])
    elif table == "messages":
        parents, parent_key = owners["conversations"], row["conversation_id"]
    else:
        return []
    if parent_key not in parents:
        return [Issue(table, key, "orphan")]
    tenant = parents[parent_key]
    if isinstance(tenant, str) and tenant != row["tenant_id"]:
        return [Issue(table, key, "tenant_mismatch", ("tenant_id",))]
    return []


def _user_rows(source: Rows, default_tenant: str) -> Tuple[List[Row], List[Issue], int]:
    """The SQLite `users` table has no tenant: a user gets one row per tenant of its documents, jobs and conversations,
    and the default tenant (ADR-012) when it has none. Problems name the row number: a user id may be caller-supplied."""
    activity: Dict[Any, Set[Any]] = {}
    for table, column in (("documents", "user_id"), ("jobs", "requested_by"), ("conversations", "user_id")):
        for row in source.get(table, ()):
            activity.setdefault(row.get(column), set()).add(row.get("tenant_id"))
    spec = SPECS["users"]
    out: List[Row] = []
    problems: List[Issue] = []
    idle = 0
    for number, user in enumerate(source.get("users", ()), start=1):
        found = _shape_problems(spec, f"row {number}", {**user, "tenant_id": default_tenant})
        if found:
            problems.extend(found)
            continue
        seen = activity.get(user["id"])
        if seen is None:
            idle += 1
            tenants = [default_tenant]
        else:
            tenants = sorted(t for t in seen if isinstance(t, str) and t.strip())
        out.extend({"tenant_id": t, "id": user["id"], "created_at": user["created_at"]} for t in tenants)
    return out, problems, idle


def build_plan(source: Rows, default_tenant: str) -> SourcePlan:
    """Check the whole source and shape it for the target. `source` holds the SQLite rows of every table in `TABLES`
    (the `users` rows have no `tenant_id`)."""
    users, problems, idle = _user_rows(source, default_tenant)
    warnings: List[Issue] = []
    known_users = {u.get("id") for u in source.get("users", ())}
    owners: Dict[str, Dict[Any, Any]] = {
        name: {r.get("id"): r.get("tenant_id") for r in source.get(name, ())} for name in _OWNERS}
    owners["extraction_results"] = {(r.get("document_id"), r.get("schema_name")): r.get("tenant_id")
                                    for r in source.get("extraction_results", ())}
    out: Dict[str, Tuple[Row, ...]] = {"users": tuple(users)}
    for spec in TABLES[1:]:
        kept: List[Row] = []
        for raw in source.get(spec.name, ()):
            key = _key_text(spec, raw)
            row: Row = {c.name: raw.get(c.name) for c in spec.columns}
            found = _shape_problems(spec, key, row)
            if not found:
                found = _content_problems(spec.name, key, row) + _parent_problems(spec.name, key, row, owners)
                if spec.name in ("documents", "conversations") and row["user_id"] not in known_users:
                    found.append(Issue(spec.name, key, "user_missing", ("user_id",)))
            if found:
                problems.extend(found)
                continue
            for column in spec.columns:
                if column.kind == FLAG:
                    row[column.name] = bool(row[column.name])
            if spec.name == "deadlines":
                try:
                    prepare.iso_date("deadline", row["due_date"])
                except ValueError:
                    warnings.append(Issue(spec.name, key, "due_date_not_iso", ("due_date",)))
            kept.append(row)
        out[spec.name] = tuple(kept)
    active = sum(1 for j in out["jobs"] if JobStatus(j["status"]) not in TERMINAL_STATUSES)
    return SourcePlan(rows=out, problems=tuple(problems), warnings=tuple(warnings),
                      users_without_activity=idle, active_jobs=active)


# ----------------------------------------------------------------------------- comparison with the target
def _unique(values: Sequence[str]) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _tenants(plan: SourcePlan) -> Tuple[str, ...]:
    return tuple(sorted({str(row["tenant_id"]) for rows in plan.rows.values() for row in rows}))


def lookup(plan: SourcePlan, table: str) -> Lookup:
    return dataclasses.replace(_wanted(plan, table), tenants=_tenants(plan))


def _wanted(plan: SourcePlan, table: str) -> Lookup:
    rows = plan.rows[table]
    if table == "document_pages":                      # every source document: a target-only page must be seen too
        return Lookup(document_ids=_unique([d["id"] for d in plan.rows["documents"]]))
    if table == "extraction_results":
        return Lookup(document_ids=_unique([r["document_id"] for r in rows]))
    if table == "extraction_records":
        return Lookup(ids=_unique([r["id"] for r in rows]),
                      document_ids=_unique([r["document_id"] for r in plan.rows["extraction_results"]]))
    if table in _UNIQUE:
        other = "tenant_id" if table == "alert_recipients" else "deadline_id"
        return Lookup(ids=_unique([r["id"] for r in rows]), scope=_unique([r[other] for r in rows]))
    column = "tenant_id" if table in ("company_profile", "kpi_snapshots", "model_usage") else "id"    # rows keyed by their tenant
    return Lookup(ids=_unique([r[column] for r in rows]))


def _key(spec: TableSpec, row: Mapping[str, Any]) -> Tuple[Any, ...]:
    return tuple(row[c] for c in spec.key)


def _differing(spec: TableSpec, ours: Mapping[str, Any], theirs: Mapping[str, Any]) -> Tuple[str, ...]:
    return tuple(c.name for c in spec.columns if ours[c.name] != theirs[c.name])


class _Tally:
    def __init__(self) -> None:
        self.to_insert: Dict[str, List[Row]] = {t.name: [] for t in TABLES}
        self.identical: Dict[str, int] = {t.name: 0 for t in TABLES}
        self.conflicts: List[Issue] = []
        self.warnings: List[Issue] = []


def _compare_rows(spec: TableSpec, rows: Sequence[Row], existing: Sequence[Mapping[str, Any]], tally: _Tally) -> None:
    found = {_key(spec, r): r for r in existing}
    # a user is named by its source row, never by its id; one source row can become several target rows
    source_row = {ident: n for n, ident in enumerate(dict.fromkeys(r.get("id") for r in rows), start=1)}
    for row in rows:
        other = found.get(_key(spec, row))
        if other is None:
            tally.to_insert[spec.name].append(row)
            continue
        columns = _differing(spec, row, other)
        if not columns:
            tally.identical[spec.name] += 1
        elif spec.name == "users":                    # the id is the whole identity; the time of registration is not
            tally.identical[spec.name] += 1
            tally.warnings.append(Issue(spec.name, f"row {source_row[row['id']]}", "created_at_differs", columns))
        elif "tenant_id" in columns:
            tally.conflicts.append(Issue(spec.name, _key_text(spec, row), "other_tenant"))
        else:
            tally.conflicts.append(Issue(spec.name, _key_text(spec, row), "differs", columns))


def _compare_unique(spec: TableSpec, rows: Sequence[Row], existing: Sequence[Mapping[str, Any]],
                    tally: _Tally) -> None:
    columns, covered = _UNIQUE[spec.name]
    taken = {tuple(r[c] for c in columns): _key(spec, r) for r in existing if covered(r)}
    for row in rows:
        if covered(row) and taken.get(tuple(row[c] for c in columns), _key(spec, row)) != _key(spec, row):
            tally.conflicts.append(Issue(spec.name, _key_text(spec, row), "already_stored"))


def _compare_sets(spec: TableSpec, plan: SourcePlan, existing: Sequence[Mapping[str, Any]], tally: _Tally) -> None:
    """Pages of a document and records of a result are replaced as a whole by the repositories, so a set that differs
    in any way is a conflict: adding the missing rows would merge two versions."""
    parent_table, parent_columns = _SETS[spec.name]
    set_columns = _SET_COLUMNS[spec.name]

    def group(row: Mapping[str, Any], columns: Tuple[str, ...]) -> Tuple[Any, ...]:
        return tuple(row[c] for c in columns)

    ours: Dict[Tuple[Any, ...], List[Row]] = {group(p, parent_columns): [] for p in plan.rows[parent_table]}
    tenants = {group(p, parent_columns): p["tenant_id"] for p in plan.rows[parent_table]}
    for row in plan.rows[spec.name]:
        ours.setdefault(group(row, set_columns), []).append(row)
    theirs: Dict[Tuple[Any, ...], List[Mapping[str, Any]]] = {}
    for other in existing:
        theirs.setdefault(group(other, set_columns), []).append(other)
    elsewhere = {_key(spec, r): group(r, set_columns) for r in existing}

    for name, rows in ours.items():
        label = "/".join(str(part) for part in name)
        for row in rows:
            if elsewhere.get(_key(spec, row), name) != name:
                tally.conflicts.append(Issue(spec.name, _key_text(spec, row), "id_in_use"))
        present = theirs.get(name, [])
        if not present:
            tally.to_insert[spec.name].extend(r for r in rows if _key(spec, r) not in elsewhere)
        elif {_key(spec, r): dict(r) for r in present} == {_key(spec, r): r for r in rows}:
            tally.identical[spec.name] += len(rows)
        else:
            foreign = any(r["tenant_id"] != tenants.get(name, r["tenant_id"]) for r in present)
            tally.conflicts.append(Issue(spec.name, label, "other_tenant" if foreign else "set_differs"))


def compare(plan: SourcePlan, existing: Rows) -> Comparison:
    """Add-only classification: a missing row is to be inserted, an identical one is skipped, anything else is a
    conflict. `existing` holds the target rows selected by `lookup` (a missing table means no rows)."""
    tally = _Tally()
    for spec in TABLES:
        found = existing.get(spec.name, ())
        if spec.name in _SETS:
            _compare_sets(spec, plan, found, tally)
        else:
            _compare_rows(spec, plan.rows[spec.name], found, tally)
        if spec.name in _UNIQUE:
            _compare_unique(spec, plan.rows[spec.name], found, tally)
    return Comparison(to_insert={t: tuple(r) for t, r in tally.to_insert.items()}, identical=dict(tally.identical),
                      conflicts=tuple(tally.conflicts), warnings=tuple(tally.warnings))


def verify(plan: SourcePlan, inserted: Comparison, existing: Rows) -> Tuple[Issue, ...]:
    """After the inserts, every source row must be in the target and every inserted row exactly as given."""
    after = compare(plan, existing)
    found: List[Issue] = list(after.conflicts)
    for spec in TABLES:
        found.extend(Issue(spec.name, _verify_label(spec, r), "not_stored") for r in after.to_insert[spec.name])
        stored = {_key(spec, r): r for r in existing.get(spec.name, ())}
        for row in inserted.to_insert[spec.name]:
            other: Optional[Mapping[str, Any]] = stored.get(_key(spec, row))
            if other is not None and _differing(spec, row, other):
                found.append(Issue(spec.name, _verify_label(spec, row), "stored_differently",
                                   _differing(spec, row, other)))
    return tuple(found)


def _verify_label(spec: TableSpec, row: Mapping[str, Any]) -> str:
    return str(row["tenant_id"]) if spec.name == "users" else _key_text(spec, row)
