"""Mount the responsive till without carrying non-POS data into the browser."""

from functools import lru_cache
from pathlib import Path

import streamlit as st


@lru_cache(maxsize=1)
def _component():
    path = Path(__file__)
    return st.components.v2.component(
        "taka_fast_pos_workbench_v2",
        html='<div class="till"></div>',
        css=path.with_name("fast_pos.css").read_text(encoding="utf-8"),
        js=path.with_name("fast_pos.js").read_text(encoding="utf-8"),
    )


def mount(data, key):
    return _component()(data=data, key=key, on_action_change=lambda: None).get("action")
