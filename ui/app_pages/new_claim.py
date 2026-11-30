import datetime as dt

import streamlit as st

from common import employee_names, store

st.title("New expense claim")
st.caption("The claim is saved as one JSON file in `workspace/inbox/` and is still there after a restart.")

with st.form("claim_form", clear_on_submit=True):
    c1, c2 = st.columns(2)
    employee = c1.selectbox("Employee", employee_names(), index=None, accept_new_options=True,
                            placeholder="Pick or type a full name", key="f_employee")
    expense_date = c2.date_input("Expense date", value=dt.date.today(), max_value=dt.date.today(), key="f_date")
    category = c1.selectbox("Category", store.CATEGORIES, key="f_category")
    vendor = c2.text_input("Vendor", key="f_vendor")
    amount = c1.number_input("Amount", min_value=0.0, step=1.0, format="%.2f", key="f_amount")
    currency = c2.selectbox("Currency", ["USD", "EUR", "GBP", "INR"], accept_new_options=True, key="f_currency")
    receipt = c1.segmented_control("Receipt", ["attached", "missing"], default="attached", key="f_receipt")
    pre_approval = c2.text_input("Pre-approval number (optional)", placeholder="PA-0000", key="f_pa")
    description = st.text_area("Description", placeholder="What was it for, who attended, nights, etc.",
                               key="f_desc")
    submitted = st.form_submit_button("Save claim", icon=":material/save:", type="primary")

if submitted:
    try:
        path = store.save_claim({
            "employee": employee or "", "expense_date": expense_date.isoformat(), "category": category,
            "vendor": vendor, "amount": amount, "currency": currency or "", "receipt": receipt or "",
            "pre_approval": pre_approval, "description": description})
    except ValueError as exc:
        st.error(str(exc), title="Claim not saved")
    else:
        st.session_state.selected_claim = path.stem
        st.success(f"Saved as `{path.stem}` at `{path}`.", title="Claim saved", icon=":material/check:")
        st.page_link("app_pages/review.py", label=f"Review {path.stem} now", icon=":material/arrow_forward:")

st.divider()
with st.container(horizontal=True, vertical_alignment="center"):
    st.caption("Want test data? Load the ten sample claims from `data/claims.json`.")
    if st.button("Load sample claims", icon=":material/download:"):
        added = store.seed_samples()
        st.toast(f"Added {len(added)} sample claim(s)." if added else "Samples already loaded.")
