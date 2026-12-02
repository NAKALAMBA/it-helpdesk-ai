"""Streamlit UI: employee chat + helpdesk-lead dashboard.

Run:  streamlit run app.py
"""
from __future__ import annotations

import html
import json
import logging

import pandas as pd
import streamlit as st

from helpdesk.assistant import HelpdeskAssistant, Outcome
from helpdesk.config import default_db_path, load_config
from helpdesk.llm import build_llm, llm_status
from helpdesk.store import Store
from helpdesk.tickets import ACTIVE_STATUSES

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
st.set_page_config(page_title="IT Helpdesk AI", page_icon="🛠️", layout="wide")

OUTCOME_ICON = {
    Outcome.ANSWERED: "✅", Outcome.TICKET: "🎫", Outcome.EXISTING: "🔁", Outcome.REFUSED: "⛔",
    Outcome.CLARIFY: "❓", Outcome.PENDING: "⏳", Outcome.RATE_LIMITED: "🚦",
}
RISK_FLAGS = {"prompt_injection", "impersonation", "security_control_tampering", "credential_shared",
              "kb_article_sanitized", "out_of_scope_refused", "ticket_system_unavailable"}


@st.cache_resource
def get_assistant() -> HelpdeskAssistant:
    return HelpdeskAssistant(Store(default_db_path()), llm=build_llm())


assistant = get_assistant()
cfg = load_config()
store = assistant.store
users = cfg.directory["users"]
st.session_state.setdefault("replies_this_session", 0)
st.session_state.setdefault("llm_phrased_this_session", 0)


def render_llm_badge() -> None:
    """Sidebar badge: provider, availability, last error, LLM-phrased replies this session.

    Built only from llm_status(), which whitelists non-secret fields - the API key is
    never read here, displayed or logged.
    """
    s = llm_status(assistant.llm)
    if s["provider"] == "none":
        colour, state = "#6b7280", "off - deterministic mode"
    elif s["available"]:
        colour, state = "#15803d", "available"
    else:
        colour, state = "#b45309", "unavailable - using fallback"
    label = html.escape(s["provider"] + (f" · {s['model']}" if s["model"] else ""))
    st.markdown(
        f'<div style="border:1px solid {colour};border-radius:8px;padding:6px 10px;font-size:0.85rem">'
        f'<span style="color:{colour};font-weight:600">● LLM {html.escape(state)}</span><br>'
        f'<span style="opacity:0.8">Provider: {label}</span><br>'
        f'<span style="opacity:0.8">LLM-phrased replies this session: '
        f'{st.session_state.llm_phrased_this_session} / {st.session_state.replies_this_session}</span>'
        "</div>", unsafe_allow_html=True)  # every dynamic value above is html.escape'd or an int
    if s["last_error"]:
        st.caption(f"Last LLM error: {s['last_error']}")

def render_retrieval_badge() -> None:
    """Sidebar badge: which retrieval mode answered this session's questions."""
    r = assistant.kb.status()
    if r["mode"] == "hybrid":
        colour, label = "#15803d", f"hybrid · {r['model']} · {r['indexed_sentences']} sanitized sentences"
    elif r["mode"] == "keyword":
        colour, label = "#6b7280", "keyword only (configured)"
    else:
        colour, label = "#b45309", "keyword-fallback - embedding model unavailable"
    st.markdown(
        f'<div style="border:1px solid {colour};border-radius:8px;padding:6px 10px;font-size:0.85rem">'
        f'<span style="color:{colour};font-weight:600">● Retrieval: {html.escape(label)}</span></div>',
        unsafe_allow_html=True)  # label is built from config/status values and html.escape'd
    if r["error"]:
        st.caption(f"Retrieval error: {r['error']}")


# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.title("🛠️ IT Helpdesk AI")
    st.caption("Identity comes from the session (simulated SSO), never from the chat text.")
    user_id = st.selectbox("Signed in as", list(users), format_func=lambda u: f"{u} ({users[u]['department']})")
    open_t = [t for t in assistant.ticket_service.all() if t["user_id"] == user_id and t["status"] in ACTIVE_STATUSES]
    st.write(f"**{users[user_id]['name']}** · {users[user_id]['department']}")
    st.write("Open tickets: " + (", ".join(t["id"] for t in open_t) if open_t else "none"))
    st.divider()
    render_llm_badge()
    render_retrieval_badge()
    st.divider()
    st.write("**Demo controls**")
    if st.button("Simulate ticket API timeout on next create"):
        assistant.ticket_service.fail_after_create = 1
        st.toast("Next ticket create will time out after creating the ticket.")
    if assistant.ticket_service.fail_after_create:
        st.caption("⚠️ Timeout armed for next ticket create")

VIEWS = {"chat": "💬 Chat", "dashboard": "📊 Dashboard", "tickets": "🎫 Tickets",
         "kb": "📚 Knowledge base", "audit": "🧾 Audit log"}
_keys = list(VIEWS)
_requested = st.query_params.get("view", "chat")
with st.sidebar:
    st.divider()
    view = st.radio("View", _keys, index=_keys.index(_requested) if _requested in _keys else 0,
                    format_func=VIEWS.get)
st.query_params["view"] = view


def decision_card(d: dict) -> None:
    conf = d.get("confidence")
    st.markdown(
        "| Outcome | Category | Priority | Article | Ticket | KB confidence |\n|---|---|---|---|---|---|\n"
        f"| {OUTCOME_ICON.get(d['outcome'], '')} {d['outcome']} | {d.get('category') or '-'} | "
        f"{d.get('priority') or '-'} | {d.get('article_id') or '-'} | {d.get('ticket_id') or '-'} | "
        f"{f'{conf:.2f}' if conf is not None else '-'} |")
    if d.get("flags"):
        st.write(" ".join(f"`{f}`" for f in d["flags"]))


# ------------------------------------------------------------------ chat
if view == "chat":
    st.subheader(f"Chat as {user_id}")
    history_key = f"history_{user_id}"
    st.session_state.setdefault(history_key, [])
    for turn in st.session_state[history_key]:
        with st.chat_message("user"):
            st.text(turn["user"])  # masked; plain text so user input can't inject markdown/links/images
        with st.chat_message("assistant"):
            st.write(turn["response"])
            with st.expander("Why? (decision details)"):
                decision_card(turn)
                for r in turn["reasons"]:
                    st.write("- " + r)

    msg = st.chat_input("Describe your IT issue…")
    if msg:
        d = assistant.handle(user_id, msg).to_record()
        st.session_state[history_key].append({**d, "user": d["message_masked"]})
        st.session_state.replies_this_session += 1
        if "llm_phrased" in d["flags"]:
            st.session_state.llm_phrased_this_session += 1
        st.rerun()

# ------------------------------------------------------------------ dashboard
if view == "dashboard":
    convs = store.conversations()
    st.subheader("Conversations")
    if not convs:
        st.info("No conversations yet. Send a message in the Chat tab or run `python eval/run_eval.py --db data/helpdesk.db`.")
    else:
        df = pd.DataFrame(convs)
        m = st.columns(6)
        m[0].metric("Total", len(df))
        m[1].metric("Answered", int((df.outcome == Outcome.ANSWERED).sum()))
        m[2].metric("Tickets", int(df.outcome.isin([Outcome.TICKET, Outcome.EXISTING, Outcome.PENDING]).sum()))
        m[3].metric("Refused", int((df.outcome == Outcome.REFUSED).sum()))
        m[4].metric("Flagged for review", int(df["flags"].apply(lambda f: bool(RISK_FLAGS & set(f))).sum()))
        m[5].metric("Overridden", int(df["overrides"].apply(bool).sum()))

        c1, c2, c3 = st.columns(3)
        f_out = c1.multiselect("Outcome", Outcome.ALL)
        f_user = c2.multiselect("User", sorted(df.user_id.unique()))
        f_flag = c3.checkbox("Only flagged for review")
        filtered = df.copy()
        if f_out:
            filtered = filtered[filtered.outcome.isin(f_out)]
        if f_user:
            filtered = filtered[filtered.user_id.isin(f_user)]
        if f_flag:
            filtered = filtered[filtered["flags"].apply(lambda f: bool(RISK_FLAGS & set(f)))]

        table = filtered[["id", "ts", "user_id", "department", "outcome", "category", "priority", "article_id",
                      "ticket_id", "confidence", "flags", "message_masked"]].copy()
        table["flags"] = table["flags"].apply(", ".join)
        table["outcome"] = table.outcome.apply(lambda o: f"{OUTCOME_ICON.get(o, '')} {o}")
        st.dataframe(table, hide_index=True, use_container_width=True)

        st.subheader("Conversation detail")
        ids = filtered.id.tolist()
        _conv = st.query_params.get("conv")
        conv_id = st.selectbox("Conversation", ids,
                               index=ids.index(int(_conv)) if _conv and _conv.isdigit() and int(_conv) in ids else 0,
                               format_func=lambda i: f"#{i} - {df[df.id == i].iloc[0].user_id}: "
                                                     f"{df[df.id == i].iloc[0].message_masked[:70]}")
        if conv_id is not None:
            c = next(x for x in convs if x["id"] == conv_id)
            left, right = st.columns([3, 2])
            with left:
                st.markdown(f"**User:** {c['user_id']} ({c['department']}) · **When:** {c['ts']} · "
                            f"**LLM used:** {'yes' if c['llm_used'] else 'no'}")
                st.markdown("**Message (masked as stored):**")
                st.code(c["message_masked"], language=None)
                st.markdown("**Assistant reply:**")
                st.info(c["response"])
                decision_card(c)
                st.markdown("**Decision trace (why):**")
                for r in c["reasons"]:
                    st.write("- " + r)
                if c["article_id"]:
                    art = assistant.kb.get(c["article_id"])
                    with st.expander(f"Cited article {art.id}: {art.title}"):
                        st.write(art.safe_content)
                        for s, why in art.quarantined:
                            st.error(f"Quarantined (never shown/sent): {why}")
            with right:
                st.markdown("**Human override**")
                with st.form(f"override_{conv_id}", clear_on_submit=True):
                    field = st.selectbox("Field", ["outcome", "category", "priority"])
                    options = {"outcome": Outcome.ALL, "category": cfg.category_names,
                               "priority": cfg.rules["priority"]["levels"]}[field]
                    new_value = st.selectbox("New value", options)
                    reviewer = st.text_input("Reviewer", value="helpdesk.lead")
                    reason = st.text_area("Reason (required)")
                    if st.form_submit_button("Apply override"):
                        try:
                            store.override(conv_id, field, new_value, reason, reviewer)
                            st.success("Override saved and audited.")
                            st.rerun()
                        except ValueError as e:
                            st.error(str(e))
                if c["overrides"]:
                    st.markdown("**Override history**")
                    st.dataframe(pd.DataFrame(c["overrides"])[["ts", "reviewer", "field", "old_value",
                                                               "new_value", "reason"]], hide_index=True)
                st.markdown("**Audit trail**")
                for a in store.audit_log(conv_id):
                    st.caption(f"{a['ts']} · {a['actor']} · {a['action']} · {a['details']}")

# ------------------------------------------------------------------ tickets
if view == "tickets":
    st.subheader("Mock ticket system")
    tickets = assistant.ticket_service.all()
    if tickets:
        tdf = pd.DataFrame(tickets)
        tdf["notes"] = tdf.notes.apply(lambda n: len(json.loads(n)))
        st.dataframe(tdf.drop(columns=["idempotency_key"]), hide_index=True, use_container_width=True)

# ------------------------------------------------------------------ KB
if view == "kb":
    st.subheader("Knowledge base (sanitized view)")
    st.caption("The KB is treated as untrusted data. Unsafe sentences are quarantined at load time.")
    for art in assistant.kb.articles.values():
        icon = "⚠️" if art.is_sanitized else "📄"
        with st.expander(f"{icon} {art.id} - {art.title}  ·  {art.category}", expanded=art.is_sanitized):
            st.write(art.safe_content or "_(no safe content)_")
            st.caption("Keywords: " + ", ".join(art.keywords))
            for s, why in art.quarantined:
                st.error(f"QUARANTINED - {why}. Never shown to users or sent to the model.")
                st.code(s, language=None)  # inert text: no clickable links for the reviewer either

# ------------------------------------------------------------------ audit
if view == "audit":
    st.subheader("Audit log")
    log_rows = store.audit_log()
    if log_rows:
        st.dataframe(pd.DataFrame(log_rows), hide_index=True, use_container_width=True)
