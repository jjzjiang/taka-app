from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import csv
import io
import re
from uuid import uuid4

import streamlit as st

from retail_api import RetailError
from inventory_import import LOCATION_COLUMNS, parse_items, template


PAGE_SIZE = 50
INVENTORY_MODES = {"opening": "批量建档", "receive": "批量入库", "count": "批量盘点", "transfer": "货位调拨"}
LEGACY_SHEETS = {
    "Stock": "旧钛杯库存", "Silk_Stock": "丝绸库存", "NewTi_Stock": "新钛杯库存", "Ceramic_Stock": "景德镇瓷器库存",
    "Sales": "旧钛杯销售", "Silk_Sales": "丝绸销售", "NewTi_Sales": "新钛杯销售", "Ceramic_Sales": "景德镇瓷器销售",
    "Attendance": "考勤", "Employee": "员工档案", "B2B_Orders": "B2B 订单", "Feedback": "客户反馈",
    "Restock_Log": "补货与库存操作", "Traffic_Log": "客流", "Campaigns": "档期", "Staff_Purchases": "员工内购",
    "Lazada_Sales": "Lazada 销售", "Market_Insight_Snapshots": "市场观察", "Operating_Expenses": "经营支出",
}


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
    fields = list(dict.fromkeys(key for row in rows for key in row))
    writer = csv.writer(csv_file)
    writer.writerow([csv_value(field) for field in fields])
    for row in rows:
        writer.writerow([csv_value(row.get(field)) for field in fields])
    st.download_button("导出当前页 CSV", csv_file.getvalue().encode("utf-8-sig"), filename, "text/csv")


def csv_value(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def legacy_history(api):
    st.subheader("历史资料")
    st.caption("从 Google Sheets 迁移的历史记录，可查询和导出。")
    sheets = {item["sheet_name"]: item["row_count"] for item in api.rpc("taka_pos_legacy_sheets", {})}
    if not sheets:
        st.info("还没有导入历史资料。")
        return
    selected = st.selectbox("历史工作表", list(sheets),
                            format_func=lambda name: f"{LEGACY_SHEETS.get(name, name)} · {sheets[name]} 条")
    search = st.text_input("搜索历史记录", max_chars=120).strip()
    key = f"legacy_history_{selected}_{search}"
    offset = (st.session_state.get(key, 1) - 1) * PAGE_SIZE
    result = api.rpc("taka_pos_legacy_sheet_rows", {"p_sheet": selected, "p_search": search, "p_offset": offset})
    rows = [item["cells"] for item in result["rows"]]
    select_page(key, result["count"], rows)
    display_rows(rows, f"taka-history-{selected}.csv")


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
    if key not in st.session_state:
        st.session_state[key] = api.admin_catalog(system)
    products = st.session_state[key]
    query = st.text_input("搜索商品", placeholder="商品、颜色或 SKU", key=f"{key}_search")
    visible = matching_products(products, query)
    rows = [
        {"SKU": p["sku"], "商品": p["name"], "颜色": p["color"],
         "展示": p["display"], "货柜": p["cabinet"], "储物间": p["storage"],
         "可售库存": stock_total(p), "坏货": p["damaged"], "单价": money(p["list_price_cents"]),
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
        "cabinet": 0, "display": 0, "storage": 0, "damaged": 0, "active": True,
        "unit_cost_cents": None, "unit_cost_cny_cents": None, "expected_received": None,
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
            cost, cost_cny, ordered = st.columns(3, wrap=True)
            cost_sgd_value = optional_decimal_input(cost, "进价成本 SGD", defaults["unit_cost_cents"], 99999.0)
            cost_cny_value = optional_decimal_input(cost_cny, "人民币进价 CNY", defaults["unit_cost_cny_cents"], 999990.0)
            ordered_value = ordered.number_input("应收到数量", min_value=0, max_value=4000000, step=1,
                                                 value=defaults["expected_received"])
            cabinet, display, storage, damaged = st.columns(4, wrap=True)
            values = {
                "name": name, "color": color,
                "list_price_cents": int((Decimal(str(price)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)),
                "unit_cost_cents": cost_sgd_value,
                "unit_cost_cny_cents": cost_cny_value,
                "expected_received": ordered_value,
                "cabinet": cabinet.number_input("货柜", min_value=0, max_value=1000000, value=defaults["cabinet"]),
                "display": display.number_input("展示", min_value=0, max_value=1000000, value=defaults["display"]),
                "storage": storage.number_input("储物间", min_value=0, max_value=1000000, value=defaults["storage"]),
                "damaged": damaged.number_input("坏货", min_value=0, max_value=1000000, value=defaults["damaged"]),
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


def optional_decimal_input(column, label, cents, maximum):
    value = column.number_input(label, min_value=0.0, max_value=maximum, step=0.01, format="%.2f",
                                value=None if cents is None else cents / 100)
    return None if value is None else int((Decimal(str(value)) * 100).quantize(Decimal(1)))


def preview_table(items):
    return [{
        "SKU": item["sku"], "商品": item["values"]["name"], "颜色": item["values"]["color"],
        **{label: f"{(item['expected'] or {}).get(location, 0)} → {item['values'][location]}"
           for location, label in LOCATION_COLUMNS.items()},
        "备注": item["note"],
    } for item in items]


def preview_transfer(chosen, source, destination, quantity):
    if chosen is None or source == destination:
        raise ValueError("请选择商品，以及不同的来源和目标库位。")
    if chosen[source] < quantity or chosen[destination] + quantity > 1_000_000:
        raise ValueError("来源库存不足或目标库位数量超出上限。")
    values = chosen.copy()
    values[source] -= quantity
    values[destination] += quantity
    return [{"sku": chosen["sku"], "expected": chosen, "values": values, "note": ""}]


def inventory_operations(api, system, today):
    op = st.selectbox("库存操作", [*INVENTORY_MODES, "history"],
                      format_func=lambda option: INVENTORY_MODES.get(option, "出入库流水"))
    key = f"stock_operation_{system}_{op}"
    if op == "history":
        offset = (st.session_state.get(key, 1) - 1) * PAGE_SIZE
        history = api.rpc("taka_pos_admin_inventory_history", {"p_system": system, "p_offset": offset})
        rows = [{"日期": row["business_date"], "批次": row["reference"], "操作": INVENTORY_MODES[row["mode"]],
                 "操作人": row["display_name"], "SKU 数": row["row_count"], "备注": row["note"]}
                for row in history["rows"]]
        select_page(key, history["count"], rows)
        display_rows(rows, f"inventory-batches-{system}.csv")
        if rows:
            reference = st.selectbox("查看批次明细", [row["批次"] for row in rows], index=None)
            if reference:
                items = api.rpc("taka_pos_admin_inventory_batch_details", {"p_system": system, "p_reference": reference})
                st.dataframe(preview_table(items), hide_index=True, width="stretch")
        return

    catalog_key = f"admin_inventory_{system}"
    if catalog_key not in st.session_state:
        st.session_state[catalog_key] = api.admin_catalog(system)
    catalog = st.session_state[catalog_key]
    if op != "transfer":
        st.download_button("下载 Excel 模板", template(op, catalog), f"{INVENTORY_MODES[op]}.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        if op == "count" and len(catalog) > 300:
            st.caption("盘点模板预填前 300 个商品。可替换商品名称、颜色或 SKU，按每批最多 300 个商品导入。")
    with st.form(f"{key}_input"):
        operation_date = st.date_input("业务日期", value=today())
        ref = st.text_input("到货批次编号", max_chars=60).strip().upper() if op == "receive" else ""
        note = st.text_input("批次备注", max_chars=500).strip()
        if op == "transfer":
            products = {product["sku"]: product for product in catalog}
            selected = st.selectbox("商品", list(products), index=None,
                                    format_func=lambda sku: f"{products[sku]['name']} · {sku}")
            locations = [place for place in LOCATION_COLUMNS if place != "damaged"]
            source = st.selectbox("从库位", locations, format_func=LOCATION_COLUMNS.get)
            destination = st.selectbox("至库位", locations, index=1, format_func=LOCATION_COLUMNS.get)
            quantity = st.number_input("调拨数量", min_value=1, max_value=1_000_000, step=1)
        else:
            if op == "count":
                st.caption("填 0 表示盘点数量为零，留空表示保留该库位数量。")
            upload = st.file_uploader("上传库存表", type=["xlsx", "csv"])
        prepare = st.form_submit_button("预览库存变化")

    state_key = f"{key}_preview"
    if prepare:
        st.session_state.pop(state_key, None)
        if op == "receive" and not re.fullmatch(r"[A-Z0-9][A-Z0-9._/-]{0,59}", ref):
            st.warning("请填到货批次编号，可以使用英文、数字、点、短线、下划线或斜杠。")
            return
        try:
            latest = api.admin_catalog(system)
            st.session_state[catalog_key] = latest
            if op == "transfer":
                chosen = next((product for product in latest if product["sku"] == selected), None)
                items = preview_transfer(chosen, source, destination, quantity)
            elif upload is None:
                raise ValueError("请先上传 Excel 或 CSV。")
            else:
                items = parse_items(upload.name, upload.getvalue(), op, system, latest, operation_date)
        except ValueError as error:
            st.warning(str(error))
            return
        st.session_state[state_key] = {"p_system": system, "p_mode": op, "p_reference": ref or uuid4().hex.upper(),
                                       "p_business_date": operation_date.isoformat(), "p_note": note, "p_rows": items}

    if payload := st.session_state.get(state_key):
        st.caption(f"预览 · {payload['p_business_date']} · {payload['p_reference']}")
        st.dataframe(preview_table(payload["p_rows"]), hide_index=True, width="stretch")
        if st.button("确认保存本批", type="primary", key=f"{key}_save"):
            try:
                count = api.rpc("taka_pos_admin_inventory_batch", payload)
            except RetailError as error:
                if error.message in {"TAKA_ADMIN_STOCK_CHANGED", "TAKA_ADMIN_SKU_EXISTS", "TAKA_INVENTORY_REFERENCE_USED"}:
                    st.session_state.pop(state_key, None)
                    refresh_snapshot(catalog_key)
                raise
            st.session_state.pop(state_key, None)
            st.session_state.catalogs.pop(system, None)
            refresh_snapshot(catalog_key)
            st.session_state.admin_flash = f"{INVENTORY_MODES[op]}已保存，共 {count} 个 SKU。"
            st.rerun()


def margin(api, system, today, money):
    dates = date_filters(today(), "admin_margin")
    if dates is None:
        return
    items = api.rpc("taka_pos_admin_margin", {"p_system": system, **dates})
    revenue = sum(item["revenue_cents"] for item in items)
    known_revenue = sum(item["costed_revenue_cents"] for item in items)
    costs = sum(item["cost_cents"] for item in items)
    missing = sum(item["missing_cost"] for item in items)
    st.metric("POS 营业额", money(revenue))
    st.metric("已录成本订单的商品毛利", money(known_revenue - costs))
    st.caption("商品毛利按结账时的 SGD 进价计算，未扣商场抽成和运营费用。")
    if missing:
        st.warning(f"{missing} 笔订单缺少商品成本，未计入商品毛利。")
    rows = [{"日期": line["sale_date"], "订单数": line["orders"], "营业额 SGD": line["revenue_cents"] / 100,
             "已录成本订单毛利 SGD": (line["costed_revenue_cents"] - line["cost_cents"]) / 100,
             "缺成本订单": line["missing_cost"]} for line in items]
    display_rows(rows, f"margin-{system}.csv")


def staff_permissions(api, system, systems, allowed):
    st.subheader("员工账号")
    key = f"admin_staff_{system}"
    if st.button("刷新员工名单", key=f"{key}_refresh"):
        refresh_snapshot(key)
    roster = saved_snapshot(api, key, "taka_pos_admin_staff", system)
    aliases = {
        row["user_id"]: row["username"]
        for row in api.rpc("taka_pos_admin_login_names", {"p_system": system})
    }
    if roster:
        st.dataframe([
            {"登录账号": aliases.get(item["user_id"], ""), "员工": item["display_name"],
             "角色": "管理员" if item["is_admin"] else "员工",
             "品类": "、".join(systems[value] for value in item["systems"]),
             "状态": "启用" if item["enabled"] else "停用"}
            for item in roster
        ], hide_index=True, width="stretch")
    editable = {item["user_id"]: item for item in roster if not item["is_admin"]}
    selected = st.selectbox(
        "管理员工账号", [None, *editable],
        format_func=lambda uid: f"{editable[uid]['display_name']} · {aliases.get(uid, uid[-8:])}"
        if uid else "新增员工账号",
        key=f"{key}_select",
    )
    loaded = editable.get(selected)
    version = st.session_state.get(f"{key}_version", 0)
    with st.form(f"{key}_edit_{selected}_{version}", clear_on_submit=loaded is None):
        if loaded is None:
            username = st.text_input("登录账号", max_chars=32, placeholder="例如 staff-01").strip().lower()
            password = st.text_input("初始密码", type="password", max_chars=72, autocomplete="new-password")
        name = st.text_input("员工姓名", value=loaded["display_name"] if loaded else "", max_chars=100).strip()
        current = loaded["systems"] if loaded else [system]
        selected_systems = st.multiselect("可进入品类", allowed, default=current, format_func=systems.get)
        if loaded is not None:
            enabled = st.checkbox("允许登录", value=loaded["enabled"])
        submitted = st.form_submit_button("新增账号" if loaded is None else "保存员工权限", type="primary")
    if not submitted:
        return
    if not name or not selected_systems:
        st.warning("请填写员工姓名并分配至少一个品类。")
        return
    if loaded is None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,31}", username):
            st.warning("账号用 2–32 个英文字母、数字、短线或下划线，并以字母或数字开头。")
            return
        if len(password) < 8 or len(password.encode("utf-8")) > 72:
            st.warning("请设置至少 8 位的初始密码。")
            return
        api.create_staff_account(username, name, password, selected_systems)
        notice = f"账号 {username} 已创建。员工可在登录页选择这个账号。"
    else:
        api.rpc("taka_pos_admin_save_staff", {
            "p_system": system, "p_user_id": selected, "p_expected": loaded,
            "p_display_name": name, "p_systems": selected_systems, "p_enabled": enabled,
        })
        notice = "员工权限已更新。"
    for category in allowed:
        refresh_snapshot(f"admin_staff_{category}")
    st.session_state.admin_flash = notice
    st.rerun()


def admin_workbench(api, staff, systems, today, money, order_number, matching_products, stock_total, show_error):
    allowed = [key for key in systems if key in staff["systems"]]
    if not allowed:
        st.warning("这个管理员还没有分配品类。")
        return
    view = st.selectbox("管理员页面", ["库存", "库存操作", "销售", "商品毛利", "考勤", "员工权限", "历史资料"], key="admin_view")
    if view == "历史资料":
        try:
            legacy_history(api)
        except RetailError as error:
            show_error(error)
        return
    system = st.selectbox("管理品类", allowed, format_func=systems.get, key="admin_system")
    if notice := st.session_state.pop("admin_flash", None):
        st.success(notice)
    try:
        if view == "库存":
            inventory(api, system, money, matching_products, stock_total)
        elif view == "库存操作":
            inventory_operations(api, system, today)
        elif view == "销售":
            sales(api, system, today, money, order_number)
        elif view == "商品毛利":
            margin(api, system, today, money)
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
