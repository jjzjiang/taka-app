"""Mount the responsive till without carrying non-POS data into the browser."""

from functools import lru_cache
from pathlib import Path

import streamlit as st


@lru_cache(maxsize=1)
def _component():
    path = Path(__file__)
    return st.components.v2.component(
        "taka_fast_pos",
        html='<div class="till"></div>',
        css=path.with_name("fast_pos.css").read_text(encoding="utf-8"),
        js=path.with_name("fast_pos.js").read_text(encoding="utf-8"),
    )


def mount(data, key):
    st.markdown(
        """<style>
        [data-testid="stMainBlockContainer"]:has(.st-key-new_till_shell) { padding-top:3.75rem; }
        [data-testid="stSidebar"]:has(.taka-side-brand) { background:#eef0e9; }
        .taka-side-brand {display:flex; gap:9px; align-items:center; font-size:16px; color:#193e35;}
        .taka-side-brand span {display:grid; place-items:center; width:36px; height:36px; border-radius:7px;
          background:#193e35; border-bottom:3px solid #df784a; color:white; font:700 22px Georgia,serif;}
        </style>""",
        unsafe_allow_html=True,
    )
    return _component()(data=data, key=key, on_action_change=lambda: None).get("action")
