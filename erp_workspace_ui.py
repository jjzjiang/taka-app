"""Shared navigation and visual shell for the existing ERP screens."""

from base64 import b64encode
from functools import lru_cache
from html import escape
from pathlib import Path

import streamlit as st


BRAND_NAME = "RRMountainsong Retail"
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
MOBILE_TABS = {
    "pos": ("收银", "Checkout", "point_of_sale"),
    "inventory": ("库存", "Stock", "inventory_2"),
    "sales": ("销售", "Sales", "receipt_long"),
    "staff": ("考勤", "Staff", "schedule"),
    "inbound": ("入库", "Inbound", "move_to_inbox"),
    "b2b": ("B2B", "B2B", "handshake"),
    "history": ("历史", "Archive", "history"),
    "inventory_settings": ("建档", "Setup", "settings"),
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


def mobile_destinations(options):
    return options[:4], options[4:]


@lru_cache(maxsize=1)
def _css():
    return Path(__file__).with_name("erp_workspace.css").read_text(encoding="utf-8")


def apply_styles():
    st.html(f"<style>{_css()}</style>")


@lru_cache(maxsize=2)
def _brand_asset(name):
    path = Path(__file__).with_name(name)
    if not path.is_file():
        return ""
    return f"data:image/svg+xml;base64,{b64encode(path.read_bytes()).decode('ascii')}"


def _brand_markup():
    mark = _brand_asset("rrmountainsong-mark.svg")
    venue = _brand_asset("takashimaya-mark.svg")
    logo = f'<img class="taka-mark" src="{mark}" alt="">' if mark else '<span class="taka-mark taka-mark-fallback" aria-hidden="true">RR</span>'
    partner = f'<span class="taka-partner"><img src="{venue}" alt="Takashimaya"></span>' if venue else ""
    return logo, f'<span class="taka-wordmark">{BRAND_NAME}{partner}</span>'


def masthead(title, detail=""):
    logo, wordmark = _brand_markup()
    st.html(
        f'<header class="taka-masthead">{logo}'
        f'<div class="taka-heading">{wordmark}<h1>{escape(title)}</h1></div>'
        f'<span class="taka-context">{escape(detail)}</span></header>'
    )


def side_brand():
    logo, wordmark = _brand_markup()
    st.html(f'<div class="taka-side-brand">{logo}{wordmark}</div>')


def select_page(page, options, translate, role):
    key = "taka_workspace_destination"
    if st.session_state.get(key) != page:
        st.session_state[key] = page

    def change_page():
        st.session_state.admin_page = st.session_state[key]

    labels = {item: page_label(item, translate, role) for item in options}
    with st.container(key="taka_desktop_pages"):
        st.selectbox(translate("工作台页面", "Workspace page"), options, key=key,
                     format_func=labels.get, on_change=change_page)


def mobile_bar(page, options, translate, role):
    if len(options) < 2:
        return
    pinned, extra = mobile_destinations(options)

    def go(target):
        if target in options:
            st.session_state.admin_page = target

    with st.container(key="taka_mobile_bar"):
        columns = st.columns(len(pinned) + bool(extra), gap=None, wrap=False)
        for column, target in zip(columns, pinned):
            cn, en, icon = MOBILE_TABS[target]
            column.button(translate(cn, en), key=f"taka_mobile_{target}", width="stretch",
                          type="primary" if page == target else "tertiary",
                          icon=f":material/{icon}:", on_click=go, args=(target,))
        if extra:
            with columns[-1].popover(translate("更多", "More"), key=f"taka_mobile_more_{page}",
                                    width="stretch", icon=":material/more_horiz:",
                                    type="primary" if page in extra else "tertiary"):
                with st.container(key="taka_mobile_page_list"):
                    for target in extra:
                        st.button(page_label(target, translate, role), key=f"taka_mobile_{target}",
                                  width="stretch", type="primary" if page == target else "tertiary",
                                  on_click=go, args=(target,))
