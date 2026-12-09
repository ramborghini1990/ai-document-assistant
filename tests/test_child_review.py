"""Review round trip of child records (ADR 0016): grid, statuses, keys, rejections that never guess."""
import copy

import pandas as pd
import pytest

from app.extraction.review import child_records_to_dataframe, dataframe_to_records, records_to_dataframe
from child_support import SET, child, original_records, parent, permit_schema

COLUMNS = ["_rid", "_cid", "source_document", "source_page", "testo", "scadenza_testo", "scadenza", "responsabile"]


def _frames(original, schema=None):
    schema = schema or permit_schema()
    return records_to_dataframe(original, schema), {SET: child_records_to_dataframe(original, schema, SET)}


def _save(original, parent_df, child_frames=...):
    schema = permit_schema()
    return dataframe_to_records(parent_df, original, schema, None if child_frames is ... else child_frames)


# ----------------------------------------------------------------------------- the grid
@pytest.mark.offline
def test_child_grid_columns_and_rows():
    original = original_records()
    grid = child_records_to_dataframe(original, permit_schema(), SET)
    assert list(grid.columns) == COLUMNS
    assert grid[["_rid", "_cid"]].values.tolist() == [["0", "c1"], ["0", "c2"], ["1", "c1"]]
    assert grid.loc[0, "testo"] == "Installare il misuratore" and grid.loc[0, "scadenza"] == "2026-12-31"
    assert grid.loc[1, "scadenza"] == "" and grid.loc[1, "scadenza_testo"] == "entro 90 giorni dal rilascio"
    assert grid.loc[0, "source_document"] == "a.pdf" and grid.loc[0, "source_page"] == "4"


@pytest.mark.offline
def test_child_grid_is_empty_for_legacy_records_and_unknown_sets():
    legacy = [parent("12", None)]
    grid = child_records_to_dataframe(legacy, permit_schema(), SET)
    assert grid.empty and list(grid.columns) == COLUMNS
    with pytest.raises(ValueError, match="unknown child set 'nope'"):
        child_records_to_dataframe(legacy, permit_schema(), "nope")


@pytest.mark.offline
def test_flat_schema_grid_columns_unchanged():
    from app.extraction.registry import resolve_schema
    schema = resolve_schema("fuel_expense", "fleet_fuel_expenses")
    assert list(records_to_dataframe([], schema).columns) == ["_rid", "source_document", "source_page", *schema.fields]


# ----------------------------------------------------------------------------- round trips
@pytest.mark.offline
def test_child_grid_round_trip_unchanged_keeps_status_keys_and_warnings():
    original = original_records()
    parent_df, frames = _frames(original)
    saved = _save(original, parent_df, frames)
    assert [r["children"] for r in saved] == [r["children"] for r in original]
    assert [r["warnings"] for r in saved] == [r["warnings"] for r in original]


@pytest.mark.offline
def test_children_none_leaves_children_untouched_and_unaliased():
    original = original_records()
    snapshot = copy.deepcopy(original)
    saved = _save(original, records_to_dataframe(original, permit_schema()))
    assert [r["children"] for r in saved] == [r["children"] for r in snapshot]
    saved[0]["children"][SET][0]["fields"]["testo"]["raw_value"] = "mutated"
    assert original == snapshot                                       # the output never aliases the input


@pytest.mark.offline
def test_legacy_record_without_children_stays_without_children():
    original = [parent("12", None)]
    saved = _save(original, records_to_dataframe(original, permit_schema()))
    assert "children" not in saved[0]


@pytest.mark.offline
def test_child_cell_edit_becomes_edited_and_keeps_child_key_and_page():
    original = original_records()
    parent_df, frames = _frames(original)
    frames[SET].loc[0, "testo"] = "Installare il misuratore fiscale"
    frames[SET].loc[1, "scadenza"] = "31/12/2027"
    kids = _save(original, parent_df, frames)[0]["children"][SET]
    assert [k["child_key"] for k in kids] == ["c1", "c2"] and [k["source_page"] for k in kids] == [4, 1]
    assert kids[0]["fields"]["testo"]["status"] == "EDITED"
    assert kids[0]["fields"]["testo"]["normalized_value"] == "Installare il misuratore fiscale"
    assert kids[0]["fields"]["scadenza"]["status"] == "EXTRACTED"           # untouched cell keeps its status
    assert kids[1]["fields"]["scadenza"] == {"raw_value": "31/12/2027", "normalized_value": "2027-12-31", "status": "EDITED"}


@pytest.mark.offline
def test_child_edit_to_an_unreadable_date_is_uncertain_never_a_guess():
    original = original_records()
    parent_df, frames = _frames(original)
    frames[SET].loc[1, "scadenza"] = "entro 90 giorni"
    fields = _save(original, parent_df, frames)[0]["children"][SET][1]["fields"]
    assert fields["scadenza"] == {"raw_value": "entro 90 giorni", "normalized_value": None, "status": "UNCERTAIN"}


@pytest.mark.offline
def test_child_edit_recomputes_child_and_parent_warnings():
    original = original_records()
    parent_df, frames = _frames(original)
    frames[SET].loc[0, "testo"] = ""
    rec = _save(original, parent_df, frames)[0]
    kid = rec["children"][SET][0]
    assert kid["fields"]["testo"]["status"] == "MISSING" and kid["warnings"] == ["missing_required:testo"]
    assert "missing_required:prescrizioni[c1].testo" in rec["warnings"]


# ----------------------------------------------------------------------------- rows added and deleted
@pytest.mark.offline
def test_child_row_added_gets_a_fresh_key_and_the_page_of_its_record():
    original = original_records()
    parent_df, frames = _frames(original)
    new = {c: "" for c in COLUMNS} | {"_rid": "1", "testo": "Nuova condizione", "scadenza": "2028-01-31"}
    frames[SET] = pd.concat([frames[SET], pd.DataFrame([new])], ignore_index=True)
    kids = _save(original, parent_df, frames)[1]["children"][SET]
    assert [k["child_key"] for k in kids][0] == "c1" and len(kids) == 2
    added = kids[1]
    assert added["child_key"] not in {"c1", "c2"} and added["child_key"].startswith("m")
    assert added["source_page"] == 2                                      # the record's page (record 1 is on page 2)
    assert added["fields"]["testo"]["status"] == "EDITED"
    assert added["fields"]["scadenza"]["normalized_value"] == "2028-01-31"


@pytest.mark.offline
def test_deleting_the_last_child_then_adding_one_never_reuses_its_key():
    original = original_records()
    parent_df, frames = _frames(original)
    frames[SET] = frames[SET].drop(index=1).reset_index(drop=True)        # delete c2, the highest key
    after_delete = _save(original, parent_df, frames)
    assert [k["child_key"] for k in after_delete[0]["children"][SET]] == ["c1"]
    parent_df2, frames2 = _frames(after_delete)
    new = {c: "" for c in COLUMNS} | {"_rid": "0", "testo": "Altra"}
    frames2[SET] = pd.concat([frames2[SET], pd.DataFrame([new])], ignore_index=True)
    key = _save(after_delete, parent_df2, frames2)[0]["children"][SET][1]["child_key"]
    assert key != "c2"
    frames2[SET] = pd.concat([frames2[SET], pd.DataFrame([new])], ignore_index=True)
    keys = [k["child_key"] for k in _save(after_delete, parent_df2, frames2)[0]["children"][SET]]
    assert len(keys) == len(set(keys)) == 3                               # two hand-added rows get two distinct keys


@pytest.mark.offline
def test_a_deleted_child_row_is_removed_and_the_others_keep_their_keys():
    original = original_records()
    parent_df, frames = _frames(original)
    frames[SET] = frames[SET].drop(index=0).reset_index(drop=True)
    saved = _save(original, parent_df, frames)
    assert [k["child_key"] for k in saved[0]["children"][SET]] == ["c2"]
    assert [k["child_key"] for k in saved[1]["children"][SET]] == ["c1"]


@pytest.mark.offline
def test_a_blank_new_child_row_is_dropped_but_a_blanked_existing_child_is_kept():
    original = original_records()
    parent_df, frames = _frames(original)
    blank = {c: "" for c in COLUMNS} | {"_rid": "0"}
    frames[SET] = pd.concat([frames[SET], pd.DataFrame([blank])], ignore_index=True)
    for col in ("testo", "scadenza_testo", "scadenza", "responsabile"):
        frames[SET].loc[2, col] = ""                                       # blank out the existing child of record 1
    saved = _save(original, parent_df, frames)
    assert [k["child_key"] for k in saved[0]["children"][SET]] == ["c1", "c2"]
    kept = saved[1]["children"][SET][0]
    assert kept["child_key"] == "c1" and kept["fields"]["testo"]["status"] == "MISSING"


@pytest.mark.offline
def test_child_order_follows_the_grid_row_order():
    original = original_records()
    parent_df, frames = _frames(original)
    frames[SET] = frames[SET].iloc[[1, 0, 2]].reset_index(drop=True)
    assert [k["child_key"] for k in _save(original, parent_df, frames)[0]["children"][SET]] == ["c2", "c1"]


@pytest.mark.offline
def test_a_row_added_by_hand_has_empty_child_sets_and_no_orphans():
    original = original_records()
    parent_df, frames = _frames(original)
    parent_df = pd.concat([parent_df, pd.DataFrame([{"_rid": "", "source_document": "a.pdf", "source_page": "",
                                                    "numero": "99", "ente": ""}])], ignore_index=True)
    saved = _save(original, parent_df, frames)
    assert len(saved) == 3 and saved[2]["children"] == {SET: []}


# ----------------------------------------------------------------------------- rejections (never guess)
@pytest.mark.offline
@pytest.mark.parametrize("mutate, message", [
    (lambda f: f.__setitem__("_cid", ["c1", "zz", "c1"]), "non esiste nel record"),
    (lambda f: f.__setitem__("_cid", ["c1", "c1", "c1"]), "compare più di una volta"),
    (lambda f: f.__setitem__("_rid", ["", "0", "1"]), "nessun record"),
    (lambda f: f.__setitem__("_rid", ["0", "0", "9"]), "nessun record"),
    (lambda f: f.__setitem__("_rid", ["0", "0", "x"]), "nessun record"),
    (lambda f: f.__setitem__("_cid", ["c1", "c2", "c2"]), "non esiste nel record"),   # c2 belongs to record 0, not record 1
])
def test_inconsistent_child_rows_are_rejected(mutate, message):
    original = original_records()
    parent_df, frames = _frames(original)
    mutate(frames[SET])
    with pytest.raises(ValueError, match=message):
        _save(original, parent_df, frames)


@pytest.mark.offline
def test_child_rows_of_a_record_removed_from_the_parent_grid_are_rejected():
    original = original_records()
    parent_df, frames = _frames(original)
    parent_df = parent_df.drop(index=1).reset_index(drop=True)
    with pytest.raises(ValueError, match="nessun record"):
        _save(original, parent_df, frames)


@pytest.mark.offline
def test_unknown_child_set_and_non_dataframe_are_rejected():
    original = original_records()
    parent_df, frames = _frames(original)
    with pytest.raises(ValueError, match="unknown child set 'altro'"):
        _save(original, parent_df, {"altro": frames[SET]})
    with pytest.raises(ValueError, match="must be a DataFrame"):
        _save(original, parent_df, {SET: [["x"]]})


@pytest.mark.offline
def test_child_frames_on_a_flat_schema_are_rejected():
    from app.extraction.registry import resolve_schema
    schema = resolve_schema("fuel_expense", "fleet_fuel_expenses")
    with pytest.raises(ValueError, match="unknown child set"):
        dataframe_to_records(records_to_dataframe([], schema), [], schema, {"x": pd.DataFrame()})


@pytest.mark.offline
def test_the_parent_deadline_identity_survives_a_child_edit():
    original = original_records()
    parent_df, frames = _frames(original)
    frames[SET].loc[0, "testo"] = "Cambiato"
    saved = _save(original, parent_df, frames)
    assert [r["record_key"] for r in saved] == ["p1-r1", "p2-r1"]
    assert all(r["source_document_id"] == "doc-1" for r in saved)


# ----------------------------------------------------------------------------- legacy flat field (ADR 0016)
def _legacy_record():
    """A permit stored before child sets existed: the conditions are one flat text field, there is no `children` key."""
    rec = parent("12", None)
    rec["fields"][SET] = {"raw_value": "Trasmissione collaudo || entro 60 giorni", "normalized_value":
                          "Trasmissione collaudo || entro 60 giorni", "status": "EXTRACTED"}
    return rec


@pytest.mark.offline
def test_legacy_flat_field_survives_an_unchanged_review_round_trip():
    original = [_legacy_record()]
    schema = permit_schema()
    for frames in (None, {SET: child_records_to_dataframe(original, schema, SET)}):
        saved = dataframe_to_records(records_to_dataframe(original, schema), original, schema, frames)
        assert saved[0]["fields"][SET] == original[0]["fields"][SET]
        assert "children" not in saved[0]
        assert saved == [{**original[0], "warnings": saved[0]["warnings"]}]       # nothing else changed either


@pytest.mark.offline
def test_legacy_flat_field_survives_an_edit_of_another_field_unchanged_and_unaliased():
    original = [_legacy_record()]
    schema = permit_schema()
    df = records_to_dataframe(original, schema)
    df.loc[0, "ente"] = "Provincia"
    saved = dataframe_to_records(df, original, schema)
    assert saved[0]["fields"]["ente"]["status"] == "EDITED"
    assert saved[0]["fields"][SET]["status"] == "EXTRACTED" and "children" not in saved[0]
    saved[0]["fields"][SET]["raw_value"] = "mutated"
    assert original[0]["fields"][SET]["raw_value"] == "Trasmissione collaudo || entro 60 giorni"


@pytest.mark.offline
def test_the_flat_field_is_still_carried_once_the_record_has_children_but_not_without_a_declaration():
    schema = permit_schema()
    with_kids = _legacy_record()
    with_kids["children"] = {SET: [child("c1", "Nuova", "2026-12-31")]}
    saved = dataframe_to_records(records_to_dataframe([with_kids], schema), [with_kids], schema,
                                 {SET: child_records_to_dataframe([with_kids], schema, SET)})
    # the old text is kept as history (exporters read `children` only), so no later save can drop it unaudited
    assert saved[0]["fields"][SET] == with_kids["fields"][SET] and saved[0]["children"] == with_kids["children"]
    import dataclasses
    bare = dataclasses.replace(schema, children={SET: dataclasses.replace(schema.children[SET], legacy_flat=None)})
    legacy = [_legacy_record()]
    assert SET not in dataframe_to_records(records_to_dataframe(legacy, bare), legacy, bare)[0]["fields"]


@pytest.mark.offline
def test_a_row_added_by_hand_does_not_get_a_flat_field_and_other_fields_are_not_carried():
    original = [_legacy_record()]
    original[0]["fields"]["campo_rimosso"] = {"raw_value": "x", "normalized_value": "x", "status": "EXTRACTED"}
    schema = permit_schema()
    df = records_to_dataframe(original, schema)
    df = pd.concat([df, pd.DataFrame([{**{c: "" for c in df.columns}, "source_document": "a.pdf", "numero": "99"}])],
                   ignore_index=True)
    saved = dataframe_to_records(df, original, schema)
    assert SET not in saved[1]["fields"] and saved[1]["children"] == {SET: []}
    assert "campo_rimosso" not in saved[0]["fields"]           # only a declared legacy field is carried, nothing else
