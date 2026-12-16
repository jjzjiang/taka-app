import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO, StringIO
from itertools import islice
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException


LOCATION_COLUMNS = {
    "display": "展示数量", "cabinet": "货柜数量", "storage": "储物间数量", "damaged": "坏货数量",
}
PRICE_COLUMNS = {
    "list_price_cents": "售卖价格 SGD",
    "unit_cost_cents": "进价成本 SGD",
    "unit_cost_cny_cents": "人民币进价 CNY",
}
HEADER_ALIASES = {"进价成本": "进价成本 SGD", "人民币进价": "人民币进价 CNY", "售卖价格": "售卖价格 SGD"}
MAX_ROWS = 300
MAX_FILE_BYTES = 2_000_000


def template(mode, products):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = {"opening": "批量建档", "receive": "批量入库模板", "count": "盘点覆盖模板"}[mode]
    headers = ["SKU", "商品名称", "颜色"]
    if mode == "opening":
        headers += [*PRICE_COLUMNS.values(), "应收到数量"]
    headers += [*LOCATION_COLUMNS.values(), "备注"]
    sheet.append(headers)
    if mode == "count":
        for product in products[:MAX_ROWS]:
            sheet.append([product["sku"], product["name"], product["color"]])
            # Keep formula-like product names as plain spreadsheet text.
            for cell in sheet[sheet.max_row][:3]:
                cell.data_type = "s"
    sheet.freeze_panes = "D2"
    result = BytesIO()
    workbook.save(result)
    return result.getvalue()


def source_rows(filename, data):
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("文件超过 2 MB，请拆成多个批次。")
    if filename.lower().endswith(".csv"):
        try:
            yield from csv.reader(StringIO(data.decode("utf-8-sig")), strict=True)
        except (UnicodeError, csv.Error) as exc:
            raise ValueError("无法读取 CSV，请另存为 UTF-8 CSV。") from exc
        return

    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 1000 or sum(member.file_size for member in members) > 20_000_000:
                raise ValueError("Excel 文件展开后过大，请移除无关工作表和图片。")
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            # Some spreadsheet exporters populate a wrong worksheet dimension.
            sheet = workbook.worksheets[0]
            sheet.reset_dimensions()
            for cells in sheet.iter_rows(max_col=40):
                if any(cell.data_type == "f" for cell in cells):
                    raise ValueError("上传表含公式。请在 Excel 中复制并粘贴为值后再上传。")
                yield tuple(cell.value for cell in cells)
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError, ParseError, RuntimeError) as exc:
        raise ValueError("无法读取 Excel，请上传有效的 .xlsx 文件。") from exc


def cell_text(value, limit):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    result = str(value).strip()
    if len(result) > limit or "\0" in result:
        raise ValueError(f"文字限 {limit} 个字符。")
    return result


def number(value, limit, *, scale=1):
    if value is None or str(value).strip() == "":
        return None
    try:
        decimal = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError("请输入有效数字。") from exc
    if not decimal.is_finite() or not 0 <= decimal <= Decimal(limit) / scale:
        raise ValueError(f"数值须介于 0 与 {Decimal(limit) / scale} 之间。")
    scaled = decimal * scale
    if scaled != scaled.to_integral_value():
        raise ValueError("金额最多两位小数。" if scale == 100 else "数量须填写整数。")
    return int(scaled)


def parse_items(filename, data, mode, system, products, business_date):
    source = source_rows(filename, data)
    try:
        original = next(source, ())
        headers = [HEADER_ALIASES.get(str(value).strip(), str(value).strip()) if value else "" for value in original]
        names = [column for column in headers if column]
        required = {"商品名称", "售卖价格 SGD"} if mode == "opening" else set()
        if (not names or not required.issubset(names) or len(names) != len(set(names))
                or not {"SKU", "商品名称"}.intersection(names)):
            raise ValueError("表头缺少必填列或有重复，请下载对应模板。")
        by_sku = {product["sku"]: product for product in products}
        by_name = {}
        for product in products:
            key = (product["name"].casefold(), product["color"].casefold())
            by_name.setdefault(key, []).append(product)
        result = []
        seen = set()
        for line, values in enumerate(islice(source, 5000), start=2):
            if all(value is None or str(value).strip() == "" for value in values):
                continue
            if len(result) >= MAX_ROWS:
                raise ValueError(f"每批最多 {MAX_ROWS} 个 SKU，请拆成多个批次。")
            row = dict(zip(headers, values))
            if mode == "count" and all(row.get(column) is None or not str(row[column]).strip()
                                       for column in LOCATION_COLUMNS.values()):
                continue
            try:
                item = parse_item(row, mode, system, by_sku, by_name, business_date)
                if item["sku"] in seen:
                    raise ValueError("同一 SKU 重复，请合并成一行。")
                seen.add(item["sku"])
                result.append(item)
            except ValueError as exc:
                raise ValueError(f"第 {line} 行，{exc}") from exc
        if next(source, None) is not None:
            raise ValueError("文件行数过多，请删除多余空白行。")
    finally:
        source.close()

    if not result:
        raise ValueError("文件里没有可处理的商品。")
    return result


def parse_item(row, mode, system, by_sku, by_name, business_date):
    sku = cell_text(row.get("SKU"), 60)
    name = cell_text(row.get("商品名称"), 300)
    color = cell_text(row.get("颜色"), 100)
    note = cell_text(row.get("备注"), 500)
    imported_date = row.get("入库日期")
    if imported_date is not None and str(imported_date).strip():
        try:
            row_date = imported_date.date() if isinstance(imported_date, datetime) else date.fromisoformat(str(imported_date).strip().replace("/", "-"))
        except ValueError as exc:
            raise ValueError("入库日期请用 YYYY-MM-DD。") from exc
        if row_date != business_date:
            raise ValueError("入库日期和本批日期不同，请按日期拆开上传。")
    title = (name.casefold(), color.casefold())
    matches = by_name.get(title, [])
    if not sku and len(matches) > 1:
        raise ValueError("相同名称和颜色匹配到多个商品，请填写 SKU。")
    existing = by_sku.get(sku) if sku else next(iter(matches), None)
    quantities = {location: number(row.get(column), 1_000_000) for location, column in LOCATION_COLUMNS.items()}
    if mode == "opening":
        if existing or matches:
            raise ValueError("该商品已经存在，请用批量入库或盘点。")
        if not name:
            raise ValueError("请填商品名称。")
        values = {
            field: number(row.get(column), 99_999_000 if field == "unit_cost_cny_cents" else 9_999_900, scale=100)
            for field, column in PRICE_COLUMNS.items()
        }
        if values["list_price_cents"] is None:
            raise ValueError("请填售卖价格 SGD。")
        if not sku:
            digest = sha256((name.casefold() + "\0" + color.casefold()).encode("utf-8")).hexdigest()
            sku = f"{system.upper()}-{digest[:28]}"
        values.update(
            name=name, color=color, active=True,
            expected_received=number(row.get("应收到数量"), 4_000_000),
        )
        values.update({location: quantity or 0 for location, quantity in quantities.items()})
    else:
        if existing is None:
            raise ValueError("当前品类找不到商品，请核对 SKU 或商品名称和颜色。")
        if (name and name != existing["name"]) or (color and color != existing["color"]):
            raise ValueError("商品名称、颜色与该 SKU 的资料不符。")
        sku = existing["sku"]
        changes = {location: quantity for location, quantity in quantities.items() if quantity is not None}
        if not changes or (mode == "receive" and not any(changes.values())):
            raise ValueError("请填写本次操作的数量。")
        values = existing.copy()
        for location, quantity in changes.items():
            updated = quantity + existing[location] if mode == "receive" else quantity
            if updated > 1_000_000:
                raise ValueError("操作后库位数量超出上限。")
            values[location] = updated
    return {"sku": sku, "expected": existing, "values": values, "note": note}
