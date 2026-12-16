from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from admin_ui import admin_workbench
from retail_api import Config, RetailApi, RetailError


SYSTEMS = {
    "titanium_new": "钛杯新品牌", "silk": "丝绸", "titanium": "钛杯", "ceramic": "景德镇瓷器",
}
DISCOUNTS = {
    "原价": 100, "95 折": 95, "9 折": 90, "85 折": 85,
    "8 折": 80, "75 折": 75, "7 折": 70, "半价": 50,
}
ERRORS = {
    "network": "连接 Supabase 超时或中断。请检查网络后重试。",
    "invalid_credentials": "邮箱或密码有误，请再核对一下。",
    "email_not_confirmed": "这个邮箱还没在 Supabase 确认。",
    "otp_expired": "验证码无效或已过期。请联系店长重新发送邀请。",
    "weak_password": "这个密码未达到正式系统的要求，请换一个更长、更难猜的密码。",
    "staff_access_required": "请先在 Supabase 为这个账号开通店员权限。",
    "sign_in_required": "登录已过期，请重新登录。",
    "refresh_token_not_found": "登录已过期，请重新登录。",
    "refresh_token_already_used": "登录已过期，请重新登录。",
    "TAKA_ACCESS_DENIED": "这个账号没有该品类的操作权限。",
    "TAKA_INSUFFICIENT_STOCK": "库存不足，请刷新库存并核对购物车。",
    "TAKA_INVALID_ORDER": "请检查订单数量、单价及交易日期。",
    "TAKA_INVALID_SHIFT": "请核对考勤日期和上下班时间。",
    "TAKA_ADMIN_ACCESS_DENIED": "该账号没有执行这项管理员操作的权限。",
    "TAKA_ADMIN_INVALID_FILTER": "请重新核对日期范围和页码。",
    "TAKA_ADMIN_INVALID_PRODUCT": "请检查 SKU、售价和库存数量。",
    "TAKA_ADMIN_STOCK_CHANGED": "库存已经变化，调整没有保存。请刷新库存后再核对。",
    "TAKA_ADMIN_STAFF_CHANGED": "员工权限已经变化，调整没有保存。请刷新员工名单。",
    "TAKA_ADMIN_SKU_EXISTS": "这个 SKU 已存在，请选择已有商品或输入新 SKU。",
    "TAKA_ADMIN_INVALID_STAFF": "请核对员工名称和品类权限。",
    "TAKA_ADMIN_AUTH_USER_MISSING": "未找到已确认的登录账号。请检查 Authentication 的 User UID。",
    "TAKA_INVALID_INVENTORY_BATCH": "批次内容无效，请核对数量和库位。",
    "TAKA_INVENTORY_REFERENCE_USED": "这个批次编号已使用，请核对库存流水。",
    "TAKA_ARCHIVE_ACCESS_DENIED": "该账号还没有开通历史资料的查阅权限。",
    "production_not_ready": "正式 Supabase 项目尚未完成初始化。请联系店长。",
}


def show_error(error: RetailError):
    st.error(ERRORS.get(error.message) or ERRORS.get(error.code) or "Supabase 暂时无法完成操作，请稍后重试。")


def today() -> date:
    return datetime.now(ZoneInfo("Asia/Singapore")).date()


def money(cents: int) -> str:
    return f"S${cents / 100:,.2f}"


def stock_total(product) -> int:
    return product["cabinet"] + product["display"] + product["storage"]


def order_number(order_id: str) -> str:
    return "TAKA-" + UUID(order_id).hex[:12].upper()


def settings() -> Config:
    values = st.secrets["supabase"]
    return Config(str(values["url"]).strip().rstrip("/"), str(values["publishable_key"]).strip())


def check_production(config):
    if st.session_state.get("checked_production_url") == config.url:
        return True
    api = RetailApi(config)
    with api.client:
        try:
            ready = api.request("POST", "/rest/v1/rpc/taka_pos_production_ready", data={}) is True
        except RetailError:
            ready = False
    if ready:
        st.session_state.checked_production_url = config.url
    return ready


def login(config):
    st.markdown("用你的员工或管理员账号登录。")
    if st.session_state.pop("invitation_completed", False):
        st.success("密码已保存。请用邮箱和新密码登录。")
    with st.form("staff_login", clear_on_submit=True):
        email = st.text_input("账号邮箱", autocomplete="username")
        password = st.text_input("密码", type="password", autocomplete="current-password")
        submitted = st.form_submit_button("登录", type="primary", width="stretch")
    if st.button("使用邀请邮件设置密码"):
        st.session_state.show_invitation = True
        st.rerun()
    if not submitted:
        return
    if not email.strip() or not password:
        st.warning("请输入账号邮箱和密码。")
        return
    api = RetailApi(config)
    try:
        api.sign_in(email, password)
        staff = api.staff()
        staff["is_admin"] = api.rpc("taka_pos_admin_profile", {}) is True
        if not any(system in SYSTEMS for system in staff["systems"]):
            raise RetailError("staff_access_required")
    except RetailError as error:
        api.client.close()
        show_error(error)
    else:
        st.session_state.api = api
        st.session_state.staff = staff
        st.session_state.catalogs = {}
        st.session_state.carts = {}
        st.rerun()


def accept_invitation(config):
    st.subheader("接受正式版邀请")
    if error := st.session_state.pop("invitation_error", None):
        show_error(error)
    api = st.session_state.get("invitation_api")
    with st.form("accept_invitation", clear_on_submit=True):
        if api is None:
            email = st.text_input("邀请邮箱", autocomplete="username").strip()
            code = st.text_input("邮件验证码", max_chars=12, autocomplete="one-time-code").strip()
        else:
            st.caption("验证码已确认。请重新填写新密码。")
        password = st.text_input("新密码", type="password", autocomplete="new-password")
        password_again = st.text_input("再次输入新密码", type="password", autocomplete="new-password")
        submitted = st.form_submit_button("保存新密码", type="primary", width="stretch")
    if st.button("返回登录"):
        if api is not None:
            api.client.close()
        st.session_state.pop("invitation_api", None)
        st.session_state.pop("show_invitation", None)
        st.rerun()
    if not submitted:
        return
    if not password or password != password_again:
        st.warning("请填写两次相同的新密码。")
        return
    if api is None:
        if not email or not code.isascii() or not code.isdecimal():
            st.warning("请填写收到邀请的邮箱和邮件里的数字验证码。")
            return
        api = RetailApi(config)
        try:
            api.verify_invitation(email, code)
        except RetailError as error:
            api.client.close()
            show_error(error)
            return
        st.session_state.invitation_api = api
    try:
        api.set_password(password)
    except RetailError as error:
        if error.code in {"sign_in_required", "refresh_token_not_found", "refresh_token_already_used"}:
            st.session_state.pop("invitation_api", None)
            api.client.close()
        st.session_state.invitation_error = error
        st.rerun()
    try:
        api.logout()
    except RetailError:
        pass
    st.session_state.pop("invitation_api", None)
    st.session_state.pop("show_invitation", None)
    st.session_state.invitation_completed = True
    st.rerun()


def logout(api):
    try:
        api.logout()
    except RetailError:
        pass
    st.session_state.clear()
    st.rerun()


def show_orders(api, system):
    sale_date = st.date_input("交易日期", value=today(), key="filter_order_date")
    try:
        rows = api.orders(system=system, sale_date=sale_date)
    except RetailError as error:
        show_error(error)
        return
    if not rows:
        st.info("这天还没有销售流水。")
    for row in rows:
        label = f"{order_number(row['request_id'])} · {money(row['total_cents'])}"
        with st.expander(label):
            for line in row["lines"]:
                st.text(f"{line['name']} · {line['color']}  × {line['quantity']}  ·  {money(line['unit_cents'] * line['quantity'])}")


def attendance(api, allowed):
    allowed_scopes = {key: SYSTEMS[key] for key in allowed}
    if len(allowed_scopes) > 1:
        allowed_scopes["shared"] = "共用"
    with st.form("attendance_form"):
        date_col, scope_col = st.columns(2)
        work_date = date_col.date_input("班次日期", value=today())
        scope = scope_col.selectbox("品类", list(allowed_scopes), format_func=allowed_scopes.get)
        start_col, end_col = st.columns(2)
        starts = start_col.time_input("上班时间", value=time(10))
        ends = end_col.time_input("下班时间", value=time(18))
        submitted = st.form_submit_button("提交班次", type="primary")
    if submitted:
        try:
            result = api.rpc("taka_pos_record_shift", {
                "p_work_date": work_date.isoformat(),
                "p_shift_start": starts.isoformat(timespec="minutes"),
                "p_shift_end": ends.isoformat(timespec="minutes"),
                "p_system": scope,
            })
            st.success(f"班次已保存，共 {result[0]['minutes']} 分钟。")
        except RetailError as error:
            show_error(error)
    try:
        shifts = api.shifts()
    except RetailError as error:
        show_error(error)
        return
    for shift in shifts:
        st.text(
            f"{shift['work_date']} · {allowed_scopes.get(shift['system'], shift['system'])}"
            f"  {shift['shift_start'][:5]}–{shift['shift_end'][:5]}  ·  {shift['minutes']} 分钟"
        )


def inventory(products):
    query = st.text_input("搜库存", placeholder="商品、颜色或 SKU", key="inventory_search")
    matches = matching_products(products, query)
    if not matches:
        st.info("没有符合条件的商品。")
    for product in matches:
        name = f"{product['name']} · {product['color']} · {stock_total(product)} 件"
        with st.expander(name):
            st.text(
                f"{product['sku']}  货柜 {product['cabinet']} / 展示 {product['display']}"
                f" / 储物间 {product['storage']}"
            )


def matching_products(products, query):
    search = query.strip().casefold()
    return [
        p for p in products
        if search in f"{p['name']} {p['color']} {p['sku']}".casefold()
    ]


def add_items(products, cart, system):
    st.subheader("选商品")
    query = st.text_input("搜索", placeholder="输入商品、颜色或 SKU", key="pos_search")
    items = {p["sku"]: p for p in matching_products(products, query)}
    if not items:
        st.info("没有符合条件的商品。")
        return

    def item_label(sku):
        product = items[sku]
        return f"{product['name']} · {product['color']} · {sku}"

    sku = st.selectbox("商品", list(items), format_func=item_label, key=f"sku_{system}")
    if sku not in items:
        return
    current = items[sku]
    count_in_cart = sum(line["quantity"] for line in cart if line["sku"] == sku)
    available = stock_total(current) - count_in_cart
    st.caption(f"可补加 {max(available, 0)} 件")
    fields = st.columns(2, gap="small")
    qty = fields[0].number_input("数量", min_value=1, step=1, key=f"quantity_{system}")
    discount = fields[1].selectbox("常用折扣", list(DISCOUNTS), key=f"discount_{system}")
    cents = int((Decimal(current["list_price_cents"]) * DISCOUNTS[discount] / 100).quantize(
        Decimal(1), rounding=ROUND_HALF_UP,
    ))
    signature = (sku, discount, cents)
    if st.session_state.get("pos_price_signature") != signature or "pos_price" not in st.session_state:
        st.session_state.pos_price = cents / 100
        st.session_state.pos_price_signature = signature
    price = st.number_input("单价 SGD", min_value=0.0, max_value=99999.0, step=0.01,
                            format="%.2f", key="pos_price")
    if st.button("加入购物车", type="primary", width="stretch", disabled=qty > available):
        unit_cents = int((Decimal(str(price)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        for line in cart:
            if line["sku"] == sku and line["unit_cents"] == unit_cents:
                line["quantity"] += qty
                break
        else:
            cart.append({
                "sku": sku, "quantity": qty, "unit_cents": unit_cents,
                "name": current["name"], "color": current["color"],
            })
        st.rerun()


def clear_order_reference():
    st.session_state.pop("pending_order", None)
    if "order" in st.query_params:
        del st.query_params["order"]


def recover_order(api):
    recovered = st.query_params.get("order")
    if not recovered or st.session_state.get("pending_order"):
        return
    try:
        request_id = str(UUID(recovered))
        orders = api.orders(request_id=request_id)
    except ValueError:
        clear_order_reference()
        return
    except RetailError as error:
        show_error(error)
        st.stop()
    if orders:
        saved = orders[0]
        st.session_state.flash = f"已确认订单 {order_number(saved['request_id'])} · {money(saved['total_cents'])}"
        clear_order_reference()
        return
    st.warning("上一笔结账未找到确认记录。请先核对流水，再决定是否重新开单。")
    if st.button("已核对，开始新单"):
        clear_order_reference()
        st.rerun()
    st.stop()


def checkout(api, system, cart, request):
    if request is None:
        request = {
            "p_request_id": str(uuid4()),
            "p_system": system,
            "p_sale_date": st.session_state[f"sale_date_{system}"].isoformat(),
            "p_lines": [{key: line[key] for key in ("sku", "quantity", "unit_cents")} for line in cart],
        }
        st.session_state.pending_order = request
        st.query_params["order"] = request["p_request_id"]
    try:
        result = api.checkout(request)
    except RetailError as error:
        show_error(error)
        if error.message in {"TAKA_ACCESS_DENIED", "TAKA_INSUFFICIENT_STOCK", "TAKA_INVALID_ORDER"}:
            clear_order_reference()
            st.session_state.catalogs.pop(system, None)
            st.button("返回购物车")
        else:
            st.write("已保留同一个结账编号。点击「确认结账结果」可核对或重试。")
            # A new click reruns the script before submitting the same request.
            st.button("确认结账结果", on_click=mark_retry, key="retry_after_error")
        st.stop()
    cart.clear()
    clear_order_reference()
    st.session_state.catalogs.pop(system, None)
    st.session_state.flash = f"结账成功 · {order_number(result['request_id'])} · {money(result['total_cents'])}"
    st.rerun()


def mark_retry():
    st.session_state.retry_checkout = True


def show_cart(api, system, cart):
    st.subheader("购物车")
    request = st.session_state.get("pending_order")
    if not cart:
        st.info("购物车为空。")
        return
    for index, line in enumerate(cart):
        details, remove = st.columns([4, 1], gap="small")
        details.text(f"{line['name']} · {line['color']} × {line['quantity']}")
        details.caption(f"{money(line['unit_cents'])} / 件")
        if remove.button("移除", key=f"remove_{system}_{index}", disabled=bool(request)):
            del cart[index]
            st.rerun()
    total = sum(line["quantity"] * line["unit_cents"] for line in cart)
    st.metric("应收总额", money(total))
    st.date_input("交易日期", value=today(), key=f"sale_date_{system}", disabled=bool(request))
    label = "确认结账结果" if request else "确认结账"
    submitted = st.button(label, type="primary", width="stretch", key="checkout_submit")
    wants_retry = st.session_state.pop("retry_checkout", False)
    if submitted or (request and wants_retry):
        checkout(api, system, cart, request)


def load_catalog(api, system, refresh):
    cache = st.session_state.catalogs
    if refresh or system not in cache:
        try:
            cache[system] = api.catalog(system)
        except RetailError as error:
            show_error(error)
            if system not in cache:
                return None
    return cache[system]


@st.fragment
def workbench(api: RetailApi, staff: dict[str, Any]):
    allowed = [system for system in SYSTEMS if system in staff["systems"]]
    view = st.segmented_control(
        "工作台页面", ["收银", "库存", "销售流水", "考勤"], default="收银", required=True,
        label_visibility="collapsed",
    )
    refresh = False
    with st.container(horizontal=True, vertical_alignment="bottom"):
        system = st.selectbox("品类", allowed, format_func=SYSTEMS.get,
                              key="system", disabled=bool(st.session_state.get("pending_order")))
        if view in {"收银", "库存"}:
            refresh = st.button("刷新库存")
    if flash := st.session_state.pop("flash", None):
        st.success(flash)
    if view == "销售流水":
        show_orders(api, system)
        return
    if view == "考勤":
        attendance(api, allowed)
        return
    products = load_catalog(api, system, refresh)
    if products is None:
        return
    if view == "库存":
        inventory(products)
        return
    cart = st.session_state.carts.setdefault(system, [])
    order_col, cart_col = st.columns([1.2, 1], gap="medium", wrap=True)
    with order_col:
        if not st.session_state.get("pending_order"):
            add_items(products, cart, system)
    with cart_col:
        show_cart(api, system, cart)


def main():
    st.set_page_config(page_title="Taka 零售管理系统", layout="wide")
    st.title("Taka 零售管理系统")
    try:
        config = settings()
    except (KeyError, ValueError, StreamlitSecretNotFoundError):
        show_error(RetailError("production_not_ready"))
        return
    if not check_production(config):
        show_error(RetailError("production_not_ready"))
        return
    api = st.session_state.get("api")
    if api is None:
        if st.session_state.get("show_invitation"):
            accept_invitation(config)
        else:
            login(config)
        return
    staff = st.session_state.staff
    with st.container(horizontal=True, vertical_alignment="center"):
        role = "管理员" if staff.get("is_admin") else "店员"
        st.caption(f"{staff['display_name']} · {role}")
        if st.button("退出账号"):
            logout(api)
    recover_order(api)
    if staff.get("is_admin") and not st.session_state.get("pending_order"):
        surface = st.segmented_control(
            "工作台入口", ["管理后台", "店员工作台"], default="管理后台", required=True,
            label_visibility="collapsed",
        )
        if surface == "管理后台":
            admin_workbench(api, staff, SYSTEMS, today, money, order_number,
                            matching_products, stock_total, show_error)
            return
    workbench(api, staff)


if __name__ == "__main__":
    main()
