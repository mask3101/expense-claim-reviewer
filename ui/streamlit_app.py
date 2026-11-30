"""Streamlit front end. Run from the project root:

    streamlit run ui/streamlit_app.py
"""
import common  # noqa: F401  (sets sys.path so `core`, `agents`, `MCP` import)
import streamlit as st

from core import config

st.set_page_config(page_title="Expense claim reviewer", page_icon=":material/receipt_long:", layout="wide")
config.ensure_dirs()

if "selected_claim" not in st.session_state:
    st.session_state.selected_claim = None

pages = st.navigation([
    st.Page("app_pages/new_claim.py", title="New claim", icon=":material/add_circle:"),
    st.Page("app_pages/review.py", title="Review & follow-up", icon=":material/fact_check:", default=True),
    st.Page("app_pages/batch.py", title="Batch & costs", icon=":material/table_view:"),
    st.Page("app_pages/audit.py", title="Audit log", icon=":material/policy:"),
])
st.sidebar.caption("The assistant only recommends. A finance reviewer makes the final decision and pays.")
pages.run()
