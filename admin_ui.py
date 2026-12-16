from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import csv
import io
from uuid import UUID

import streamlit as st

from retail_api import RetailError


PAGE_SIZE = 50


def select_page(key, count, rows):
    pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    if pages == 1:
        return
    current = min(st.session_state.get(key, 1), pages)
    st.session_state[key] = current
    st.number_input(f"页码（共 {pages} 页）", min_value=1, max_value=pages, step=1, key=key)
    if not rows and current > 1:
        st.info("当前页暂时没有记录，可以切回前一页。")


def date_filters(today, key):
    left, right = st.columns(2, wrap=True)
    start = left.date_input("开始日期", value=today - timedelta(days=6), key=f"{key}_start")
    end = right.date_input("结束日期", value=today, key=f"{key}_end")
    if not start or not end or end < start or (end - start).days > 366:
        st.warning("请选择有效的日期范围，最多可查 367 天。")
        return None
    return {"p_start": start.isoformat(), "p_end": end.isoformat()}


def display_rows(rows, filename):
    if not rows:
        st.info("当前没有记录。")
        return
    st.dataframe(rows, hide_index=True, width="stretch")
    csv_file = io.StringIO()
    writer = csv.DictWriter(csv_file, fieldnames=list(rows[0]))
    writer.writeheader()
    for row in rows:
        writer.writerow({
            key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
            for key, value in row.items()
        })
    st.download_button("导出当前页 CSV", csv_file.getvalue().encode("utf-8-sig"), filename, "text/csv")


def sales(api, system, today, money, order_number):
    st.subheader("销售流水")
    dates = date_filters(today(), "admin_sales")
    if dates is None:
        return
    key = f"admin_sales_page_{system}_{dates['p_start']}_{dates['p_end']}"
    offset = (st.session_state.get(key, 1) - 1) * PAGE_SIZE
    result = api.rpc("taka_pos_admin_sales", {"p_system": system, "p_offset": offset, **dates})
    left, right = st.columns(2, wrap=True)
    left.metric("订单数", result["count"])
    right.metric("营业额", money(result["total_cents"]))
    rows = []
    for order in result["rows"]:
        rows.append({
            "日期": order["sale_date"],
            "订单号": order_number(order["request_id"]),
            "店员": order["display_name"],
            "件数": sum(line["quantity"] for line in order["lines"]),
            "金额 SGD": order["total_cents"] / 100,
        })
    select_page(key, result["count"], rows)
    display_rows(rows, f"sales-{system}.csv")
    if result["rows"]:
        by_id = {order_number(order["request_id"]): order for order in result["rows"]}
        order_id = st.selectbox("查看订单商品", list(by_id), index=None, key=f"{key}_details")
        if order_id:
            st.dataframe([
                {"商品": line["name"], "颜色": line["color"], "数量": line["quantity"],
                 "成交单价 SGD": line["unit_cents"] / 100}
                for line in by_id[order_id]["lines"]
            ], hide_index=True, width="stretch")


def attendance(api, system, systems, today):
    st.subheader("全员考勤")
    dates = date_filters(today(), "admin_shift")
    if dates is None:
        return
    shared = st.checkbox("包含共用班次")
    key = f"admin_attendance_{system}_{dates['p_start']}_{dates['p_end']}_{shared}"
    offset = (st.session_state.get(key, 1) - 1) * PAGE_SIZE
    result = api.rpc("taka_pos_admin_attendance", {
        "p_system": system, "p_include_shared": shared, "p_offset": offset, **dates,
    })
    left, right = st.columns(2, wrap=True)
    left.metric("班次", result["count"])
    right.metric("总工时", f"{result['minutes'] / 60:.2f} 小时")
    rows = []
    for shift in result["rows"]:
        end = shift["shift_end"][:5]
        if shift["shift_end"] < shift["shift_start"]:
            end += "（次日）"
        rows.append({
            "日期": shift["work_date"], "店员": shift["display_name"],
            "品类": systems.get(shift["system"], "共用"), "上班": shift["shift_start"][:5],
            "下班": end, "工时（分钟）": shift["minutes"],
        })
    select_page(key, result["count"], rows)
    display_rows(rows, f"attendance-{system}.csv")


def saved_snapshot(api, key, rpc_name, system):
    if key not in st.session_state:
        st.session_state[key] = api.rpc(rpc_name, {"p_system": system})
    return st.session_state[key]


def refresh_snapshot(key):
    st.session_state.pop(key, None)
    version_key = f"{key}_version"
    st.session_state[version_key] = st.session_state.get(version_key, 0) + 1


def inventory(api, system, money, matching_products, stock_total):
    st.subheader("库存与产品")
    key = f"admin_inventory_{system}"
    if st.button("刷新库存", key=f"{key}_refresh"):
        refresh_snapshot(key)
    products = saved_snapshot(api, key, "taka_pos_admin_inventory", system)
    query = st.text_input("搜索商品", placeholder="商品、颜色或 SKU", key=f"{key}_search")
    visible = matching_products(products, query)
    rows = [
        {"SKU": p["sku"], "商品": p["name"], "颜色": p["color"],
         "展示": p["display"], "货柜": p["cabinet"], "储物间": p["storage"],
         "总库存": stock_total(p), "单价": money(p["list_price_cents"]),
         "状态": "在售" if p["active"] else "下架"}
        for p in visible
    ]
    display_rows(rows, f"inventory-{system}.csv")
    indexed = {p["sku"]: p for p in visible}
    selected = st.selectbox(
        "编辑库存或新增商品", [None, *indexed],
        format_func=lambda sku: f"{indexed[sku]['name']} · {sku}" if sku else "新增商品",
        key=f"{key}_select",
    )
    loaded = indexed.get(selected)
    version = st.session_state.get(f"{key}_version", 0)
    defaults = loaded or {
        "sku": "", "name": "", "color": "", "list_price_cents": 0,
        "cabinet": 0, "display": 0, "storage": 0, "active": True,
    }
    with st.expander("编辑商品与库存" if loaded else "新增商品"):
        with st.form(f"{key}_edit_{selected}_{version}"):
            sku = st.text_input("SKU", value=defaults["sku"], max_chars=60, disabled=bool(loaded)).strip()
            name = st.text_input("商品名称", value=defaults["name"], max_chars=300).strip()
            color = st.text_input("颜色", value=defaults["color"], max_chars=100).strip()
            price = st.number_input(
                "售价 SGD", min_value=0.0, max_value=99999.0,
                step=0.01, format="%.2f", value=defaults["list_price_cents"] / 100,
            )
            cabinet, display, storage = st.columns(3, wrap=True)
            values = {
                "name": name, "color": color,
                "list_price_cents": int((Decimal(str(price)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)),
                "cabinet": cabinet.number_input("货柜", min_value=0, max_value=1000000, value=defaults["cabinet"]),
                "display": display.number_input("展示", min_value=0, max_value=1000000, value=defaults["display"]),
                "storage": storage.number_input("储物间", min_value=0, max_value=1000000, value=defaults["storage"]),
                "active": st.checkbox("在售", value=defaults["active"]),
            }
            submitted = st.form_submit_button("保存商品及库存", type="primary")
        if submitted:
            if not sku or not name:
                st.warning("请填写 SKU 和商品名称。")
                return
            api.rpc("taka_pos_admin_save_product", {
                "p_system": system, "p_sku": sku, "p_expected": loaded, "p_values": values,
            })
            refresh_snapshot(key)
            st.session_state.catalogs.pop(system, None)
            st.session_state.admin_flash = f"已保存 {sku}。"
            st.rerun()


def staff_permissions(api, system, systems, allowed):
    st.subheader("员工品类权限")
    key = f"admin_staff_{system}"
    if st.button("刷新员工名单", key=f"{key}_refresh"):
        refresh_snapshot(key)
    roster = saved_snapshot(api, key, "taka_pos_admin_staff", system)
    if roster:
        st.dataframe([
            {"员工": item["display_name"], "角色": "管理员" if item["is_admin"] else "员工",
             "品类": "、".join(systems[value] for value in item["systems"]),
             "状态": "启用" if item["enabled"] else "停用"}
            for item in roster
        ], hide_index=True, width="stretch")
    editable = {item["user_id"]: item for item in roster if not item["is_admin"]}
    selected = st.selectbox("管理账号", [None, *editable],
        format_func=lambda uid: f"{editable[uid]['display_name']} · {uid[-8:]}" if uid else "为已有登录账号分配权限",
        key=f"{key}_select")
    loaded = editable.get(selected)
    version = st.session_state.get(f"{key}_version", 0)
    with st.form(f"{key}_edit_{selected}_{version}"):
        if loaded is None:
            st.caption("先在 Supabase Authentication 创建并确认登录账号，再填写该账号的 User UID。")
        account = st.text_input("User UID", value=selected or "", disabled=bool(loaded)).strip()
        name = st.text_input("员工显示名称", value=loaded["display_name"] if loaded else "", max_chars=100).strip()
        current = loaded["systems"] if loaded else [system]
        selected_systems = st.multiselect("可进入品类", allowed, default=current, format_func=systems.get)
        enabled = st.checkbox("允许登录", value=loaded["enabled"] if loaded else True)
        submitted = st.form_submit_button("保存员工权限", type="primary")
    if not submitted:
        return
    try:
        uid = str(UUID(account))
    except ValueError:
        st.warning("请填写有效的 User UID。")
        return
    if not name or not selected_systems:
        st.warning("请填写员工名称并分配至少一个品类。")
        return
    api.rpc("taka_pos_admin_save_staff", {
        "p_system": system, "p_user_id": uid, "p_expected": loaded,
        "p_display_name": name, "p_systems": selected_systems, "p_enabled": enabled,
    })
    refresh_snapshot(key)
    st.session_state.admin_flash = "员工权限已更新。"
    st.rerun()


def admin_workbench(api, staff, systems, today, money, order_number, matching_products, stock_total, show_error):
    allowed = [key for key in systems if key in staff["systems"]]
    if not allowed:
        st.warning("这个管理员还没有分配品类。")
        return
    view = st.segmented_control(
        "管理员页面", ["库存", "销售", "考勤", "员工权限"],
        default="库存", required=True, key="admin_view", label_visibility="collapsed",
    )
    system = st.selectbox("管理品类", allowed, format_func=systems.get, key="admin_system")
    if notice := st.session_state.pop("admin_flash", None):
        st.success(notice)
    try:
        if view == "库存":
            inventory(api, system, money, matching_products, stock_total)
        elif view == "销售":
            sales(api, system, today, money, order_number)
        elif view == "考勤":
            attendance(api, system, systems, today)
        else:
            staff_permissions(api, system, systems, allowed)
    except RetailError as error:
        show_error(error)
        if error.message == "TAKA_ADMIN_STOCK_CHANGED":
            refresh_snapshot(f"admin_inventory_{system}")
        if error.message == "TAKA_ADMIN_STAFF_CHANGED":
            refresh_snapshot(f"admin_staff_{system}")
