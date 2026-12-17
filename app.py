"""Entry point for the existing Supabase POS URL during its ERP cutover."""

from collections.abc import Mapping
from pathlib import Path
from runpy import run_path

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError


def entrypoint(secrets):
    config = secrets.get("erp_supabase", {})
    if not isinstance(config, Mapping):
        return None
    maintenance = config.get("maintenance", False)
    active = config.get("active", False)
    if type(maintenance) is not bool or type(active) is not bool or maintenance:
        return None
    return "erp_app.py" if active else "pos_app.py"


def main():
    try:
        app = entrypoint(st.secrets)
    except StreamlitSecretNotFoundError:
        app = "pos_app.py"
    if app is None:
        st.set_page_config(page_title="Taka 零售管理系统")
        st.info("系统正在做数据迁移，暂时无法录单或修改库存。请稍后刷新。")
        return
    run_path(str(Path(__file__).with_name(app)), run_name="__main__")


if __name__ == "__main__":
    main()
