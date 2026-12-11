"""Streamlit presentation layer (ADR 0001, Prep Step 5).

Reads widgets, calls `app.services.*`, renders the result. Documents, page text, extraction and review results and
deadlines live in the repositories behind the services; `st.session_state` keeps only what belongs to this browser
session: the ids of its documents, the user / conversation ids, widget choices and the last generated report.

The caller signs in first (`app/ui/sign_in.py`, ADR 0013). An action the role does not have is not rendered, and its
service call sits under the same condition.
"""
import html
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import streamlit as st
import pandas as pd
from typing import List, Optional
from PIL import Image

FAVICON_PATH = Path(__file__).resolve().parent / "assets" / "favicon.png"
from app.ui.theme import (
    inject_custom_css,
    MetricCard,
    render_metric_cards,
    render_stat_chips,
    render_brand_header,
    render_page_header,
    section_title,
    sidebar_label,
    danger_zone_marker,
    loader,
    batch_message,
    progress_percent,
    show_pipeline_stage,
)
from app.ui import sign_in
from app.services import alerts, chat
from app.services.auth import Permission, Principal, Role
from app.services.bootstrap import build_default_context, ensure_schema, open_database_pool
from app.services.catalog import modules as list_modules, reload_schemas
from app.services.context import ServiceContext
from app.services.dashboard import deadline_overview
from app.services.deadlines import clear_registry, sync_deadlines
from app.services.errors import (AmbiguousDocumentNames, DispatchBlocked, ExtractionFailed, InvalidRecipient,
                                 NoDocuments, NotFound, QuotaExceeded, ReviewRejected, StaleGrid)
from app.services.extraction import load_payload, run_manual_extraction, run_pipeline_extraction
from app.services.identity import ensure_user
from app.services.ingestion import (ingest_document, list_workspace, remove_document, workspace,
                                    reset_workspace)
from app.services.profile import load_profile, save_profile
from app.services.reports import build_module_exports, build_platform_report
from app.services.results import KpiTrend
from app.services.review import review_child_grid, review_grid, save_review_grid
from app.services.routing import list_route_options, plan_routes, reconcile_routes

EXCLUDE_LABEL = "— Escludi dall'analisi —"
ALL_DOCUMENTS = "ALL ACTIVE DOCUMENTS"


@st.cache_resource
def _base_context() -> ServiceContext:
    open_database_pool()                                    # PostgreSQL mode only; once per server process (ADR 0006)
    return build_default_context()


def _ctx() -> ServiceContext:
    return _base_context().for_principal(sign_in.principal())


def initialize_session(principal: Principal):
    """Inizializzazione della sessione (idempotente)."""
    ensure_schema()
    base = _base_context()

    if "user_id" not in st.session_state:
        if principal.user_id:                                # verified identity (AUTH_MODE=jwt)
            if principal.can(Permission.DOCUMENTS_WRITE) or principal.can(Permission.CHAT_USE):
                ensure_user(base.for_principal(principal), principal.user_id)    # so it can own what it writes
            st.session_state.user_id = principal.user_id
        else:                                                # local mode: an anonymous user per session
            st.session_state.user_id, st.session_state.conversation_id = chat.start_session(base)
    if "conversation_id" not in st.session_state and principal.can(Permission.CHAT_USE):
        st.session_state.conversation_id = chat.new_conversation(_ctx())

    all_mods = list_modules()
    st.session_state.setdefault("document_ids", [])          # upload ids of this session's documents
    st.session_state.setdefault("processing_errors", {})     # display name -> message (files that could not be read)
    st.session_state.setdefault("handled_uploads", {})       # uploader file id -> name (indexed or deliberately skipped)
    st.session_state.setdefault("skipped_uploads", {})       # display name -> why the new file was ignored
    st.session_state.setdefault("active_module", all_mods[0].module_id if all_mods else "iso_14001")
    st.session_state.setdefault("editor_version", {})        # (module, schema) -> int: restarts the review grid
    st.session_state.setdefault("export_fields", {})         # module -> schema -> chosen report fields
    st.session_state.setdefault("routing_overrides", {})     # document id -> route or None (user choice)
    st.session_state.setdefault("routed_to", {})             # document id -> route of the last pipeline run
    st.session_state.setdefault("platform_report", None)     # last ReportBundle (Excel + Word, one snapshot)
    st.session_state.setdefault("last_dispatch_result", None)
    st.session_state.setdefault("last_dispatch_errors", [])


def _forget_session_artifacts(document_ids: List[str]) -> None:
    ss = st.session_state
    for key in ("routing_overrides", "routed_to"):
        for document_id in document_ids:
            ss[key].pop(document_id, None)
    ss.platform_report = None


def _bump_editor_versions(routes) -> None:
    for route in routes:
        st.session_state.editor_version[route] = st.session_state.editor_version.get(route, 0) + 1


def reset_conversation():
    st.session_state.conversation_id = chat.new_conversation(_ctx())


def _reset_vector_index_callback():
    # the index is shared with other sessions: remove only this session's uploads, by id, never the whole collection
    # a callback runs before the script, so before this run's sign-in check: verify the caller again
    caller = sign_in.verified()
    if caller is None or not caller.can(Permission.DOCUMENTS_DELETE):
        return
    ss = st.session_state
    ids = list(ss.document_ids)
    reset_workspace(_ctx(), ids)
    ss.document_ids = []
    _forget_session_artifacts(ids)
    reset_conversation()
    ss.confirm_reset_index = False
    ss.flash_msg = "Indice vettoriale azzerato con successo!"


def _routing_editor(plan, docs):
    """The routing table with the user's corrections; returns document id -> route or None."""
    ss = st.session_state
    options = list_route_options()
    labels = {o.route: o.label for o in options}
    by_label = {o.label: o.route for o in options}
    ids = [d.document_id for d in docs]
    rows = []
    for d in docs:
        dec = plan[d.document_id]
        route = ss.routing_overrides.get(d.document_id, dec.route)
        rows.append({"Documento": d.name, "Instradamento": labels.get(route, EXCLUDE_LABEL),
                     "Score": round(dec.score, 1), "Esito": dec.reason})

    edited = st.data_editor(
        pd.DataFrame(rows), hide_index=True, use_container_width=True,
        key=f"routing_editor_{abs(hash(tuple(ids)))}",
        column_config={"Instradamento": st.column_config.SelectboxColumn(
            options=[EXCLUDE_LABEL] + list(by_label), required=True)},
        disabled=["Documento", "Score", "Esito"],
    )

    choices = reconcile_routes(plan, {d.document_id: by_label.get(row["Instradamento"])
                                      for d, (_, row) in zip(docs, edited.iterrows())})
    ss.routing_overrides = dict(choices.overrides)
    return choices.effective


def render_platform_pipeline(ctx: ServiceContext, principal: Principal, docs, preferred_module: str) -> None:
    ss = st.session_state
    ids = [d.document_id for d in docs]
    can_extract = principal.can(Permission.EXTRACTION_RUN)

    with st.expander(":material/auto_mode: Analisi Automatica Piattaforma (Routing & Fascicolo)", expanded=True):
        st.caption("I documenti vengono assegnati in modo deterministico al modulo/schema più adatto "
                   "(regole in schemas/*.json). È possibile correggere l'instradamento prima dell'avvio."
                   if can_extract else "Genera il fascicolo dai dati già estratti dei documenti elencati.")

        try:
            plan = plan_routes(docs, preferred_module)
        except AmbiguousDocumentNames as exc:
            if can_extract:
                st.error(f"{exc}. Rimuovi o rinomina i documenti duplicati per usare il routing automatico.")
                return
            plan = {}               # routes only label a sheet of the report: leave them out rather than guess

        run = False
        if can_extract:
            effective = _routing_editor(plan, docs)
            c_run, c_rebuild = st.columns(2)
            run = c_run.button(
                "Esegui analisi completa",
                icon=":material/play_arrow:",
                type="primary",
                use_container_width=True,
                key="btn_run_pipeline",
                help="Estrae solo i documenti non ancora analizzati, sincronizza le scadenze e genera il fascicolo.",
            )
            rebuild = c_rebuild.button(
                "Rigenera solo fascicolo",
                icon=":material/refresh:",
                use_container_width=True,
                key="btn_rebuild_report",
                help="Ricostruisce il fascicolo Excel includendo le modifiche fatte nella griglia di revisione.",
            )
        else:
            effective = reconcile_routes(plan, {}).effective          # the automatic routes
            rebuild = st.button("Genera fascicolo", icon=":material/refresh:", use_container_width=True,
                                key="btn_rebuild_report")

        if run or rebuild:
            stage_bar, stage_caption = st.empty(), st.empty()
            show_pipeline_stage(stage_bar, stage_caption, 0)                      # 20% - read & validate workspace
            if run:
                show_pipeline_stage(stage_bar, stage_caption, 1, percent=20)      # 20 -> 40% while extracting
                with st.status("Estrazione in corso…", expanded=True) as status:
                    def on_task(done, total, doc, sname, err):
                        pct = progress_percent(done, total, 20, 40)
                        show_pipeline_stage(stage_bar, stage_caption, 1, percent=pct,
                                            detail=f"documento {done} di {total}")
                        st.write(f"{'✗' if err else '✓'} **{doc}** → `{sname}`" + (f" — {err}" if err else ""))

                    try:
                        outcome = run_pipeline_extraction(ctx, ids, effective, ss.routed_to, on_task=on_task)
                    except (AmbiguousDocumentNames, ExtractionFailed, QuotaExceeded, ReviewRejected) as exc:
                        status.update(label="Analisi non eseguita", state="error", expanded=True)
                        st.error(str(exc))
                        return
                    ss.routed_to = dict(outcome.routed_to)
                    _bump_editor_versions(outcome.changed_routes)
                    if outcome.n_tasks:
                        status.update(label=f"Estrazione completata ({outcome.n_tasks - len(outcome.errors)}/"
                                            f"{outcome.n_tasks} OK)",
                                      state="complete" if not outcome.errors else "error",
                                      expanded=bool(outcome.errors))
                    else:
                        status.update(label="Nessun documento nuovo da analizzare.", state="complete", expanded=False)

            show_pipeline_stage(stage_bar, stage_caption, 1)                      # 40% - checks & deadline sync
            try:
                n_dl = sync_deadlines(ctx, ids) if can_extract else 0      # building a report writes no deadline
            except StaleGrid as exc:
                st.warning(str(exc))
                return
            show_pipeline_stage(stage_bar, stage_caption, 2)                      # 70% - Excel + trend charts
            ss.platform_report = build_platform_report(ctx, ids, effective, preferred_module, ss.export_fields)
            show_pipeline_stage(stage_bar, stage_caption, 3)                      # 90% - Word report
            show_pipeline_stage(stage_bar, stage_caption, 4)                      # 100% - done
            if run:
                st.success(f"Fascicolo pronto · {n_dl} scadenze sincronizzate per il monitoraggio.")

        report = ss.platform_report
        if report:
            ts = report.generated_at
            c_dl_xlsx, c_dl_docx = st.columns(2)
            with c_dl_xlsx:
                st.download_button(
                    label=f"Scarica Fascicolo Gestionale Completo (.xlsx) — {ts:%H:%M:%S}",
                    icon=":material/download:",
                    data=report.xlsx,
                    file_name=f"Report_Gestionale_Completo_{ts:%Y%m%d_%H%M}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )
            with c_dl_docx:
                st.download_button(
                    label=f"Scarica Report Word ({report.docx_prefix}) — {ts:%H:%M:%S}",
                    icon=":material/description:",
                    data=report.docx,
                    file_name=f"Verbale_{report.docx_prefix}_{ts:%Y%m%d_%H%M}.docx",
                    mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    use_container_width=True,
                )


def _render_recipients(ctx: ServiceContext, may_manage: bool) -> None:
    st.divider()
    st.markdown("#### Destinatari")
    if may_manage:
        r1, r2 = st.columns([2, 1])
        with r1:
            address = st.text_input("Email o numero di telefono", key="new_alert_addr")
        with r2:
            channel = st.selectbox("Canale", ["email", "sms"], key="new_alert_ch")
        if st.button("Aggiungi destinatario", icon=":material/person_add:", use_container_width=True):
            try:
                alerts.add_recipient(ctx, channel, address)
            except InvalidRecipient as exc:
                st.warning(str(exc))
            else:
                st.success("Destinatario aggiunto.")
                st.rerun()
    recipients = alerts.list_recipients(ctx)
    if not recipients:
        st.info("Nessun destinatario configurato.")
        return
    st.dataframe(pd.DataFrame([{"Canale": r["channel"].upper(), "Destinatario": r["address"]} for r in recipients]),
                 use_container_width=True, hide_index=True)
    if not may_manage:
        return
    c_sel_rec, c_del_rec, c_clear_rec = st.columns([2.5, 1.2, 1.3], gap="small")
    with c_sel_rec:
        target_rec_id = st.selectbox(
            "Seleziona destinatario da rimuovere",
            options=[r["id"] for r in recipients],
            format_func=lambda rid: next(f"[{r['channel'].upper()}] {r['address']}" for r in recipients if r["id"] == rid),
            key="sel_remove_recipient",
            label_visibility="collapsed",
        )
    with c_del_rec:
        if st.button("Rimuovi destinatario", icon=":material/delete:", use_container_width=True, key="btn_remove_recipient"):
            if target_rec_id and alerts.remove_recipient(ctx, target_rec_id):
                st.toast("Destinatario rimosso con successo.")
                st.rerun()
    with c_clear_rec:
        if st.button("Svuota tutti i destinatari", icon=":material/delete_forever:", use_container_width=True, key="btn_clear_all_recipients"):
            count = alerts.clear_recipients(ctx)
            st.toast(f"Tutti i destinatari sono stati rimossi ({count}).")
            st.rerun()


def _trend_metric(column, label: str, value: int, trend: Optional[KpiTrend], field: str, *, color: str = "off") -> None:
    """One deadline card. The change is shown only when last month was observed; the service computes it."""
    if trend is None:
        column.metric(label, value)
        return
    change = getattr(trend, field)
    column.metric(label, value, delta=f"{change:+d}" if change else "Invariato",
                  delta_color=color if change else "off", delta_arrow="auto" if change else "off",
                  delta_description=f"rilevazione del {trend.since:%d/%m/%Y}")


def render_ui():
    from app.logging_config import configure_logging  # local: this module patches sys.path before its app.* imports
    configure_logging()  # idempotent: Streamlit re-runs this script on every interaction
    favicon = None
    try:
        if FAVICON_PATH.is_file():
            with Image.open(FAVICON_PATH) as image:
                favicon = image.copy()
    except (OSError, ValueError):
        favicon = None

    st.set_page_config(
        page_title="inambiente · Document Intelligence Platform",
        page_icon=favicon or "🌿",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    inject_custom_css()

    principal = sign_in.require_sign_in()                       # nothing below runs without a caller
    initialize_session(principal)
    principal = sign_in.principal()                             # local mode: now with its session user
    can = principal.can

    flash = st.session_state.pop("flash_msg", None)
    if flash:
        st.toast(flash)

    ss = st.session_state
    ctx = _ctx()
    modules = {m.module_id: m for m in list_modules()}
    if not modules:
        st.error("Nessun modulo operativo disponibile. Verificare schemas/*.json.")
        return

    # A writer works on the documents of its own session. A role that cannot upload reads its tenant's archive, as the
    # API lets it. The repository is the source of truth either way.
    docs = workspace(ctx, ss.document_ids, whole_archive=not can(Permission.DOCUMENTS_WRITE))
    ss.document_ids = [d.document_id for d in docs]
    profile = load_profile(ctx)

    with st.sidebar:
        render_brand_header()
        st.markdown("<div class='nav-eyebrow'>WORKSPACE</div>", unsafe_allow_html=True)
        nav_options = [
            ":material/folder_open:  Area Documentale & Pipeline",
            ":material/business:  Profilo Anagrafico & Utente",
            ":material/chat:  Chat Documentale",
            ":material/analytics:  Estrazione & Revisione",
            ":material/notifications_active:  Avvisi",
        ]
        if not can(Permission.CHAT_USE):
            nav_options = [option for option in nav_options if "Chat Documentale" not in option]
        if ss.get("workspace_page") not in nav_options:       # session opened before a menu rename: start from the first page
            ss.pop("workspace_page", None)
        page = st.radio(
            "Navigazione principale",
            options=nav_options,
            key="workspace_page",
            label_visibility="collapsed",
        )
        st.divider()
        sidebar_label("Modulo operativo")
        selected_mod_id = st.selectbox(
            "Modulo / Standard Operativo",
            options=list(modules),
            format_func=lambda k: modules[k].label,
            key="active_module",
            help="Determina gli schemi di estrazione e i report ufficiali.",
        )
        current_module = modules[selected_mod_id]
        company_name = (profile.get("company_name") or "").strip()
        st.markdown(
            f"<div class='tenant-mini'><span class='tenant-badge{'' if company_name else ' is-empty'}'></span>"
            f"<div><b>{html.escape(company_name or 'Azienda non configurata')}</b>"
            f"<small>{len(docs)} documenti attivi</small></div></div>",
            unsafe_allow_html=True,
        )
        sign_in.render_account(principal)
        may_reload = Role.ADMIN in principal.roles              # the registry is shared by every tenant
        if may_reload or can(Permission.CHAT_USE) or can(Permission.DOCUMENTS_DELETE):
            with st.expander("Strumenti amministrativi", expanded=False):
                if may_reload and st.button("Ricarica schemi", icon=":material/refresh:", use_container_width=True):
                    reload_schemas()
                    st.success("Schemi aggiornati.")
                    st.rerun()
                if can(Permission.CHAT_USE) and st.button("Nuova conversazione", icon=":material/chat:",
                                                          use_container_width=True):
                    reset_conversation()
                    st.rerun()
                if can(Permission.DOCUMENTS_DELETE):
                    danger_zone_marker()
                    st.caption("L'operazione elimina l'indice vettoriale persistente.")
                    confirm_reset = st.checkbox("Confermo il reset dell'indice", key="confirm_reset_index")
                    st.button(
                        "Reset indice vettoriale", icon=":material/delete_forever:",
                        use_container_width=True, disabled=not confirm_reset,
                        key="btn_reset_index", on_click=_reset_vector_index_callback,
                    )

    page_hero_config = {
        "Area Documentale": {
            "title": "Document Hub & Batch Pipeline",
            "subtitle": "Caricamento, anteprima, routing deterministico ed elaborazione massiva dei documenti.",
        },
        "Profilo Anagrafico": {
            "title": "Profilo Anagrafico Aziendale",
            "subtitle": "Gestione anagrafica aziendale, sedi operative, direttori tecnici e firmatari ufficiali.",
        },
        "Chat Documentale": {
            "title": "Assistente Documentale Intelligente",
            "subtitle": "Interrogazione semantica sui documenti attivi e sui metadati strutturati estratti.",
        },
        "Estrazione": {
            "title": "Estrazione Dati & Revisione",
            "subtitle": "Validazione strutturata dei campi estratti, revisione umana e generazione report ufficiali.",
        },
        "Avvisi": {
            "title": "Monitoraggio Scadenze & Conformità",
            "subtitle": "Controllo continuo dei rinnovi, obblighi di legge e invio degli avvisi e-mail/SMS.",
        },
    }

    hero_meta = next((cfg for key, cfg in page_hero_config.items() if key in page), {
        "title": "Document Hub & Batch Pipeline",
        "subtitle": "Piattaforma avanzata di conformità e intelligenza documentale.",
    })

    render_page_header(
        title=hero_meta["title"],
        version=f"v{current_module.version}",
        tenant=company_name or "Azienda non configurata",
        subtitle=hero_meta["subtitle"],
        module_label=current_module.label,
    )

    # PAGE 1 — upload, preview, routing and batch pipeline
    if "Area Documentale" in page:
        section_title("Area Documentale & Pipeline", "Caricamento, anteprima, routing deterministico ed esportazione del fascicolo.")
        uploaded_files = None
        if can(Permission.DOCUMENTS_WRITE):
            uploaded_files = st.file_uploader(
                "Aggiungi documenti all'area di lavoro",
                type=["pdf", "docx", "xlsx", "xls", "jpg", "jpeg", "png", "webp"],
                accept_multiple_files=True,
                help="PDF digitali o scansionati, Word, Excel e immagini.",
                key="workspace_file_uploader",
            )
        else:
            st.caption("Il tuo ruolo consente la sola consultazione: sono elencati tutti i documenti attivi "
                       "dell'organizzazione.")
        if uploaded_files:
            known = {d.name for d in docs}
            todo = []
            for f in uploaded_files:
                upload_key = str(getattr(f, "file_id", None) or f"{f.name}:{f.size}")
                if upload_key in ss.handled_uploads:
                    continue
                if f.name in known:           # one name = one document: a second file with that name is not ingested
                    ss.handled_uploads[upload_key] = f.name
                    ss.skipped_uploads[f.name] = ("Esiste già un documento con lo stesso nome nell'area di lavoro: "
                                                  "il nuovo file è stato ignorato. Rinominalo per caricarlo come "
                                                  "documento separato.")
                elif f.name not in ss.processing_errors:
                    known.add(f.name)
                    todo.append((upload_key, f))
            if todo:
                with st.status(f"Indicizzazione di {len(todo)} documenti…", expanded=True) as status:
                    total = len(todo)
                    bar = st.progress(0.0, text=batch_message("Elaborazione", 1, total, 0, "avvio dell'indicizzazione…"))
                    for idx, (upload_key, f) in enumerate(todo):
                        def on_step(fraction, label, idx=idx, f=f):
                            pct = progress_percent(idx + fraction, total)
                            bar.progress(pct / 100, text=batch_message("Elaborazione", idx + 1, total, pct, f"{f.name}: {label}"))

                        try:
                            result = ingest_document(ctx, f, f.name, on_step=on_step)
                            ss.document_ids.append(result.document_id)
                            ss.handled_uploads[upload_key] = f.name
                            pct = progress_percent(idx + 1, total)
                            bar.progress(pct / 100, text=batch_message(
                                "Elaborazione", idx + 1, total, pct, f"{f.name}: {result.chunks} segmenti indicizzati"))
                            st.write(f"✓ {f.name} — {result.chunks} segmenti indicizzati")
                        except Exception as exc:
                            ss.processing_errors[f.name] = str(exc)
                            pct = progress_percent(idx + 1, total)
                            bar.progress(pct / 100, text=batch_message(
                                "Elaborazione", idx + 1, total, pct, f"{f.name}: lettura non riuscita"))
                            st.write(f"✕ {f.name} — {exc}")
                    status.update(label="Indicizzazione completata", state="complete", expanded=False)
                docs = list_workspace(ctx, ss.document_ids)

        if ss.skipped_uploads:
            with st.expander("File ignorati (nome già presente)", expanded=True):
                for name, reason in ss.skipped_uploads.items():
                    st.warning(f"{name}: {reason}")
                if st.button("Nascondi avvisi", icon=":material/clear_all:", key="btn_clear_skipped"):
                    ss.skipped_uploads.clear()
                    st.rerun()
        n_ready = sum(1 for d in docs if d.status == "Ready")
        n_errors = len(ss.processing_errors)
        render_metric_cards([
            MetricCard("Documenti attivi", len(docs), tone="green", icon="docs",
                       info="Documenti caricati nell'area di lavoro corrente.", note="Nell'area di lavoro"),
            MetricCard("Indicizzati", n_ready, tone="blue", icon="indexed",
                       info="Documenti letti e pronti per ricerca e chat.", note="Pronti per la ricerca"),
            MetricCard("Errori di lettura", n_errors, tone="red", icon="alert",
                       info="Documenti che non è stato possibile leggere o indicizzare.",
                       note="Da verificare" if n_errors else "Nessun errore"),
        ])
        if docs:
            names = {d.document_id: d.name for d in docs}
            st.markdown("#### Documenti nell'area di lavoro")
            rows = [{"Documento": d.name, "Pagine": len(d.pages), "Segmenti": d.chunks, "Stato": d.status} for d in docs]
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

            if can(Permission.DOCUMENTS_DELETE):
                c_del_doc, c_del_btn, c_del_all = st.columns([2.5, 1, 1], gap="small")
                with c_del_doc:
                    target_to_remove = st.selectbox(
                        "Seleziona documento da rimuovere",
                        options=list(names),
                        format_func=lambda i: names[i],
                        key="sel_remove_doc",
                        label_visibility="collapsed",
                    )
                with c_del_btn:
                    if st.button("Elimina documento", icon=":material/delete:", use_container_width=True, key="btn_delete_doc"):
                        if target_to_remove:
                            try:
                                remove_document(ctx, target_to_remove)
                            except NotFound:
                                pass
                            ss.document_ids = [i for i in ss.document_ids if i != target_to_remove]
                            ss.processing_errors.pop(names[target_to_remove], None)
                            _forget_session_artifacts([target_to_remove])
                            st.toast(f"Documento '{names[target_to_remove]}' rimosso dall'area di lavoro.")
                            st.rerun()
                with c_del_all:
                    if st.button("Svuota tutto", icon=":material/delete_sweep:", use_container_width=True, key="btn_delete_all"):
                        removed_ids = list(names)
                        reset_workspace(ctx, removed_ids)
                        ss.document_ids = []
                        _forget_session_artifacts(removed_ids)
                        reset_conversation()
                        st.toast("Tutti i documenti sono stati rimossi.")
                        st.rerun()

            with st.expander("🔍 Anteprima testo estratto (Opzionale)", expanded=False):
                preview_id = st.selectbox("Seleziona documento da visualizzare", options=list(names),
                                          format_func=lambda i: names[i], key="hub_preview_doc")
                pages = next(d.pages for d in docs if d.document_id == preview_id)
                if pages:
                    page_opts = list(range(len(pages)))
                    selected_page = st.selectbox("Pagina", page_opts, format_func=lambda n: f"Pagina {n + 1}", key="hub_preview_page")
                    with st.container(border=True):
                        st.caption(f"{names[preview_id]} · pagina {selected_page + 1}")
                        st.text((pages[selected_page].get("text") or "Testo non disponibile")[:12000])
            if ss.processing_errors:
                with st.expander("Documenti con errori", expanded=True):
                    for name, error in ss.processing_errors.items():
                        st.error(f"{name}: {error}")
                    if st.button("Cancella errori", icon=":material/clear_all:", key="btn_clear_proc_errors"):
                        ss.processing_errors.clear()
                        st.rerun()
            st.divider()
            render_platform_pipeline(ctx, principal, docs, current_module.module_id)
        else:
            if ss.processing_errors:
                with st.expander("Documenti con errori", expanded=True):
                    for name, error in ss.processing_errors.items():
                        st.error(f"{name}: {error}")
                    if st.button("Cancella errori", icon=":material/clear_all:", key="btn_clear_proc_errors_empty"):
                        ss.processing_errors.clear()
                        st.rerun()
            st.info("Carica uno o più documenti per avviare il workspace." if can(Permission.DOCUMENTS_WRITE)
                    else "Non ci sono documenti attivi da consultare.")

    # PAGE 2 — tenant profile
    elif "Profilo Anagrafico" in page:
        section_title("Profilo Anagrafico & Utente", "Metadati riutilizzati nelle intestazioni e nelle firme dei report ufficiali.")
        prof = profile
        locked = not can(Permission.PROFILE_WRITE)
        with st.container(border=True):
            st.markdown("#### Anagrafica Aziendale")
            c1, c2 = st.columns(2, gap="large")
            with c1:
                c_name = st.text_input("Ragione sociale", value=prof.get("company_name", ""), placeholder="inambiente S.r.l.", key="tenant_company_name", disabled=locked)
                c_vat = st.text_input("Partita IVA / Codice fiscale", value=prof.get("vat_number", ""), key="tenant_vat", disabled=locked)
            with c2:
                c_addr = st.text_area("Sede operativa", value=prof.get("address", ""), height=100, key="tenant_address", disabled=locked)
                c_rsga = st.text_input("Responsabile SGA / referente", value=prof.get("rsga_name", ""), key="tenant_rsga", disabled=locked)
        with st.container(border=True):
            st.markdown("#### Direzione tecnica e firme")
            c_dir = st.text_input("Direzione tecnica / firmatario", value=prof.get("technical_director", ""), key="tenant_director", disabled=locked)
            st.caption("I campi disponibili riflettono lo schema del profilo aziendale attualmente supportato dal database.")
        if locked:
            st.caption("Sola lettura: il profilo aziendale può essere modificato da un amministratore.")
        elif st.button("Salva profilo aziendale", icon=":material/save:", type="primary", use_container_width=True):
            save_profile(ctx, c_name, c_vat, c_addr, c_rsga, c_dir)
            st.success("Profilo aziendale salvato.")
            st.rerun()
        st.markdown("#### Anteprima intestazione")
        with st.container(border=True):
            st.markdown(f"**{c_name.strip() or 'Ragione sociale non impostata'}**")
            st.write(c_addr.strip() or "Sede operativa non impostata")
            st.caption(f"P.IVA: {c_vat.strip() or '—'} · Responsabile SGA: {c_rsga.strip() or '—'} · Direzione tecnica: {c_dir.strip() or '—'}")

    # PAGE 3 — full-page RAG chat. Top-K remains config-driven.
    elif "Chat Documentale" in page and can(Permission.CHAT_USE):
        section_title("Chat Documentale", "Interroga il contenuto dei documenti attivi. Le risposte si basano sui passaggi recuperati e sui metadati strutturati.")
        history = chat.history(ctx, ss.conversation_id)
        with st.container(height=500, border=True):
            if not history:
                st.info("La conversazione è vuota. Inserisci una domanda sui documenti indicizzati.")
            for msg in history:
                with st.chat_message(msg["role"]):
                    st.markdown(msg["content"])
        query = st.chat_input("Scrivi una domanda sui documenti attivi…")
        if query:
            if not docs:
                st.warning("Prima carica almeno un documento nella pagina Area Documentale & Pipeline."
                           if can(Permission.DOCUMENTS_WRITE) else "Non ci sono documenti attivi da interrogare.")
            else:
                with loader("Ricerca nei documenti", "Recupero semantico e generazione della risposta…", "orbit"):
                    try:
                        chat.answer_question(ctx, ss.conversation_id, query, ss.document_ids)
                        st.rerun()
                    except NoDocuments as exc:
                        st.warning(str(exc))
                    except Exception as exc:
                        st.error(f"Impossibile completare la ricerca: {exc}")

    # PAGE 4 — extraction, human review, official exports
    elif "Estrazione" in page:
        mid = current_module.module_id
        section_title("Estrazione & Revisione", "Estrazione strutturata, revisione manuale e report ufficiali Excel/Word.")
        schemas = list(current_module.schemas)
        if not schemas:
            st.warning("Nessuno schema disponibile per il modulo selezionato.")
            return
        default_schema_idx = 0
        mod_extracted = load_payload(ctx, ss.document_ids).get(mid, {})
        for idx, s in enumerate(schemas):
            if mod_extracted.get(s, {}).get("records"):
                default_schema_idx = idx
                break
        schema_name = st.selectbox(
            "Schema di estrazione",
            schemas,
            index=default_schema_idx,
            format_func=lambda s: f"{current_module.schemas[s].label} — {current_module.schemas[s].description.split('.')[0]}.",
            key=f"schema_select_{mid}",
        )
        schema = current_module.schemas[schema_name]
        if not docs:
            st.info("Carica prima i documenti dalla pagina Area Documentale & Pipeline."
                    if can(Permission.DOCUMENTS_WRITE) else "Non ci sono documenti attivi da consultare.")
        elif can(Permission.EXTRACTION_RUN):
            names = {d.document_id: d.name for d in docs}
            target = st.selectbox("Documenti sorgente", [ALL_DOCUMENTS] + list(names),
                                  format_func=lambda i: i if i == ALL_DOCUMENTS else names[i], key=f"doc_target_{mid}")
            if st.button("Avvia estrazione strutturata", icon=":material/bolt:", type="primary", use_container_width=True):
                chosen = list(names) if target == ALL_DOCUMENTS else [target]
                bar = st.progress(0.0, text=batch_message(
                    "Estrazione", 1, len(chosen), 0, "analisi, normalizzazione e calcoli deterministici in corso…"))

                def on_extract_progress(done, total, doc, err):
                    pct = progress_percent(done, total, 0, 90)           # last 10%: consolidation of the results
                    detail = f"{doc}: " + ("errore, si prosegue con i successivi" if err
                                           else "normalizzazione e calcoli deterministici completati")
                    bar.progress(pct / 100, text=batch_message("Estrazione", done, total, pct, detail))

                try:
                    outcome = run_manual_extraction(ctx, chosen, mid, schema_name, on_progress=on_extract_progress)
                except (AmbiguousDocumentNames, ExtractionFailed, NoDocuments, QuotaExceeded, ReviewRejected) as exc:
                    st.error(str(exc))
                else:
                    bar.progress(0.95, text="Consolidamento dei record e validazione dello schema (95%)…")
                    _bump_editor_versions(outcome.changed_routes)
                    bar.progress(1.0, text=f"Estrazione: {schema.label} completata (100%)")
                    for name, error in outcome.errors.items():
                        st.warning(f"{name}: {error}")
                    if not outcome.errors:
                        st.success(f"Record estratti: {outcome.total_records}")
        df = review_grid(ctx, ss.document_ids, mid, schema_name)
        if not df.empty:
            st.metric("Record disponibili per revisione", len(df))
            if can(Permission.REVIEW_WRITE):
                version = ss.editor_version.get((mid, schema_name), 0)
                edited_df = st.data_editor(
                    df, use_container_width=True, num_rows="dynamic", key=f"editor_{mid}_{schema_name}_{version}",
                    column_config={"_rid": None, "source_document": st.column_config.SelectboxColumn(
                        "source_document", options=[d.name for d in docs])},
                    disabled=["source_page"])
                child_frames = {}
                for set_name, child_def in schema.children.items():        # one editor per child set (ADR 0016)
                    st.markdown(f"##### {child_def.label}")
                    child_frames[set_name] = st.data_editor(
                        review_child_grid(ctx, ss.document_ids, mid, schema_name, set_name),
                        use_container_width=True, num_rows="dynamic",
                        key=f"editor_{mid}_{schema_name}_{set_name}_{version}",
                        column_config={"_cid": None, "_rid": st.column_config.SelectboxColumn(
                            "Record n.", options=list(df["_rid"]))},
                        disabled=["source_document", "source_page"])
                    st.caption("Ogni riga è una voce del record indicato in «Record n.». "
                               "Le nuove righe devono indicare il record di appartenenza.")
                try:
                    save_review_grid(ctx, ss.document_ids, mid, schema_name, edited_df,
                                     edited_children=child_frames or None)
                except (ReviewRejected, AmbiguousDocumentNames) as exc:
                    st.warning(str(exc))
                except StaleGrid as exc:
                    _bump_editor_versions([(mid, schema_name)])      # a new editor: never replay old row positions
                    st.warning(str(exc))
                st.caption("Le modifiche manuali vengono normalizzate nuovamente e i campi derivati sono ricalcolati dal motore esistente. "
                           "Le nuove righe devono indicare il documento di origine.")
            else:
                st.dataframe(df.drop(columns=["_rid"]), use_container_width=True, hide_index=True)
                for set_name, child_def in schema.children.items():
                    st.markdown(f"##### {child_def.label}")
                    st.dataframe(review_child_grid(ctx, ss.document_ids, mid, schema_name, set_name)
                                 .drop(columns=["_rid", "_cid"]), use_container_width=True, hide_index=True)
                st.caption("Griglia in sola lettura per il tuo ruolo.")
            fields = schema.ordered_field_names()
            field_labels = schema.all_labels()
            selected = st.multiselect("Campi inclusi nei report", fields, default=ss.export_fields.get(mid, {}).get(schema_name, fields), format_func=lambda f: field_labels.get(f, f), key=f"export_cols_{mid}_{schema_name}")
            ss.export_fields.setdefault(mid, {})[schema_name] = selected
            exports = build_module_exports(ctx, ss.document_ids, mid, ss.export_fields.get(mid, {}))
            stamp = ctx.now()
            c_excel, c_word = st.columns(2, gap="large")
            with c_excel:
                st.download_button("Scarica Excel ufficiale", exports.xlsx, file_name=f"Report_{exports.prefix}_{schema_name}_{stamp:%Y%m%d}.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", icon=":material/table_chart:", use_container_width=True)
            with c_word:
                st.download_button("Scarica report Word", exports.docx, file_name=f"Verbale_{exports.prefix}_{stamp:%Y%m%d}.docx", mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document", icon=":material/description:", use_container_width=True)

    # PAGE 5 — deadlines and notifications
    elif "Avvisi" in page:
        section_title("Monitoraggio Scadenze & Avvisi", "Scadenze attive, stato di conformità e gestione dei canali di notifica.")
        overview = deadline_overview(ctx)
        kpis, trend = overview.kpis, overview.trend
        a, b, c = st.columns(3)
        _trend_metric(a, "Scadenze attive", kpis.active, trend, "active")
        _trend_metric(b, "Scadute", kpis.overdue, trend, "overdue", color="inverse")
        _trend_metric(c, "Entro 30 giorni", kpis.due_soon, trend, "due_soon")
        c_sync, c_sim = st.columns(2, gap="large")
        with c_sync:
            if can(Permission.EXTRACTION_RUN) and st.button("Sincronizza scadenze dai record", icon=":material/sync:",
                                                             use_container_width=True):
                try:
                    count = sync_deadlines(ctx, ss.document_ids)
                except StaleGrid as exc:
                    st.warning(str(exc))
                else:
                    st.success(f"Scadenze sincronizzate: {count}")
                    st.rerun()
        with c_sim:
            if can(Permission.ALERTS_READ) and st.button("Simula invio (dry-run)", icon=":material/science:",
                                                         use_container_width=True):
                ss.last_dispatch_result = ("dry_run", alerts.simulate_dispatch(ctx).stats)
        if can(Permission.ALERTS_READ):
            channels = alerts.notifier_status()
            st.markdown("#### Canali di notifica")
            e1, e2 = st.columns(2)
            for column, channel in zip((e1, e2), channels):
                column.markdown(f"**{channel.name}** · {'Configurato' if channel.configured else 'Non configurato'}")
            for channel in channels:
                if not channel.configured:
                    st.caption(f"{channel.name}: imposta {', '.join(channel.missing_settings)} nel file .env "
                               f"(o nei Secrets di Streamlit Cloud) e riavvia l'applicazione.")

            readiness = alerts.readiness(ctx)
            st.markdown("#### Stato dell'invio")
            if readiness.can_send:
                st.success(f"Pronto per l'invio: {readiness.n_alerts} scadenze in soglia, "
                           f"{readiness.pending} invii in attesa verso i destinatari raggiungibili.")
            else:
                for reason in readiness.blockers:
                    st.warning(reason)
            for note in readiness.warnings:
                st.info(note)

        # The button is never disabled: a click always answers, either by sending or by explaining why nothing is sent.
        if can(Permission.ALERTS_SEND) and st.button("Invia avvisi", icon=":material/send:", type="primary",
                                                      use_container_width=True):
            try:
                with st.spinner("Invio degli avvisi in corso…"):      # ephemeral: gone as soon as the dispatch ends
                    sent = alerts.send_alerts(ctx)
            except DispatchBlocked as exc:
                ss.last_dispatch_result = None
                st.error(str(exc))
            else:
                result = dict(sent.stats)
                ss.last_dispatch_result = ("live", result)
                ss.last_dispatch_errors = list(sent.errors)
                n_sent = result.get("sent_email", 0) + result.get("sent_sms", 0)
                if n_sent:
                    st.success(f"Notifiche inviate con successo: {result.get('sent_email', 0)} email, "
                               f"{result.get('sent_sms', 0)} SMS.")
                    st.toast("Notifiche inviate!", icon=":material/check_circle:")
                elif result.get("simulated", 0):
                    st.info("Nessun messaggio reale inviato: il canale non è configurato, l'invio è stato solo simulato.")
        last = ss.get("last_dispatch_result")
        if last:
            mode, result = last
            dry = mode == "dry_run"
            st.caption("Risultato simulazione (nessun messaggio inviato)" if dry else "Risultato invio reale")
            render_stat_chips([
                ("Email da inviare" if dry else "Email inviate", result.get("sent_email", 0), "ok" if result.get("sent_email", 0) else "muted"),
                ("SMS da inviare" if dry else "SMS inviati", result.get("sent_sms", 0), "ok" if result.get("sent_sms", 0) else "muted"),
                ("Già gestite", result.get("skipped", 0), "muted"),
                ("Simulate", result.get("simulated", 0), "warn" if result.get("simulated", 0) else "muted"),
                ("Fallite", result.get("failed", 0), "crit" if result.get("failed", 0) else "muted"),
            ])
            if not dry:
                for err in ss.get("last_dispatch_errors") or []:
                    st.error(err)
        st.markdown("#### Registro scadenze attive")
        if kpis.deadlines:
            df = pd.DataFrame([{"Data scadenza": d.due_date, "Obbligo": d.description, "Modulo": d.module_id,
                                "Documento": d.source_document, "Pagina": d.source_page} for d in kpis.deadlines])
            st.dataframe(df, use_container_width=True, hide_index=True)
            if can(Permission.DEADLINES_CLEAR) and st.button(
                    "Svuota registro scadenze", icon=":material/delete_forever:", use_container_width=True,
                    key="btn_clear_deadlines"):
                n_removed = clear_registry(ctx)
                ss.last_dispatch_result = None
                ss.flash_msg = f"Registro scadenze svuotato · {n_removed} scadenze rimosse."
                st.rerun()
        else:
            st.info("Nessuna scadenza attiva nel database.")
        if can(Permission.ALERTS_READ):
            _render_recipients(ctx, can(Permission.RECIPIENTS_MANAGE))


if __name__ == "__main__":
    render_ui()
