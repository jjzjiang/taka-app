"""The responsive till uses the same versioned stock and sales sheets as the ERP."""

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from gspread.exceptions import WorksheetNotFound


LOCATIONS = ("货柜数量", "展示数量", "储物间数量")
STOCK_COLUMNS = ("商品名称", "颜色", "售卖价格", *LOCATIONS, "已售出数量", "总库存")
SALE_COLUMNS = ("订单号", "日期", "收银员", "商品名称", "颜色", "销售数量", "成交单价", "总营业额")
ORDER_ID = re.compile(r"ORD-[0-9]{8}-[0-9]{6}-[0-9a-f]{32}")
PRODUCT_ID = re.compile(r"[0-9a-f]{32}")


class PosError(ValueError):
    pass


@dataclass(frozen=True)
class Receipt:
    order_id: str
    already_saved: bool = False


def product_id(name, color):
    identity = json.dumps([str(name).strip(), str(color).strip()], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()[:32]


def _number(value):
    try:
        number = Decimal(str(value or "0").replace(",", "").strip())
        if number.is_finite():
            return number
    except ArithmeticError:
        pass
    raise PosError("库存或销售表里有无法识别的数字，请先核对商品档案。")


def _cents(value):
    return int((_number(value) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _money(cents):
    return f"{Decimal(cents) / 100:.2f}"


def _records(rows, expected):
    if not rows:
        return []
    header = rows[0]
    if len(header) != len(set(header)) or not set(expected).issubset(header):
        raise PosError("表头与当前 POS 不匹配。请先核对工作表，未写入任何记录。")
    return [dict(zip(header, row + [""] * max(0, len(header) - len(row)))) for row in rows[1:]]


def catalog(rows):
    records = [r for r in _records(rows, STOCK_COLUMNS) if str(r["商品名称"]).strip()]
    counts = Counter(product_id(r["商品名称"], r["颜色"]) for r in records)
    result = []
    for row in records:
        name, color = row["商品名称"], row["颜色"]
        key = product_id(name, color)
        try:
            locations = [int(_number(row[col])) for col in LOCATIONS]
            cents = _cents(row["售卖价格"])
        except PosError:
            locations, cents = [0, 0, 0], -1
        result.append({"id": key, "name": name, "color": color, "unit": max(0, cents),
                       "available": max(0, sum(locations)), "locations": locations,
                       "blocked": counts[key] != 1 or cents < 0})
    return result


def parse_order(payload, scope):
    if not isinstance(payload, dict) or payload.get("scope") != scope:
        raise PosError("品类已切换，请回原来的品类重新确认订单。")
    order_id = payload.get("id")
    if not isinstance(order_id, str) or not ORDER_ID.fullmatch(order_id):
        raise PosError("订单编号无效。")
    raw_date = payload.get("date")
    if not isinstance(raw_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
        raise PosError("请选择有效的交易日期。")
    try:
        order_date = date.fromisoformat(raw_date).strftime("%Y/%m/%d")
    except ValueError as error:
        raise PosError("请选择有效的交易日期。") from error
    lines = payload.get("lines")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 100:
        raise PosError("购物车为空，或商品行数过多。")
    parsed = []
    for line in lines:
        if not isinstance(line, dict):
            raise PosError("购物车数据不完整。")
        key, qty, unit = line.get("sku"), line.get("qty"), line.get("unit")
        if not isinstance(key, str) or not PRODUCT_ID.fullmatch(key):
            raise PosError("有商品无法核对，请刷新库存。")
        if type(qty) is not int or not 1 <= qty <= 10000 or type(unit) is not int or not 0 <= unit <= 10_000_000:
            raise PosError("数量或单价不正确，请检查购物车。")
        parsed.append((key, qty, unit))
    return order_id, order_date, parsed


def _read(book, name):
    try:
        return book.worksheet(name).get_all_values()
    except WorksheetNotFound:
        return []


def checkout(book, stock_name, sales_name, scope, payload, authorize, permission_sheets=()):
    order_id, order_date, lines = parse_order(payload, scope)
    book.prefetch([stock_name, sales_name, *permission_sheets], refresh=True)
    with book.atomic():
        cashier = authorize(book, payload.get("cashier"))
        current_sales = _read(book, sales_name)
        existing = [r for r in _records(current_sales, SALE_COLUMNS) if r["订单号"] == order_id]
        if existing:
            known = Counter((product_id(r["商品名称"], r["颜色"]), int(_number(r["销售数量"])), _cents(r["成交单价"]))
                            for r in existing)
            if known != Counter(lines) or any(r["日期"] != order_date or r["收银员"] != cashier for r in existing):
                raise PosError("已有同编号但内容不同的订单。请到销售流水核对，不要重复提交。")
            return Receipt(order_id, already_saved=True)

        stock_rows = _read(book, stock_name)
        stock = _records(stock_rows, STOCK_COLUMNS)
        by_sku = {}
        for index, row in enumerate(stock, start=1):
            key = product_id(row["商品名称"], row["颜色"])
            by_sku[key] = (index, row) if key not in by_sku else None
        required = Counter()
        for key, qty, _ in lines:
            required[key] += qty
        for key, qty in required.items():
            if not by_sku.get(key):
                raise PosError("库存中有商品已移除或无法唯一匹配。请刷新后核对商品。")
            index, row = by_sku[key]
            available = [int(_number(row[name])) for name in LOCATIONS]
            if sum(available) < qty:
                raise PosError(f"{row['商品名称']} ({row['颜色']}) 库存不足：现有 {sum(available)}，需要 {qty}。")
            remaining = qty
            updated = dict(row)
            for name, count in zip(LOCATIONS, available):
                deducted = min(remaining, max(0, count))
                updated[name] = str(count - deducted)
                remaining -= deducted
            updated["总库存"] = str(sum(int(updated[name]) for name in LOCATIONS))
            updated["已售出数量"] = str(int(_number(row["已售出数量"])) + qty)
            stock_rows[index] = [updated[key] for key in stock_rows[0]] + stock_rows[index][len(stock_rows[0]):]

        new_sales = []
        sales_header = current_sales[0] if current_sales else list(SALE_COLUMNS)
        for key, qty, unit in lines:
            _, item = by_sku[key]
            row = dict(zip(SALE_COLUMNS, (order_id, order_date, cashier, item["商品名称"], item["颜色"],
                                        str(qty), _money(unit), _money(qty * unit))))
            new_sales.append([row.get(field, "") for field in sales_header])
        book.worksheet(stock_name).replace(stock_rows)
        if current_sales:
            book.worksheet(sales_name).append_rows(new_sales)
        else:
            book.add_worksheet(sales_name, rows=1000, cols=20).replace([sales_header, *new_sales])
    return Receipt(order_id)


def recent_sales(book, sheet_name, cashier=None, limit=40):
    rows = _records(_read(book, sheet_name), SALE_COLUMNS)
    if cashier is not None:
        rows = [r for r in rows if str(r["收银员"]).strip() == cashier]
    ranked = sorted(enumerate(rows), key=lambda item: (str(item[1]["日期"]), item[0]), reverse=True)
    return [{"date": r["日期"], "id": r["订单号"], "name": r["商品名称"], "color": r["颜色"],
             "qty": r["销售数量"], "amount": r["总营业额"]} for _, r in ranked[:limit]]
