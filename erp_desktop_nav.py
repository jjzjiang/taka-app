"""Direct desktop navigation for the pages and systems authorized by the ERP."""

from functools import lru_cache
from pathlib import Path

import streamlit as st


LABELS = {
    "pos": ("收银", "Checkout"),
    "inventory": ("库存", "Stock"),
    "sales": ("销售", "Sales"),
    "staff": ("考勤", "Staff"),
    "margin": ("毛利", "Margin"),
    "profit": ("净利润", "Net profit"),
    "campaign_bi": ("档期中心", "Campaigns"),
    "expenses": ("经营收支", "Finances"),
    "b2b": ("B2B 订单", "B2B orders"),
    "feedback": ("客户反馈", "Feedback"),
    "lazada": ("Lazada", "Lazada"),
    "product_category_sales": ("品类分析", "Categories"),
    "market_insight": ("脱敏数据", "Market insights"),
    "bulk_inventory": ("批量入库", "Bulk import"),
    "inventory_settings": ("商品设置", "SKU settings"),
    "history": ("历史记录", "Archive"),
    "inbound": ("入库对账", "Inbound"),
}


@lru_cache(maxsize=1)
def _styles():
    return Path(__file__).with_name("erp_desktop_nav.css").read_text(encoding="utf-8")


def apply_styles():
    try:
        css = _styles()
    except FileNotFoundError:
        return False
    st.html(f"<style>{css}</style>")
    return True


def render(page, options, translate, systems, current_system, change_system):
    def change_page(target):
        if target in options:
            st.session_state.admin_page = target

    with st.container(key="taka_desktop_nav", gap="small"):
        if len(systems) > 1:
            with st.container(key="taka_desktop_scopes", horizontal=True, gap="xxsmall",
                              vertical_alignment="center"):
                st.caption(translate("当前系统", "Current system"), width="content")
                for key, label in systems.items():
                    st.button(label, key=f"taka_desktop_scope_{key}", type="secondary" if key == current_system else "tertiary",
                              on_click=change_system, args=(key,))
        for index, row in enumerate((options[:8], options[8:])):
            if not row:
                continue
            with st.container(key=f"taka_desktop_row_{index}", horizontal=True, gap="xxsmall"):
                for key in row:
                    st.button(translate(*LABELS[key]), key=f"taka_desktop_page_{key}",
                              type="primary" if key == page else "tertiary",
                              on_click=change_page, args=(key,))
