"""Shared navigation and visual shell for the existing ERP screens."""

from functools import lru_cache
from html import escape
from pathlib import Path

import streamlit as st


PAGES = {
    "pos": ("收银工作台", "Checkout"),
    "inventory": ("实时库存", "Inventory"),
    "sales": ("销售记录", "Sales records"),
    "margin": ("毛利分析", "Gross margin"),
    "staff": ("考勤与员工", "Attendance & staff"),
    "profit": ("净利润", "Net profit"),
    "campaign_bi": ("档期中心 / BI", "Campaigns / BI"),
    "b2b": ("B2B 订单", "B2B orders"),
    "feedback": ("客户反馈", "Customer feedback"),
    "lazada": ("Lazada 销售", "Lazada sales"),
    "product_category_sales": ("品类销售分析", "Category analysis"),
    "market_insight": ("脱敏数据 / 市场洞察", "Market insights"),
    "expenses": ("经营收支", "Income & expenses"),
    "bulk_inventory": ("批量建档 / 入库", "Bulk inventory import"),
    "inventory_settings": ("商品建档与库存设置", "Product & inventory settings"),
    "history": ("旧品牌历史记录", "Archived brand records"),
    "inbound": ("入库对账", "Inbound records"),
    "market_insight_preview": ("市场洞察预览", "Market insights preview"),
    "showcase": ("市场洞察", "Market insights"),
    "jewel": ("Jewel 档期运营", "Jewel operations"),
}


def allowed_pages(role, system, paused=False):
    if role == "admin":
        if paused:
            return ("history", "inventory_settings")
        return (
            "pos", "inventory", "sales", "staff", "margin", "profit", "campaign_bi",
            "expenses", "b2b", "feedback",
            *(("lazada", "product_category_sales", "market_insight") if system == "titanium" else ()),
            "bulk_inventory", "inventory_settings",
        )
    return {
        "employee": ("pos", "inventory", "sales", "staff"),
        "supplier": ("inventory", "sales", "inbound", "b2b"),
        "showcase": ("showcase",),
        "jewel": ("jewel",),
    }.get(role, ())


def resolve_page(role, system, requested, paused=False):
    options = allowed_pages(role, system, paused)
    if requested == "market_insight_preview" and "market_insight" in options:
        return requested
    if requested in options:
        return requested
    return options[0] if options else None


def page_label(page, translate, role=None):
    if role == "employee" and page == "staff":
        return translate("考勤与我的提成", "Timeclock & my commission")
    if role == "employee" and page == "sales":
        return translate("我的销售记录", "My sales records")
    return translate(*PAGES[page])


@lru_cache(maxsize=1)
def _css():
    return Path(__file__).with_name("erp_workspace.css").read_text(encoding="utf-8")


def apply_styles():
    st.html(f"<style>{_css()}</style>")


def masthead(title, detail=""):
    st.html(
        '<header class="taka-masthead"><span class="taka-mark" aria-hidden="true">T</span>'
        f'<div class="taka-heading"><span>TAKA RETAIL</span><h1>{escape(title)}</h1></div>'
        f'<span class="taka-context">{escape(detail)}</span></header>'
    )


def side_brand():
    st.html('<div class="taka-side-brand"><span class="taka-mark" aria-hidden="true">T</span>'
            '<strong>TAKA RETAIL</strong></div>')


def select_page(page, options, translate, role):
    key = "taka_workspace_destination"
    if st.session_state.get(key) != page:
        st.session_state[key] = page

    def change_page():
        st.session_state.admin_page = st.session_state[key]

    labels = {item: page_label(item, translate, role) for item in options}
    st.selectbox(translate("工作台页面", "Workspace page"), options, key=key,
                 format_func=labels.get,
                 on_change=change_page)
