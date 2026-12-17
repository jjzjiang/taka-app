import streamlit as st
import pandas as pd
from datetime import datetime, timedelta, time
import gspread 
from gspread.exceptions import WorksheetNotFound, APIError
import json
import hmac
import hashlib
import math
import time as pytime
import plotly.express as px
from io import BytesIO
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
from itertools import combinations
from contextlib import contextmanager
from zoneinfo import ZoneInfo
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from erp_workbook import SupabaseApi, Workbook as ErpWorkbook, WorkbookUnavailable, WriteConflict
from erp_auth import hash_pin, pin_matches, protect_staff_rows
from erp_identity import ManagerIdentity, OWNER
import fast_pos
import fast_pos_ui

# Popup BI is kept inside app.py so Streamlit Cloud can run even when only this file is deployed.
BI_SKU_KEYS = ["商品名称", "颜色"]
BI_INBOUND_OPS = {"入库", "初始建档", "Inbound", "Initial Setup"}
BI_ADJUSTMENT_OPS = {"盘盈", "盘亏", "Surplus (+)", "Shortage (-)"}
CUSTOMER_GST_RATE = 0.09
TAKASHIMAYA_COMMISSION_RATE = 0.36
TAKASHIMAYA_COMMISSION_GST_RATE = 0.09
ECB_DAILY_FX_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
BULK_INVENTORY_IMPORT_COLUMNS = [
    "商品名称",
    "颜色",
    "入库日期",
    "进价成本 SGD",
    "人民币进价 CNY",
    "售卖价格 SGD",
    "应收到数量",
    "展示数量",
    "货柜数量",
    "储物间数量",
    "坏货数量",
    "备注",
]
BULK_INVENTORY_IMPORT_ALIASES = {
    "进价成本": "进价成本 SGD",
    "人民币进价": "人民币进价 CNY",
    "售卖价格": "售卖价格 SGD",
}
INVENTORY_COUNT_IMPORT_COLUMNS = [
    "商品名称",
    "颜色",
    "展示数量",
    "货柜数量",
    "储物间数量",
    "坏货数量",
    "备注",
]


def _parse_ecb_cny_per_sgd(xml_payload):
    root = ET.fromstring(xml_payload)
    observation_date = ""
    currency_rates = {}
    for node in root.iter():
        if node.attrib.get("time"):
            observation_date = str(node.attrib["time"])
        currency = str(node.attrib.get("currency", "")).upper()
        if currency in {"CNY", "SGD"}:
            try:
                currency_rates[currency] = float(node.attrib["rate"])
            except (KeyError, TypeError, ValueError):
                continue

    cny_rate = currency_rates.get("CNY")
    sgd_rate = currency_rates.get("SGD")
    if (
        not observation_date
        or cny_rate is None
        or sgd_rate is None
        or not math.isfinite(cny_rate)
        or not math.isfinite(sgd_rate)
        or cny_rate <= 0
        or sgd_rate <= 0
    ):
        raise ValueError("ECB 汇率数据不完整")
    return {
        "rate": cny_rate / sgd_rate,
        "date": observation_date,
        "source": "ECB",
    }


@st.cache_data(ttl=21600, show_spinner=False)
def _fetch_daily_cny_per_sgd():
    request = Request(
        ECB_DAILY_FX_URL,
        headers={"User-Agent": "Takashimaya-Retail-Manager/1.0"},
    )
    with urlopen(request, timeout=4) as response:
        return _parse_ecb_cny_per_sgd(response.read())


def _convert_cny_to_sgd_cost(cny_cost, cny_per_sgd_rate):
    try:
        cny_cost = float(cny_cost)
        cny_per_sgd_rate = float(cny_per_sgd_rate)
    except (TypeError, ValueError):
        raise ValueError("人民币进价和汇率必须是有效数字。")
    if not math.isfinite(cny_cost) or cny_cost < 0:
        raise ValueError("人民币进价不能为负数。")
    if not math.isfinite(cny_per_sgd_rate) or cny_per_sgd_rate <= 0:
        raise ValueError("汇率必须大于 0。")
    return round(cny_cost / cny_per_sgd_rate, 2)


def _resolve_sku_edit_cost(sgd_cost, cny_cost, cny_per_sgd_rate, force_recalculate):
    try:
        sgd_cost = float(sgd_cost)
        cny_cost = float(cny_cost)
    except (TypeError, ValueError):
        raise ValueError("进价必须是有效数字。")
    if not math.isfinite(sgd_cost) or sgd_cost < 0:
        raise ValueError("新币进价不能为负数。")
    if not math.isfinite(cny_cost) or cny_cost < 0:
        raise ValueError("人民币进价不能为负数。")
    if cny_cost > 0 and (bool(force_recalculate) or sgd_cost <= 0):
        return _convert_cny_to_sgd_cost(cny_cost, cny_per_sgd_rate)
    return round(sgd_cost, 2)


def _apply_sales_fx_model(sales_df, stock_df, benchmark_rate, current_rate):
    try:
        benchmark_rate = float(benchmark_rate)
        current_rate = float(current_rate)
    except (TypeError, ValueError):
        raise ValueError("汇率必须是有效数字")
    if (
        not math.isfinite(benchmark_rate)
        or not math.isfinite(current_rate)
        or benchmark_rate <= 0
        or current_rate <= 0
    ):
        raise ValueError("汇率必须大于 0")

    result = sales_df.copy()
    for column in ("商品名称", "颜色"):
        if column not in result.columns:
            result[column] = ""
    result["_fx_sku_name"] = result["商品名称"].fillna("").astype(str).str.strip()
    result["_fx_sku_color"] = result["颜色"].fillna("").astype(str).str.strip()

    stock = stock_df.copy()
    for column in ("商品名称", "颜色"):
        if column not in stock.columns:
            stock[column] = ""
    if "进价成本" not in stock.columns:
        stock["进价成本"] = pd.NA
    stock["_fx_sku_name"] = stock["商品名称"].fillna("").astype(str).str.strip()
    stock["_fx_sku_color"] = stock["颜色"].fillna("").astype(str).str.strip()
    if "人民币进价" not in stock.columns:
        stock["人民币进价"] = pd.NA
    stock["档案进价 SGD"] = pd.to_numeric(stock["进价成本"], errors="coerce")
    stock["人民币进价"] = pd.to_numeric(stock["人民币进价"], errors="coerce")
    stock.loc[stock["档案进价 SGD"] <= 0, "档案进价 SGD"] = pd.NA
    stock.loc[stock["人民币进价"] <= 0, "人民币进价"] = pd.NA
    stock = stock.drop_duplicates(
        subset=["_fx_sku_name", "_fx_sku_color"], keep="last"
    )

    result = result.merge(
        stock[["_fx_sku_name", "_fx_sku_color", "档案进价 SGD", "人民币进价"]],
        on=["_fx_sku_name", "_fx_sku_color"],
        how="left",
    )
    quantity = pd.to_numeric(result.get("销售数量", 0), errors="coerce").fillna(0.0)
    revenue = pd.to_numeric(result.get("总营业额", 0), errors="coerce").fillna(0.0)
    estimated_rmb_cost = result["人民币进价"].where(
        result["人民币进价"].notna(),
        result["档案进价 SGD"] * benchmark_rate,
    )
    estimated_cost = estimated_rmb_cost / current_rate
    result["今日汇率估算进价 SGD"] = estimated_cost
    result["汇率成本差/件"] = estimated_cost - result["档案进价 SGD"]
    result["本单汇率影响"] = result["汇率成本差/件"] * quantity
    result["汇率后估算毛利"] = revenue - estimated_cost * quantity
    return result.drop(columns=["_fx_sku_name", "_fx_sku_color"], errors="ignore")


def _compute_period_rmb_cost_reference(period_sales, stock_df, current_rate):
    try:
        current_rate = float(current_rate)
    except (TypeError, ValueError):
        raise ValueError("汇率必须是有效数字")
    if not math.isfinite(current_rate) or current_rate <= 0:
        raise ValueError("汇率必须大于 0")

    sales = period_sales.copy() if period_sales is not None else pd.DataFrame()
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for frame in (sales, stock):
        for column in BI_SKU_KEYS:
            if column not in frame.columns:
                frame[column] = ""
            frame[column] = frame[column].fillna("").astype(str).str.strip()

    if "销售数量" not in sales.columns:
        sales["销售数量"] = 0.0
    if "进价成本" not in sales.columns:
        sales["进价成本"] = 0.0
    if "人民币进价" not in stock.columns:
        stock["人民币进价"] = pd.NA

    stock["人民币进价"] = pd.to_numeric(stock["人民币进价"], errors="coerce")
    stock.loc[stock["人民币进价"] <= 0, "人民币进价"] = pd.NA
    stock = stock.drop_duplicates(subset=BI_SKU_KEYS, keep="last")
    sales = sales.merge(
        stock[BI_SKU_KEYS + ["人民币进价"]],
        on=BI_SKU_KEYS,
        how="left",
    )

    quantity = pd.to_numeric(sales["销售数量"], errors="coerce").fillna(0.0)
    system_unit_cost = pd.to_numeric(
        sales["进价成本"], errors="coerce"
    ).fillna(0.0)
    valid_rmb = sales["人民币进价"].notna()
    comparable_quantity = quantity.where(valid_rmb, 0.0)
    rmb_total = float(
        (sales["人民币进价"].fillna(0.0) * comparable_quantity).sum()
    )
    converted_cost = rmb_total / current_rate
    comparable_system_cost = float(
        (system_unit_cost * comparable_quantity).sum()
    )

    return {
        "人民币成本合计": rmb_total,
        "折算新币成本": converted_cost,
        "可比系统成本": comparable_system_cost,
        "成本差额": converted_cost - comparable_system_cost,
        "可比销售件数": float(comparable_quantity.sum()),
        "缺少人民币进价件数": float(quantity.where(~valid_rmb, 0.0).abs().sum()),
    }


def _normalize_bulk_inventory_import(raw_df, default_date):
    errors = []
    warnings = []
    if raw_df is None or raw_df.empty:
        return {
            "rows": pd.DataFrame(columns=BULK_INVENTORY_IMPORT_COLUMNS),
            "errors": ["文件没有可读取的数据。"],
            "warnings": warnings,
        }

    rows = raw_df.copy()
    rows.columns = [str(column).strip() for column in rows.columns]
    for alias, canonical in BULK_INVENTORY_IMPORT_ALIASES.items():
        if canonical not in rows.columns and alias in rows.columns:
            rows = rows.rename(columns={alias: canonical})
    for column in BULK_INVENTORY_IMPORT_COLUMNS:
        if column not in rows.columns:
            rows[column] = ""
    rows = rows[BULK_INVENTORY_IMPORT_COLUMNS].copy()
    non_empty = rows.apply(
        lambda row: any(
            not pd.isna(value) and str(value).strip() != ""
            for value in row
        ),
        axis=1,
    )
    rows = rows.loc[non_empty].copy()
    rows["_Excel行号"] = rows.index.to_series().astype(int) + 2
    rows = rows.reset_index(drop=True)
    if rows.empty:
        return {
            "rows": rows,
            "errors": ["文件没有可读取的数据。"],
            "warnings": warnings,
        }

    for column in ("商品名称", "颜色", "备注"):
        rows[column] = rows[column].fillna("").astype(str).str.strip()

    for _, row in rows.iterrows():
        excel_row = int(row["_Excel行号"])
        if not row["商品名称"]:
            errors.append(f"第 {excel_row} 行缺少商品名称。")
        if not row["颜色"]:
            errors.append(f"第 {excel_row} 行缺少颜色。")

    parsed_default_date = pd.to_datetime(default_date, errors="coerce")
    if pd.isna(parsed_default_date):
        return {
            "rows": rows,
            "errors": errors + ["页面默认入库日期无效。"],
            "warnings": warnings,
        }

    normalized_dates = []
    for _, row in rows.iterrows():
        value = row["入库日期"]
        parsed = (
            parsed_default_date
            if pd.isna(value) or str(value).strip() == ""
            else pd.to_datetime(value, errors="coerce")
        )
        if pd.isna(parsed):
            errors.append(f"第 {int(row['_Excel行号'])} 行入库日期无法识别。")
            normalized_dates.append("")
        else:
            normalized_dates.append(parsed.strftime("%Y/%m/%d"))
    rows["入库日期"] = normalized_dates

    quantity_columns = ["展示数量", "货柜数量", "储物间数量", "坏货数量"]
    optional_number_columns = [
        "进价成本 SGD",
        "人民币进价 CNY",
        "售卖价格 SGD",
        "应收到数量",
    ]
    for column in quantity_columns + optional_number_columns:
        normalized_values = []
        for _, row in rows.iterrows():
            value = row[column]
            blank = pd.isna(value) or str(value).strip() == ""
            if blank:
                normalized_values.append(0 if column in quantity_columns else pd.NA)
                continue
            number = pd.to_numeric(value, errors="coerce")
            excel_row = int(row["_Excel行号"])
            if pd.isna(number):
                errors.append(f"第 {excel_row} 行「{column}」不是有效数字。")
                normalized_values.append(0 if column in quantity_columns else pd.NA)
                continue
            number = float(number)
            if number < 0:
                errors.append(f"第 {excel_row} 行「{column}」不能为负数。")
            if column in quantity_columns and not number.is_integer():
                errors.append(f"第 {excel_row} 行「{column}」必须是整数。")
            normalized_values.append(
                int(number) if column in quantity_columns and number.is_integer() else number
            )
        rows[column] = normalized_values

    duplicate_mask = rows.duplicated(
        subset=["商品名称", "颜色"], keep=False
    ) & rows["商品名称"].ne("") & rows["颜色"].ne("")
    for (name, color), duplicate_rows in rows.loc[duplicate_mask].groupby(
        ["商品名称", "颜色"], sort=False
    ):
        row_numbers = ", ".join(
            str(int(value)) for value in duplicate_rows["_Excel行号"]
        )
        errors.append(
            f"商品「{name} ({color})」在文件第 {row_numbers} 行重复，请合并为一行。"
        )

    zero_quantity = rows[["展示数量", "货柜数量", "储物间数量", "坏货数量"]].sum(axis=1).eq(0)
    for excel_row in rows.loc[zero_quantity, "_Excel行号"]:
        warnings.append(f"第 {int(excel_row)} 行本批入库数量为 0。")

    return {"rows": rows, "errors": errors, "warnings": warnings}


def _build_bulk_inventory_preview(normalized_rows, stock_df):
    preview = normalized_rows.copy()
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for column in STOCK_COLS:
        if column not in stock.columns:
            stock[column] = ""
    for frame in (preview, stock):
        for column in ("商品名称", "颜色"):
            frame[column] = frame[column].fillna("").astype(str).str.strip()

    statuses = []
    price_updates = []
    changes = []
    update_pairs = [
        ("进价成本 SGD", "进价成本"),
        ("人民币进价 CNY", "人民币进价"),
        ("售卖价格 SGD", "售卖价格"),
        ("应收到数量", "应收到数量"),
    ]
    for _, row in preview.iterrows():
        matches = stock[
            stock["商品名称"].eq(row["商品名称"])
            & stock["颜色"].eq(row["颜色"])
        ]
        if len(matches) > 1:
            statuses.append("后台重复 SKU")
            price_updates.append(False)
            changes.append("请先处理后台重复档案")
            continue
        if matches.empty:
            statuses.append("新增 SKU")
            price_updates.append(False)
            changes.append("")
            continue

        statuses.append("已有 SKU 补货")
        current = matches.iloc[0]
        row_changes = []
        for source_column, stock_column in update_pairs:
            incoming = row[source_column]
            if pd.isna(incoming):
                continue
            current_number = pd.to_numeric(current[stock_column], errors="coerce")
            if pd.isna(current_number) or float(current_number) != float(incoming):
                row_changes.append(stock_column)
        price_updates.append(bool(row_changes))
        changes.append("、".join(row_changes))

    preview["状态"] = statuses
    preview["价格将更新"] = price_updates
    preview["更新字段"] = changes
    preview["本批入库"] = preview[
        ["展示数量", "货柜数量", "储物间数量", "坏货数量"]
    ].sum(axis=1)
    return preview


def _apply_bulk_inventory_import(
    normalized_rows,
    stock_df,
    restock_df,
    batch_id,
    upload_timestamp,
    batch_name,
    file_fingerprint,
):
    rows = normalized_rows.copy()
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    restock = restock_df.copy() if restock_df is not None else pd.DataFrame()
    for column in STOCK_COLS:
        if column not in stock.columns:
            stock[column] = ""
    stock = stock[STOCK_COLS].copy()
    for column in RESTOCK_COLS:
        if column not in restock.columns:
            restock[column] = ""
    restock = restock[RESTOCK_COLS].copy()
    for column in ("商品名称", "颜色"):
        stock[column] = stock[column].fillna("").astype(str).str.strip()

    new_sku_count = 0
    restock_sku_count = 0
    price_update_count = 0
    total_quantity = 0
    new_logs = []
    quantity_map = {
        "展示数量": "展示数量",
        "货柜数量": "货柜数量",
        "储物间数量": "储物间数量",
        "坏货数量": "坏货数量",
    }
    value_map = {
        "进价成本 SGD": "进价成本",
        "人民币进价 CNY": "人民币进价",
        "售卖价格 SGD": "售卖价格",
        "应收到数量": "应收到数量",
    }

    for _, row in rows.iterrows():
        name = str(row["商品名称"]).strip()
        color = str(row["颜色"]).strip()
        matches = stock[
            stock["商品名称"].eq(name) & stock["颜色"].eq(color)
        ].index
        if len(matches) > 1:
            raise ValueError(f"后台存在重复 SKU：{name} ({color})")

        quantities = {
            target: (
                0
                if pd.isna(pd.to_numeric(row[source], errors="coerce"))
                else int(pd.to_numeric(row[source], errors="coerce"))
            )
            for source, target in quantity_map.items()
        }
        row_total = sum(quantities.values())
        total_quantity += row_total

        if matches.empty:
            new_sku_count += 1
            new_row = {
                "商品名称": name,
                "颜色": color,
                "进价成本": 0,
                "人民币进价": "",
                "售卖价格": 0,
                "应收到数量": 0,
                "展示数量": quantities["展示数量"],
                "货柜数量": quantities["货柜数量"],
                "储物间数量": quantities["储物间数量"],
                "坏货数量": quantities["坏货数量"],
                "已售出数量": 0,
                "总库存": quantities["展示数量"]
                + quantities["货柜数量"]
                + quantities["储物间数量"],
            }
            for source, target in value_map.items():
                if not pd.isna(row[source]):
                    new_row[target] = row[source]
            stock = pd.concat(
                [stock, pd.DataFrame([new_row], columns=STOCK_COLS)],
                ignore_index=True,
            )
            operation = "初始建档"
        else:
            restock_sku_count += 1
            idx = matches[0]
            for target, added in quantities.items():
                current = pd.to_numeric(stock.at[idx, target], errors="coerce")
                stock.at[idx, target] = (0 if pd.isna(current) else float(current)) + added
            changed = False
            for source, target in value_map.items():
                if not pd.isna(row[source]):
                    current = pd.to_numeric(stock.at[idx, target], errors="coerce")
                    if pd.isna(current) or float(current) != float(row[source]):
                        changed = True
                    stock.at[idx, target] = row[source]
            if changed:
                price_update_count += 1
            stock.at[idx, "总库存"] = sum(
                (
                    0.0
                    if pd.isna(pd.to_numeric(stock.at[idx, column], errors="coerce"))
                    else float(pd.to_numeric(stock.at[idx, column], errors="coerce"))
                )
                for column in ("展示数量", "货柜数量", "储物间数量")
            )
            operation = "入库"

        if row_total > 0:
            location_detail = "; ".join(
                [
                    f"展示:{quantities['展示数量']}",
                    f"货柜:{quantities['货柜数量']}",
                    f"储物间:{quantities['储物间数量']}",
                    f"坏货:{quantities['坏货数量']}",
                ]
            )
            user_note = str(row.get("备注", "") or "").strip()
            batch_label = str(batch_name or "").strip() or "未命名批次"
            note_parts = [
                f"[批量入库:{batch_id}]",
                f"[上传时间:{upload_timestamp}]",
                f"[批次:{batch_label}]",
                f"[文件指纹:{file_fingerprint}]",
            ]
            if user_note:
                note_parts.append(user_note)
            unit_cost = row["进价成本 SGD"]
            new_logs.append(
                [
                    row["入库日期"],
                    operation,
                    name,
                    color,
                    row_total,
                    location_detail,
                    0 if pd.isna(unit_cost) else unit_cost,
                    " ".join(note_parts),
                ]
            )

    if new_logs:
        new_logs_frame = pd.DataFrame(new_logs, columns=RESTOCK_COLS)
        restock = (
            new_logs_frame
            if restock.empty
            else pd.concat([new_logs_frame, restock], ignore_index=True)
        )
    return {
        "stock": stock[STOCK_COLS],
        "restock": restock[RESTOCK_COLS],
        "summary": {
            "新增SKU数": new_sku_count,
            "补货SKU数": restock_sku_count,
            "本批入库件数": total_quantity,
            "价格更新数": price_update_count,
            "流水数": len(new_logs),
        },
    }


def _verify_bulk_inventory_commit(
    expected_stock,
    actual_stock,
    actual_restock,
    normalized_rows,
    batch_id,
    expected_log_count,
):
    notes = (
        actual_restock.get("备注", pd.Series(dtype="object"))
        .fillna("")
        .astype(str)
    )
    actual_log_count = int(notes.str.contains(str(batch_id), regex=False).sum())
    if actual_log_count != int(expected_log_count):
        return False, f"批次流水回读为 {actual_log_count} 条，预期 {expected_log_count} 条。"

    expected = expected_stock.copy()
    actual = actual_stock.copy()
    for frame in (expected, actual):
        for column in STOCK_COLS:
            if column not in frame.columns:
                frame[column] = ""
        for column in ("商品名称", "颜色"):
            frame[column] = frame[column].fillna("").astype(str).str.strip()

    numeric_columns = [
        "进价成本",
        "人民币进价",
        "售卖价格",
        "应收到数量",
        "展示数量",
        "货柜数量",
        "储物间数量",
        "坏货数量",
        "已售出数量",
        "总库存",
    ]
    touched = normalized_rows[["商品名称", "颜色"]].drop_duplicates()
    for _, key in touched.iterrows():
        name = str(key["商品名称"]).strip()
        color = str(key["颜色"]).strip()
        expected_match = expected[
            expected["商品名称"].eq(name) & expected["颜色"].eq(color)
        ]
        actual_match = actual[
            actual["商品名称"].eq(name) & actual["颜色"].eq(color)
        ]
        if len(expected_match) != 1 or len(actual_match) != 1:
            return False, f"SKU 回读无法唯一匹配：{name} ({color})。"
        expected_row = expected_match.iloc[0]
        actual_row = actual_match.iloc[0]
        for column in numeric_columns:
            expected_number = pd.to_numeric(expected_row[column], errors="coerce")
            actual_number = pd.to_numeric(actual_row[column], errors="coerce")
            both_blank = pd.isna(expected_number) and pd.isna(actual_number)
            if both_blank:
                continue
            if pd.isna(expected_number) or pd.isna(actual_number):
                return False, f"{name} ({color}) 的「{column}」回读不一致。"
            if abs(float(expected_number) - float(actual_number)) > 0.0001:
                return False, f"{name} ({color}) 的「{column}」回读不一致。"
    return True, ""


def _normalize_inventory_count_import(raw_df, stock_df, blank_as_zero=False):
    errors = []
    warnings = []
    if raw_df is None or raw_df.empty:
        return {
            "rows": pd.DataFrame(columns=INVENTORY_COUNT_IMPORT_COLUMNS),
            "errors": ["文件没有可读取的盘点数据。"],
            "warnings": warnings,
        }

    rows = raw_df.copy()
    rows.columns = [str(column).strip() for column in rows.columns]
    for column in INVENTORY_COUNT_IMPORT_COLUMNS:
        if column not in rows.columns:
            rows[column] = ""
    rows = rows[INVENTORY_COUNT_IMPORT_COLUMNS].copy()
    non_empty = rows.apply(
        lambda row: any(
            not pd.isna(value) and str(value).strip() != ""
            for value in row
        ),
        axis=1,
    )
    rows = rows.loc[non_empty].copy()
    rows["_Excel行号"] = rows.index.to_series().astype(int) + 2
    rows = rows.reset_index(drop=True)
    if rows.empty:
        return {
            "rows": rows,
            "errors": ["文件没有可读取的盘点数据。"],
            "warnings": warnings,
        }

    for column in ("商品名称", "颜色", "备注"):
        rows[column] = rows[column].fillna("").astype(str).str.strip()
    for _, row in rows.iterrows():
        excel_row = int(row["_Excel行号"])
        if not row["商品名称"]:
            errors.append(f"第 {excel_row} 行缺少商品名称。")
        if not row["颜色"]:
            errors.append(f"第 {excel_row} 行缺少颜色。")

    quantity_columns = ["展示数量", "货柜数量", "储物间数量", "坏货数量"]
    for column in quantity_columns:
        normalized_values = []
        for _, row in rows.iterrows():
            value = row[column]
            if pd.isna(value) or str(value).strip() == "":
                normalized_values.append(0 if blank_as_zero else pd.NA)
                continue
            number = pd.to_numeric(value, errors="coerce")
            excel_row = int(row["_Excel行号"])
            if pd.isna(number) or not math.isfinite(float(number)):
                errors.append(f"第 {excel_row} 行「{column}」不是有效数字。")
                normalized_values.append(pd.NA)
                continue
            number = float(number)
            if number < 0:
                errors.append(f"第 {excel_row} 行「{column}」不能为负数。")
            if not number.is_integer():
                errors.append(f"第 {excel_row} 行「{column}」必须是整数。")
            normalized_values.append(int(number) if number.is_integer() else number)
        rows[column] = normalized_values

    duplicate_mask = rows.duplicated(
        subset=["商品名称", "颜色"], keep=False
    ) & rows["商品名称"].ne("") & rows["颜色"].ne("")
    for (name, color), duplicate_rows in rows.loc[duplicate_mask].groupby(
        ["商品名称", "颜色"], sort=False
    ):
        row_numbers = ", ".join(
            str(int(value)) for value in duplicate_rows["_Excel行号"]
        )
        errors.append(
            f"商品「{name} ({color})」在文件第 {row_numbers} 行重复。"
        )

    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for column in ("商品名称", "颜色"):
        if column not in stock.columns:
            stock[column] = ""
        stock[column] = stock[column].fillna("").astype(str).str.strip()
    for _, row in rows.iterrows():
        name = row["商品名称"]
        color = row["颜色"]
        if not name or not color:
            continue
        matches = stock[
            stock["商品名称"].eq(name) & stock["颜色"].eq(color)
        ]
        excel_row = int(row["_Excel行号"])
        if matches.empty:
            errors.append(
                f"第 {excel_row} 行商品「{name} ({color})」在当前系统中不存在。"
            )
        elif len(matches) > 1:
            errors.append(f"后台存在重复 SKU：{name} ({color})。")
        if not blank_as_zero and all(
            pd.isna(row[column]) for column in quantity_columns
        ):
            warnings.append(
                f"第 {excel_row} 行未填写任何盘点数量，该 SKU 不会修改。"
            )

    return {"rows": rows, "errors": errors, "warnings": warnings}


def _build_inventory_count_preview(normalized_rows, stock_df):
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for column in STOCK_COLS:
        if column not in stock.columns:
            stock[column] = ""
    for column in ("商品名称", "颜色"):
        stock[column] = stock[column].fillna("").astype(str).str.strip()

    location_labels = {
        "展示数量": "展示",
        "货柜数量": "货柜",
        "储物间数量": "储物间",
        "坏货数量": "坏货",
    }
    preview_rows = []
    for _, row in normalized_rows.iterrows():
        name = str(row["商品名称"]).strip()
        color = str(row["颜色"]).strip()
        matches = stock[
            stock["商品名称"].eq(name) & stock["颜色"].eq(color)
        ]
        if len(matches) != 1:
            continue
        current = matches.iloc[0]
        result = {"商品名称": name, "颜色": color}
        current_values = {}
        final_values = {}
        for column, label in location_labels.items():
            current_number = pd.to_numeric(current[column], errors="coerce")
            current_value = 0 if pd.isna(current_number) else int(float(current_number))
            incoming = row[column]
            final_value = current_value if pd.isna(incoming) else int(incoming)
            current_values[column] = current_value
            final_values[column] = final_value
            result[f"账面{label}"] = current_value
            result[f"盘点后{label}"] = final_value
            result[f"{label}差额"] = final_value - current_value
        current_total = sum(current_values[column] for column in list(location_labels)[:3])
        final_total = sum(final_values[column] for column in list(location_labels)[:3])
        result["账面总库存"] = current_total
        result["盘点后总库存"] = final_total
        result["可售库存差额"] = final_total - current_total
        result["坏货差额"] = final_values["坏货数量"] - current_values["坏货数量"]
        result["状态"] = (
            "将调整"
            if any(final_values[column] != current_values[column] for column in location_labels)
            else "无变化"
        )
        result["备注"] = str(row.get("备注", "") or "").strip()
        result["_Excel行号"] = row.get("_Excel行号", "")
        preview_rows.append(result)
    return pd.DataFrame(preview_rows)


def _apply_inventory_count_import(
    normalized_rows,
    stock_df,
    restock_df,
    count_date,
    batch_id,
    upload_timestamp,
    batch_name,
):
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    restock = restock_df.copy() if restock_df is not None else pd.DataFrame()
    for column in STOCK_COLS:
        if column not in stock.columns:
            stock[column] = ""
    stock = stock[STOCK_COLS].copy()
    for column in RESTOCK_COLS:
        if column not in restock.columns:
            restock[column] = ""
    restock = restock[RESTOCK_COLS].copy()
    for column in ("商品名称", "颜色"):
        stock[column] = stock[column].fillna("").astype(str).str.strip()

    location_labels = {
        "展示数量": "展示",
        "货柜数量": "货柜",
        "储物间数量": "储物间",
        "坏货数量": "坏货",
    }
    new_logs = []
    adjusted_skus = 0
    surplus = 0
    shortage = 0
    batch_label = str(batch_name or "").strip() or "未命名盘点"
    for _, row in normalized_rows.iterrows():
        name = str(row["商品名称"]).strip()
        color = str(row["颜色"]).strip()
        matches = stock[
            stock["商品名称"].eq(name) & stock["颜色"].eq(color)
        ].index
        if len(matches) != 1:
            raise ValueError(f"SKU 无法唯一匹配：{name} ({color})")
        idx = matches[0]
        changes = []
        saleable_delta = 0
        bad_delta = 0
        for column, label in location_labels.items():
            incoming = row[column]
            if pd.isna(incoming):
                continue
            current_number = pd.to_numeric(stock.at[idx, column], errors="coerce")
            current_value = 0 if pd.isna(current_number) else int(float(current_number))
            final_value = int(incoming)
            difference = final_value - current_value
            if difference == 0:
                continue
            stock.at[idx, column] = final_value
            sign = "+" if difference > 0 else ""
            changes.append(f"{label}:{current_value}→{final_value}({sign}{difference})")
            if column == "坏货数量":
                bad_delta += difference
            else:
                saleable_delta += difference

        if not changes:
            continue
        adjusted_skus += 1
        if saleable_delta > 0:
            operation = "盘盈"
            surplus += saleable_delta
        elif saleable_delta < 0:
            operation = "盘亏"
            shortage += abs(saleable_delta)
        elif bad_delta > 0:
            operation = "盘盈"
        elif bad_delta < 0:
            operation = "盘亏"
        else:
            operation = "盘点调整"
        stock.at[idx, "总库存"] = sum(
            int(float(pd.to_numeric(stock.at[idx, column], errors="coerce")))
            if not pd.isna(pd.to_numeric(stock.at[idx, column], errors="coerce"))
            else 0
            for column in ("展示数量", "货柜数量", "储物间数量")
        )
        user_note = str(row.get("备注", "") or "").strip()
        note_parts = [
            f"[批量盘点:{batch_id}]",
            f"[上传时间:{upload_timestamp}]",
            f"[批次:{batch_label}]",
        ]
        if user_note:
            note_parts.append(user_note)
        new_logs.append([
            str(count_date),
            operation,
            name,
            color,
            saleable_delta,
            "; ".join(changes),
            0,
            " ".join(note_parts),
        ])

    if new_logs:
        new_logs_frame = pd.DataFrame(new_logs, columns=RESTOCK_COLS)
        restock = (
            new_logs_frame
            if restock.empty
            else pd.concat([new_logs_frame, restock], ignore_index=True)
        )
    return {
        "stock": stock[STOCK_COLS],
        "restock": restock[RESTOCK_COLS],
        "summary": {
            "调整SKU数": adjusted_skus,
            "盘盈件数": surplus,
            "盘亏件数": shortage,
            "净调整": surplus - shortage,
            "流水数": len(new_logs),
        },
    }


def _build_inventory_count_template_bytes(stock_df):
    workbook = Workbook()
    template = workbook.active
    template.title = "盘点覆盖模板"
    template.append(INVENTORY_COUNT_IMPORT_COLUMNS)
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for column in ("商品名称", "颜色"):
        if column not in stock.columns:
            stock[column] = ""
        stock[column] = stock[column].fillna("").astype(str).str.strip()
    stock = stock[(stock["商品名称"] != "") | (stock["颜色"] != "")]
    for _, row in stock.iterrows():
        template.append([
            row["商品名称"],
            row["颜色"],
            None,
            None,
            None,
            None,
            None,
        ])
    template.freeze_panes = "C2"
    template.auto_filter.ref = f"A1:G{max(template.max_row, 1)}"
    header_fill = PatternFill("solid", fgColor="DDEBF7")
    for cell in template[1]:
        cell.font = Font(bold=True, color="1F2937")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    widths = [24, 16, 14, 14, 16, 14, 30]
    for index, width in enumerate(widths, start=1):
        template.column_dimensions[_sheet_column_letter(index)].width = width
    template.row_dimensions[1].height = 26

    instructions = workbook.create_sheet("填写说明")
    instructions["A1"] = "Taka 当前库存盘点覆盖模板"
    instructions["A1"].font = Font(size=16, bold=True, color="1F4E78")
    instructions["A3"] = "填写方法"
    instructions["B3"] = "商品名称和颜色已由系统填好，只需填写线下实际数量。"
    instructions["A4"] = "完整盘点覆盖"
    instructions["B4"] = "完整盘点覆盖（默认）：所有库存位置都会覆盖，空白按 0 处理。"
    instructions["A5"] = "部分库位更新"
    instructions["B5"] = "空白保留旧值，明确填写 0 才会将该库位库存归零。"
    instructions["A6"] = "数量"
    instructions["B6"] = "只能填写大于等于 0 的整数。"
    instructions["A7"] = "提醒"
    instructions["B7"] = "不要修改商品名称和颜色；新 SKU 请使用批量入库功能建档。"
    instructions.column_dimensions["A"].width = 18
    instructions.column_dimensions["B"].width = 78
    for row_number in range(3, 8):
        instructions.cell(row=row_number, column=1).font = Font(bold=True)
        instructions.cell(row=row_number, column=2).alignment = Alignment(wrap_text=True)

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _build_bulk_inventory_template_bytes():
    workbook = Workbook()
    template = workbook.active
    template.title = "批量入库模板"
    template.append(BULK_INVENTORY_IMPORT_COLUMNS)
    template.freeze_panes = "A2"
    template.auto_filter.ref = "A1:L1"

    header_fill = PatternFill("solid", fgColor="DDEBF7")
    for cell in template[1]:
        cell.font = Font(bold=True, color="1F2937")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    widths = [20, 14, 14, 16, 17, 16, 14, 12, 12, 14, 12, 28]
    for index, width in enumerate(widths, start=1):
        template.column_dimensions[_sheet_column_letter(index)].width = width
    template.row_dimensions[1].height = 26

    instructions = workbook.create_sheet("填写说明")
    instructions["A1"] = "Taka 批量建档与入库模板"
    instructions["A1"].font = Font(size=16, bold=True, color="1F4E78")
    instructions["A3"] = "必填"
    instructions["B3"] = "商品名称、颜色"
    instructions["A4"] = "空白规则"
    instructions["B4"] = "日期空白采用页面默认日期；库存数量空白视为 0；已有 SKU 的价格空白时保留原值。"
    instructions["A5"] = "数量规则"
    instructions["B5"] = "展示、货柜、储物间和坏货数量必须是大于等于 0 的整数。"
    instructions["A6"] = "重复规则"
    instructions["B6"] = "同一文件内商品名称和颜色不可重复，请先合并成一行。"
    instructions["A8"] = "填写示例（不要复制表头以外的说明文字到上传页）"
    instructions["A8"].font = Font(bold=True, color="9C0006")
    for column_index, header in enumerate(BULK_INVENTORY_IMPORT_COLUMNS, start=1):
        cell = instructions.cell(row=9, column=column_index, value=header)
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="E2F0D9")
    examples = [
        ["示例新品", "蓝色", "2026-09-02", 25, 135, 79, 5, 1, 2, 2, 0, "新品首批"],
        ["示例已有SKU", "黑色", "", "", "", "", "", 0, 3, 2, 0, "晚间补货"],
    ]
    for row in examples:
        instructions.append(row)
    instructions.freeze_panes = "A9"
    for index, width in enumerate(widths, start=1):
        instructions.column_dimensions[_sheet_column_letter(index)].width = width
    instructions.column_dimensions["A"].width = 22
    instructions.column_dimensions["B"].width = 42
    for row in range(3, 7):
        instructions.cell(row=row, column=1).font = Font(bold=True)
        instructions.cell(row=row, column=2).alignment = Alignment(wrap_text=True)

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _takashimaya_cash_values(gross):
    try:
        gross = float(gross)
    except (TypeError, ValueError):
        gross = 0.0
    if not math.isfinite(gross):
        gross = 0.0

    net = gross / (1 + CUSTOMER_GST_RATE)
    customer_gst = gross - net
    commission = net * TAKASHIMAYA_COMMISSION_RATE
    commission_gst = commission * TAKASHIMAYA_COMMISSION_GST_RATE
    after_commission = net - commission
    bank_receipt = after_commission - commission_gst
    return {
        "免税净营业额": net,
        "代扣GST(9%)": customer_gst,
        "商场抽成(36%)": commission,
        "高岛屋抽成GST(9%)": commission_gst,
        "抽成后金额(未扣抽成GST)": after_commission,
        "预计银行到账": bank_receipt,
        "商场实际回款": bank_receipt,
    }

def _bi_empty_frame():
    return pd.DataFrame(columns=[
        "SKU", "商品名称", "颜色", "期初库存", "本期入库", "本期可售量", "本期POS售出", "换货参考数量",
        "售罄率", "日均销量", "当前库存", "库存年龄天数", "销售额", "单件毛利", "毛利率", "毛利贡献",
        "动销分", "利润分", "系统分类", "辅助标签", "库存预警"
    ])

CHART_WEEKDAY_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _format_chart_date_label(value):
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    parsed = pd.to_datetime(raw, errors="coerce")
    if pd.isna(parsed):
        return raw
    return f"{parsed.strftime('%m/%d')} {CHART_WEEKDAY_ABBR[parsed.weekday()]}"


def _bi_num(value, default=0.0):
    converted = pd.to_numeric(value, errors="coerce")
    if isinstance(converted, pd.Series):
        return converted.fillna(default)
    return default if pd.isna(converted) else converted

def _bi_dates(df, col):
    if df.empty or col not in df.columns:
        return pd.Series(pd.NaT, index=df.index)
    return pd.to_datetime(df[col], errors="coerce").dt.date

def _bi_norm_stock(stock_df):
    stock = stock_df.copy()
    if stock.empty:
        return pd.DataFrame(columns=BI_SKU_KEYS + ["当前库存", "进价成本", "售卖价格"])
    for col in BI_SKU_KEYS:
        if col not in stock.columns:
            stock[col] = ""
        stock[col] = stock[col].fillna("").astype(str).str.strip()
    for col in ["展示数量", "货柜数量", "储物间数量", "总库存", "进价成本", "售卖价格"]:
        if col not in stock.columns:
            stock[col] = 0
        stock[col] = _bi_num(stock[col])
    location_total = stock[["展示数量", "货柜数量", "储物间数量"]].sum(axis=1)
    stock["当前库存"] = location_total.where(location_total > 0, stock["总库存"])
    return stock.drop_duplicates(subset=BI_SKU_KEYS, keep="last")[BI_SKU_KEYS + ["当前库存", "进价成本", "售卖价格"]]

def _bi_norm_sales(sales_df):
    sales = sales_df.copy()
    if sales.empty:
        return pd.DataFrame(columns=BI_SKU_KEYS + ["日期_dt", "订单号", "销售数量", "总营业额"])
    for col in BI_SKU_KEYS + ["订单号"]:
        if col not in sales.columns:
            sales[col] = ""
        sales[col] = sales[col].fillna("").astype(str).str.strip()
    if "日期" not in sales.columns:
        sales["日期"] = ""
    sales["日期_dt"] = _bi_dates(sales, "日期")
    for col in ["销售数量", "总营业额"]:
        if col not in sales.columns:
            sales[col] = 0
        sales[col] = _bi_num(sales[col])
    return sales

def _bi_norm_restock(restock_df):
    restock = restock_df.copy()
    if restock.empty:
        return pd.DataFrame(columns=BI_SKU_KEYS + ["记录日期_dt", "操作类型", "变动数量"])
    for col in BI_SKU_KEYS + ["操作类型"]:
        if col not in restock.columns:
            restock[col] = ""
        restock[col] = restock[col].fillna("").astype(str).str.strip()
    if "记录日期" not in restock.columns:
        restock["记录日期"] = ""
    restock["记录日期_dt"] = _bi_dates(restock, "记录日期")
    if "变动数量" not in restock.columns:
        restock["变动数量"] = 0
    restock["变动数量"] = _bi_num(restock["变动数量"])
    return restock

def _bi_sum(df, value_col, output_col):
    if df.empty:
        return pd.DataFrame(columns=BI_SKU_KEYS + [output_col])
    out = df.groupby(BI_SKU_KEYS, as_index=False)[value_col].sum()
    return out.rename(columns={value_col: output_col})

def _bi_max0(value):
    return max(float(value), 0.0)

def _bi_score_row(row, max_daily_sales, max_profit):
    available = _bi_max0(row["本期可售量"])
    sell_through = _bi_max0(row["售罄率"])
    daily_sales = _bi_max0(row["日均销量"])
    age_days = _bi_max0(row["库存年龄天数"])
    speed_score = (daily_sales / max_daily_sales * 30) if max_daily_sales > 0 else 0
    sell_through_score = min(sell_through, 1.0) * 55
    sample_bonus = 10 if 0 < available <= 6 and sell_through >= 0.6 else 0
    age_penalty = min(age_days / 60 * 20, 20) if sell_through < 0.4 else 0
    movement_score = max(0, min(100, sell_through_score + speed_score + sample_bonus - age_penalty))
    margin_rate_score = min(_bi_max0(row["毛利率"]), 1.0) * 35
    unit_margin_score = min(_bi_max0(row["单件毛利"]) / 120, 1.0) * 30
    contribution_score = (_bi_max0(row["毛利贡献"]) / max_profit * 35) if max_profit > 0 else 0
    return round(movement_score, 1), round(max(0, min(100, margin_rate_score + unit_margin_score + contribution_score)), 1)

def _bi_classify(row):
    available = _bi_max0(row["本期可售量"])
    sold = _bi_max0(row["本期POS售出"])
    current_stock = _bi_max0(row["当前库存"])
    sell_through = _bi_max0(row["售罄率"])
    daily_sales = _bi_max0(row["日均销量"])
    age_days = _bi_max0(row["库存年龄天数"])

    if available <= 0 and current_stock <= 0 and sold <= 0:
        return "无库存/未参与"
    if age_days >= 30 and current_stock > 0 and sold == 0:
        return "滞销款"
    if age_days >= 45 and current_stock > 0 and sell_through <= 0.35:
        return "滞销款"
    if current_stock > 0 and available > 0 and sold <= 1 and sell_through <= 0.15:
        return "滞销款"
    if available <= 6 and sold > 0 and sell_through >= 0.7 and current_stock <= 1 and age_days <= 45:
        return "潜力款"
    if sold > 0 and (sell_through >= 0.75 or (sell_through >= 0.55 and daily_sales >= 0.08)):
        return "畅销款"
    if sold > 0:
        return "常规款"
    return "常规款"

def _bi_tags(row):
    available = _bi_max0(row["本期可售量"])
    sold = _bi_max0(row["本期POS售出"])
    current_stock = _bi_max0(row["当前库存"])
    sell_through = _bi_max0(row["售罄率"])
    age_days = _bi_max0(row["库存年龄天数"])
    margin_rate = _bi_max0(row["毛利率"])
    unit_margin = _bi_max0(row["单件毛利"])
    inbound = _bi_max0(row["本期入库"])
    tags = []
    if margin_rate >= 0.65 or unit_margin >= 150:
        tags.append("高毛利")
    if sold > 0 and sell_through >= 0.75 and current_stock <= 1:
        tags.append("可能断货")
    if available > 0 and available <= 6:
        tags.append("小样本")
    if age_days >= 60 and current_stock > 0:
        tags.append("老库存")
    if inbound > 0 and age_days <= 30:
        tags.append("新入库")
    return "、".join(tags) if tags else "-"

def _bi_inventory_warning(row):
    available = _bi_max0(row["本期可售量"])
    sold = _bi_max0(row["本期POS售出"])
    current_stock = _bi_max0(row["当前库存"])
    sell_through = _bi_max0(row["售罄率"])
    age_days = _bi_max0(row["库存年龄天数"])
    remaining_rate = (current_stock / available) if available > 0 else 0.0

    if available <= 0 and current_stock <= 0 and sold <= 0:
        return "无库存动作"
    if current_stock > 0 and (sold == 0 and age_days >= 30):
        return "停止补货/清货"
    if current_stock > 0 and age_days >= 45 and sell_through <= 0.35:
        return "停止补货/清货"
    if 0 < available <= 6 and sold > 0 and sell_through >= 0.6:
        return "建议复测加量"
    if sold > 0 and sell_through >= 0.7 and remaining_rate <= 0.3:
        return "建议补货"
    if available >= 8 and current_stock > 0 and sell_through <= 0.2:
        return "动销偏慢"
    if current_stock > 0 and age_days >= 14 and sell_through <= 0.35:
        return "动销偏慢"
    if sold > 0:
        return "继续观察"
    return "暂无动作"

def _bi_norm_snapshots(snapshot_df):
    if snapshot_df is None:
        return pd.DataFrame(columns=["档期键", "档期名称", "开始日期_dt", "结束日期_dt"] + BI_SKU_KEYS + ["开档库存"])
    snapshots = snapshot_df.copy()
    if snapshots.empty:
        return pd.DataFrame(columns=["档期键", "档期名称", "开始日期_dt", "结束日期_dt"] + BI_SKU_KEYS + ["开档库存"])
    for col in ["档期键", "档期名称"] + BI_SKU_KEYS:
        if col not in snapshots.columns:
            snapshots[col] = ""
        snapshots[col] = snapshots[col].fillna("").astype(str).str.strip()
    for col in ["开始日期", "结束日期"]:
        if col not in snapshots.columns:
            snapshots[col] = ""
        snapshots[f"{col}_dt"] = _bi_dates(snapshots, col)
    if "开档库存" not in snapshots.columns:
        snapshots["开档库存"] = 0
    snapshots["开档库存"] = _bi_num(snapshots["开档库存"])
    return snapshots

def _bi_snapshot_opening_stock(snapshot_df, period_key, period_name, start_date, end_date):
    snapshots = _bi_norm_snapshots(snapshot_df)
    if snapshots.empty:
        return pd.DataFrame(columns=BI_SKU_KEYS + ["快照期初库存"])
    matched = pd.DataFrame()
    if period_key:
        matched = snapshots[snapshots["档期键"].astype(str).str.strip() == str(period_key).strip()].copy()
    if matched.empty and period_name:
        matched = snapshots[
            (snapshots["档期名称"].astype(str).str.strip() == str(period_name).strip())
            & (snapshots["开始日期_dt"] == start_date)
            & (snapshots["结束日期_dt"] == end_date)
        ].copy()
    if matched.empty:
        return pd.DataFrame(columns=BI_SKU_KEYS + ["快照期初库存"])
    return (
        matched.drop_duplicates(subset=BI_SKU_KEYS, keep="last")[BI_SKU_KEYS + ["开档库存"]]
        .rename(columns={"开档库存": "快照期初库存"})
        .reset_index(drop=True)
    )

def _bi_difference_note(diff):
    diff = float(diff)
    if diff < 0:
        return "库存少于理论"
    if diff > 0:
        return "库存多于理论"
    return "库存一致"

def _bi_norm_staff_purchases(staff_purchase_df):
    if staff_purchase_df is None:
        return pd.DataFrame(columns=BI_SKU_KEYS + ["日期_dt", "购买数量", "是否扣库存"])
    purchases = staff_purchase_df.copy()
    if purchases.empty:
        return pd.DataFrame(columns=BI_SKU_KEYS + ["日期_dt", "购买数量", "是否扣库存"])
    for col in BI_SKU_KEYS + ["是否扣库存"]:
        if col not in purchases.columns:
            purchases[col] = ""
        purchases[col] = purchases[col].fillna("").astype(str).str.strip()
    if "日期" not in purchases.columns:
        purchases["日期"] = ""
    purchases["日期_dt"] = _bi_dates(purchases, "日期")
    if "购买数量" not in purchases.columns:
        purchases["购买数量"] = 0
    purchases["购买数量"] = _bi_num(purchases["购买数量"])
    return purchases

def compute_sku_inventory_diagnostic(stock_df, sales_df, restock_df, staff_purchase_df, start_date, end_date, sku_name, sku_color, opening_stock, current_stock):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    sku_name = str(sku_name).strip()
    sku_color = str(sku_color).strip()

    sales = _bi_norm_sales(sales_df)
    restock = _bi_norm_restock(restock_df)
    purchases = _bi_norm_staff_purchases(staff_purchase_df)
    sku_sales = sales[
        (sales["商品名称"].astype(str).str.strip() == sku_name)
        & (sales["颜色"].astype(str).str.strip() == sku_color)
        & (sales["日期_dt"] >= start_date)
        & (sales["日期_dt"] <= end_date)
    ].copy()
    sku_restock = restock[
        (restock["商品名称"].astype(str).str.strip() == sku_name)
        & (restock["颜色"].astype(str).str.strip() == sku_color)
        & (restock["记录日期_dt"] >= start_date)
        & (restock["记录日期_dt"] <= end_date)
    ].copy()
    sku_purchases = purchases[
        (purchases["商品名称"].astype(str).str.strip() == sku_name)
        & (purchases["颜色"].astype(str).str.strip() == sku_color)
        & (purchases["日期_dt"] >= start_date)
        & (purchases["日期_dt"] <= end_date)
    ].copy()

    normal_sales = sku_sales[~sku_sales["订单号"].astype(str).str.startswith("EXC-", na=False)].copy()
    exchange_sales = sku_sales[sku_sales["订单号"].astype(str).str.startswith("EXC-", na=False)].copy()
    inbound = sku_restock[sku_restock["操作类型"].isin(BI_INBOUND_OPS)].copy()
    adjustments = sku_restock[sku_restock["操作类型"].isin(BI_ADJUSTMENT_OPS)].copy()
    stock_purchases = sku_purchases[sku_purchases["是否扣库存"].astype(str).str.strip() == "是"].copy()

    normal_sold = float(normal_sales["销售数量"].sum()) if not normal_sales.empty else 0.0
    exchange_net_out = float(exchange_sales["销售数量"].sum()) if not exchange_sales.empty else 0.0
    inbound_qty = float(inbound["变动数量"].sum()) if not inbound.empty else 0.0
    adjustment_qty = float(adjustments["变动数量"].sum()) if not adjustments.empty else 0.0
    staff_purchase_qty = float(stock_purchases["购买数量"].sum()) if not stock_purchases.empty else 0.0
    opening_stock = float(opening_stock)
    current_stock = float(current_stock)
    main_theory = opening_stock + inbound_qty + adjustment_qty - normal_sold
    diagnostic_theory = main_theory - exchange_net_out - staff_purchase_qty
    return {
        "summary": {
            "期初库存": round(opening_stock),
            "本期入库": round(inbound_qty),
            "本期盘点调整": round(adjustment_qty),
            "POS正常售出": round(normal_sold),
            "主公式理论库存": round(main_theory),
            "换货净出库": round(exchange_net_out),
            "员工内购扣库存": round(staff_purchase_qty),
            "诊断理论库存": round(diagnostic_theory),
            "当前库存": round(current_stock),
            "主公式差异": round(current_stock - main_theory),
            "诊断后差异": round(current_stock - diagnostic_theory),
        },
        "tables": {
            "normal_sales": normal_sales,
            "exchange_sales": exchange_sales,
            "restock": sku_restock,
            "staff_purchases": sku_purchases,
        },
    }

def compute_period_inventory_reconciliation(stock_df, sales_df, restock_df, start_date, end_date, snapshot_df=None, period_key=None, period_name=None, staff_purchase_df=None):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date

    stock = _bi_norm_stock(stock_df)
    sales = _bi_norm_sales(sales_df)
    restock = _bi_norm_restock(restock_df)
    purchases = _bi_norm_staff_purchases(staff_purchase_df)
    normal_sales = sales[~sales["订单号"].str.startswith("EXC-", na=False)].copy()
    exchange_sales = sales[sales["订单号"].str.startswith("EXC-", na=False)].copy()
    inbound = restock[restock["操作类型"].isin(BI_INBOUND_OPS)].copy()
    adjustments = restock[restock["操作类型"].isin(BI_ADJUSTMENT_OPS)].copy()
    stock_purchases = purchases[purchases["是否扣库存"].astype(str).str.strip() == "是"].copy()

    period_sales = normal_sales[(normal_sales["日期_dt"] >= start_date) & (normal_sales["日期_dt"] <= end_date)]
    period_exchange = exchange_sales[(exchange_sales["日期_dt"] >= start_date) & (exchange_sales["日期_dt"] <= end_date)]
    period_inbound = inbound[(inbound["记录日期_dt"] >= start_date) & (inbound["记录日期_dt"] <= end_date)]
    period_adjustments = adjustments[(adjustments["记录日期_dt"] >= start_date) & (adjustments["记录日期_dt"] <= end_date)]
    period_staff_purchases = stock_purchases[(stock_purchases["日期_dt"] >= start_date) & (stock_purchases["日期_dt"] <= end_date)]

    prior_sales = normal_sales[normal_sales["日期_dt"] < start_date]
    prior_exchange = exchange_sales[exchange_sales["日期_dt"] < start_date]
    prior_inbound = inbound[inbound["记录日期_dt"] < start_date]
    prior_adjustments = adjustments[adjustments["记录日期_dt"] < start_date]
    prior_staff_purchases = stock_purchases[stock_purchases["日期_dt"] < start_date]
    inbound_until_end = inbound[inbound["记录日期_dt"] <= end_date]

    sku_base = pd.concat([stock[BI_SKU_KEYS], normal_sales[BI_SKU_KEYS], exchange_sales[BI_SKU_KEYS], restock[BI_SKU_KEYS], purchases[BI_SKU_KEYS]], ignore_index=True).drop_duplicates()
    if sku_base.empty:
        return pd.DataFrame(columns=[
            "SKU", "商品名称", "颜色", "期初库存来源", "期初库存", "本期入库", "本期调整",
            "本期POS售出", "本期换货净出库", "本期员工内购", "本期可售量", "理论期末库存", "当前库存", "库存差异",
            "差异解释", "售罄率", "库存年龄天数", "库存预警"
        ])

    result = sku_base.merge(stock, on=BI_SKU_KEYS, how="left")
    for agg in [
        _bi_sum(period_inbound, "变动数量", "本期入库"),
        _bi_sum(period_adjustments, "变动数量", "本期调整"),
        _bi_sum(period_sales, "销售数量", "本期POS售出"),
        _bi_sum(period_exchange, "销售数量", "本期换货净出库"),
        _bi_sum(period_staff_purchases, "购买数量", "本期员工内购"),
        _bi_sum(prior_inbound, "变动数量", "期前入库"),
        _bi_sum(prior_adjustments, "变动数量", "期前调整"),
        _bi_sum(prior_sales, "销售数量", "期前POS售出"),
        _bi_sum(prior_exchange, "销售数量", "期前换货净出库"),
        _bi_sum(prior_staff_purchases, "购买数量", "期前员工内购"),
        _bi_sum(inbound_until_end, "变动数量", "截至期末入库记录"),
    ]:
        result = result.merge(agg, on=BI_SKU_KEYS, how="left")

    numeric_cols = [
        "当前库存", "本期入库", "本期调整", "本期POS售出", "本期换货净出库", "本期员工内购",
        "期前入库", "期前调整", "期前POS售出", "期前换货净出库", "期前员工内购", "截至期末入库记录"
    ]
    for col in numeric_cols:
        result[col] = _bi_num(result[col])

    historical_opening = (
        result["期前入库"]
        + result["期前调整"]
        - result["期前POS售出"]
        - result["期前换货净出库"]
        - result["期前员工内购"]
    )
    snapshots = _bi_snapshot_opening_stock(snapshot_df, period_key, period_name, start_date, end_date)
    result = result.merge(snapshots, on=BI_SKU_KEYS, how="left")
    has_snapshot = pd.notna(result["快照期初库存"])
    has_activity = (
        (result["当前库存"] != 0)
        | (result["本期POS售出"] != 0)
        | (result["本期换货净出库"] != 0)
        | (result["本期员工内购"] != 0)
        | (result["期前POS售出"] != 0)
        | (result["期前换货净出库"] != 0)
        | (result["期前员工内购"] != 0)
    )
    missing_inbound_record = (~has_snapshot) & (result["截至期末入库记录"] <= 0) & has_activity
    result["期初库存来源"] = "历史入库累计"
    result.loc[has_snapshot, "期初库存来源"] = "开档快照"
    result.loc[missing_inbound_record, "期初库存来源"] = "缺入库流水"
    result["期初库存"] = result["快照期初库存"].where(has_snapshot, historical_opening)
    result.loc[missing_inbound_record, "期初库存"] = 0
    result["本期可售量"] = (result["期初库存"] + result["本期入库"] + result["本期调整"]).clip(lower=0)
    result["理论期末库存"] = (
        result["期初库存"]
        + result["本期入库"]
        + result["本期调整"]
        - result["本期POS售出"]
        - result["本期换货净出库"]
        - result["本期员工内购"]
    )
    result["库存差异"] = result["当前库存"] - result["理论期末库存"]
    result["差异解释"] = result["库存差异"].apply(_bi_difference_note)
    result["售罄率"] = result.apply(lambda r: round(float(r["本期POS售出"]) / float(r["本期可售量"]), 4) if float(r["本期可售量"]) > 0 else 0.0, axis=1)

    first_inbound = inbound.dropna(subset=["记录日期_dt"]).groupby(BI_SKU_KEYS, as_index=False)["记录日期_dt"].min().rename(columns={"记录日期_dt": "首次入库日期"})
    result = result.merge(first_inbound, on=BI_SKU_KEYS, how="left")
    result["库存年龄天数"] = result["首次入库日期"].apply(lambda d: max((end_date - d).days + 1, 0) if pd.notna(d) else 0)
    result["库存预警"] = result.apply(_bi_inventory_warning, axis=1)
    result["SKU"] = result["商品名称"] + " (" + result["颜色"] + ")"

    for col in ["期初库存", "本期入库", "本期调整", "本期POS售出", "本期换货净出库", "本期员工内购", "本期可售量", "理论期末库存", "当前库存", "库存差异", "库存年龄天数"]:
        result[col] = pd.to_numeric(result[col], errors="coerce").fillna(0).round(0).astype(int)
    return result[[
        "SKU", "商品名称", "颜色", "期初库存来源", "期初库存", "本期入库", "本期调整",
        "本期POS售出", "本期换货净出库", "本期员工内购", "本期可售量", "理论期末库存", "当前库存", "库存差异",
        "差异解释", "售罄率", "库存年龄天数", "库存预警"
    ]].sort_values(["库存差异", "售罄率"], ascending=[True, False]).reset_index(drop=True)

def compute_period_sku_bi(stock_df, sales_df, restock_df, start_date, end_date):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    stock = _bi_norm_stock(stock_df)
    sales = _bi_norm_sales(sales_df)
    restock = _bi_norm_restock(restock_df)
    if stock.empty and sales.empty and restock.empty:
        return _bi_empty_frame()
    exchange_sales = sales[sales["订单号"].str.startswith("EXC-", na=False)].copy()
    normal_sales = sales[~sales["订单号"].str.startswith("EXC-", na=False)].copy()
    inbound = restock[restock["操作类型"].isin(BI_INBOUND_OPS)].copy()
    period_sales = normal_sales[(normal_sales["日期_dt"] >= start_date) & (normal_sales["日期_dt"] <= end_date)]
    period_exchange = exchange_sales[(exchange_sales["日期_dt"] >= start_date) & (exchange_sales["日期_dt"] <= end_date)]
    period_inbound = inbound[(inbound["记录日期_dt"] >= start_date) & (inbound["记录日期_dt"] <= end_date)]
    after_start_sales = normal_sales[normal_sales["日期_dt"] >= start_date]
    after_start_inbound = inbound[inbound["记录日期_dt"] >= start_date]
    sku_base = pd.concat([stock[BI_SKU_KEYS], normal_sales[BI_SKU_KEYS], inbound[BI_SKU_KEYS], exchange_sales[BI_SKU_KEYS]], ignore_index=True).drop_duplicates()
    if sku_base.empty:
        return _bi_empty_frame()
    result = sku_base.merge(stock, on=BI_SKU_KEYS, how="left")
    for agg in [
        _bi_sum(period_inbound, "变动数量", "本期入库"),
        _bi_sum(period_sales, "销售数量", "本期POS售出"),
        _bi_sum(period_sales, "总营业额", "销售额"),
        _bi_sum(period_exchange, "销售数量", "换货参考数量"),
        _bi_sum(after_start_sales, "销售数量", "期后售出"),
        _bi_sum(after_start_inbound, "变动数量", "期后入库"),
    ]:
        result = result.merge(agg, on=BI_SKU_KEYS, how="left")
    for col in ["当前库存", "进价成本", "售卖价格", "本期入库", "本期POS售出", "销售额", "换货参考数量", "期后售出", "期后入库"]:
        result[col] = _bi_num(result[col])
    result["期初库存"] = (result["当前库存"] + result["期后售出"] - result["期后入库"]).clip(lower=0)
    result["本期可售量"] = result["期初库存"] + result["本期入库"]
    period_days = max((end_date - start_date).days + 1, 1)
    result["售罄率"] = result.apply(lambda r: round(float(r["本期POS售出"]) / float(r["本期可售量"]), 4) if float(r["本期可售量"]) > 0 else 0.0, axis=1)
    result["日均销量"] = (result["本期POS售出"] / period_days).round(3)
    result["单件毛利"] = result["售卖价格"] - result["进价成本"]
    result["毛利率"] = result.apply(lambda r: round(float(r["单件毛利"]) / float(r["售卖价格"]), 4) if float(r["售卖价格"]) > 0 else 0.0, axis=1)
    result["毛利贡献"] = result["销售额"] - result["本期POS售出"] * result["进价成本"]
    first_inbound = inbound.dropna(subset=["记录日期_dt"]).groupby(BI_SKU_KEYS, as_index=False)["记录日期_dt"].min().rename(columns={"记录日期_dt": "首次入库日期"})
    result = result.merge(first_inbound, on=BI_SKU_KEYS, how="left")
    result["库存年龄天数"] = result["首次入库日期"].apply(lambda d: max((end_date - d).days + 1, 0) if pd.notna(d) else 0)
    max_daily_sales = float(result["日均销量"].max()) if not result.empty else 0.0
    max_profit = float(result["毛利贡献"].max()) if not result.empty else 0.0
    scores = result.apply(lambda row: _bi_score_row(row, max_daily_sales, max_profit), axis=1)
    result["动销分"] = [s[0] for s in scores]
    result["利润分"] = [s[1] for s in scores]
    result["系统分类"] = result.apply(_bi_classify, axis=1)
    result["辅助标签"] = result.apply(_bi_tags, axis=1)
    result["库存预警"] = result.apply(_bi_inventory_warning, axis=1)
    result["SKU"] = result["商品名称"] + " (" + result["颜色"] + ")"
    for col in ["期初库存", "本期入库", "本期可售量", "本期POS售出", "换货参考数量", "当前库存", "库存年龄天数"]:
        result[col] = result[col].round(0).astype(int)
    return result[[
        "SKU", "商品名称", "颜色", "期初库存", "本期入库", "本期可售量", "本期POS售出", "换货参考数量",
        "售罄率", "日均销量", "当前库存", "库存年龄天数", "销售额", "单件毛利", "毛利率", "毛利贡献",
        "动销分", "利润分", "系统分类", "辅助标签", "库存预警"
    ]].sort_values(["系统分类", "动销分", "利润分"], ascending=[True, False, False]).reset_index(drop=True)

def compare_periods(stock_df, sales_df, restock_df, period_a, period_b):
    name_a, start_a, end_a = period_a
    name_b, start_b, end_b = period_b
    a = compute_period_sku_bi(stock_df, sales_df, restock_df, start_a, end_a)
    b = compute_period_sku_bi(stock_df, sales_df, restock_df, start_b, end_b)
    key_cols = ["SKU", "商品名称", "颜色"]
    compare_cols = ["本期POS售出", "售罄率", "销售额", "毛利贡献", "动销分", "利润分", "系统分类"]
    merged = a[key_cols + compare_cols].merge(b[key_cols + compare_cols], on=key_cols, how="outer", suffixes=("_A_raw", "_B_raw")).fillna(0)
    for col in compare_cols:
        merged.rename(columns={f"{col}_A_raw": f"A_{col}", f"{col}_B_raw": f"B_{col}"}, inplace=True)
    merged["档期A"] = name_a
    merged["档期B"] = name_b
    merged["售出变化"] = _bi_num(merged["B_本期POS售出"]) - _bi_num(merged["A_本期POS售出"])
    merged["售罄率变化"] = _bi_num(merged["B_售罄率"]) - _bi_num(merged["A_售罄率"])
    merged["销售额变化"] = _bi_num(merged["B_销售额"]) - _bi_num(merged["A_销售额"])
    merged["毛利贡献变化"] = _bi_num(merged["B_毛利贡献"]) - _bi_num(merged["A_毛利贡献"])
    merged["分类变化"] = merged.apply(lambda r: r["B_系统分类"] if r["A_系统分类"] == r["B_系统分类"] else f"{r['A_系统分类']} → {r['B_系统分类']}", axis=1)
    return merged.sort_values(["售出变化", "销售额变化"], ascending=[False, False]).reset_index(drop=True)

def compute_period_financials(stock_df, sales_df, attendance_df, start_date, end_date):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    sales = _bi_norm_sales(sales_df)
    stock = _bi_norm_stock(stock_df)
    attendance = attendance_df.copy()
    period_sales = sales[(sales["日期_dt"] >= start_date) & (sales["日期_dt"] <= end_date)].copy()
    if not period_sales.empty:
        cost_lookup = stock[BI_SKU_KEYS + ["进价成本"]].copy()
        period_sales = period_sales.merge(cost_lookup, on=BI_SKU_KEYS, how="left")
        period_sales["进价成本"] = _bi_num(period_sales["进价成本"])
        period_sales["总进价成本"] = period_sales["销售数量"] * period_sales["进价成本"]
    else:
        period_sales["总进价成本"] = pd.Series(dtype="float64")
    if attendance.empty:
        wage_total = 0.0
    else:
        if "日期" not in attendance.columns:
            attendance["日期"] = ""
        attendance["日期_dt"] = _bi_dates(attendance, "日期")
        if "核算薪资" not in attendance.columns:
            attendance["核算薪资"] = 0
        attendance["核算薪资"] = _bi_num(attendance["核算薪资"])
        period_att = attendance[(attendance["日期_dt"] >= start_date) & (attendance["日期_dt"] <= end_date)]
        wage_total = float(period_att["核算薪资"].sum()) if not period_att.empty else 0.0
    gross = float(period_sales["总营业额"].sum()) if not period_sales.empty else 0.0
    cogs = float(period_sales["总进价成本"].sum()) if not period_sales.empty else 0.0
    cash_values = _takashimaya_cash_values(gross)
    gross_profit = cash_values["预计银行到账"] - cogs
    net_profit = gross_profit - wage_total
    net_margin = (net_profit / gross * 100) if gross > 0 else 0.0
    return {
        "总营业额": round(gross, 2),
        "免税净营业额": round(cash_values["免税净营业额"], 2),
        "代扣GST(9%)": round(cash_values["代扣GST(9%)"], 2),
        "商场抽成(36%)": round(cash_values["商场抽成(36%)"], 2),
        "高岛屋抽成GST(9%)": round(cash_values["高岛屋抽成GST(9%)"], 2),
        "抽成后金额(未扣抽成GST)": round(
            cash_values["抽成后金额(未扣抽成GST)"], 2
        ),
        "预计银行到账": round(cash_values["预计银行到账"], 2),
        "商场实际回款": round(cash_values["预计银行到账"], 2),
        "总进价成本": round(cogs, 2),
        "人工成本": round(wage_total, 2),
        "毛利润": round(gross_profit, 2),
        "真实净利润": round(net_profit, 2),
        "含税净利率%": round(net_margin, 2),
    }


def _daily_financial_values(gross, cogs, wage):
    cash_values = _takashimaya_cash_values(gross)
    gross = cash_values["免税净营业额"] * (1 + CUSTOMER_GST_RATE)
    cogs = float(cogs or 0.0)
    wage = float(wage or 0.0)
    return {
        "营业额": round(gross, 2),
        "免税净营业额": round(cash_values["免税净营业额"], 2),
        "代扣GST(9%)": round(cash_values["代扣GST(9%)"], 2),
        "商场抽成(36%)": round(cash_values["商场抽成(36%)"], 2),
        "高岛屋抽成GST(9%)": round(cash_values["高岛屋抽成GST(9%)"], 2),
        "抽成后金额(未扣抽成GST)": round(
            cash_values["抽成后金额(未扣抽成GST)"], 2
        ),
        "预计银行到账": round(cash_values["预计银行到账"], 2),
        "商场实际回款": round(cash_values["预计银行到账"], 2),
        "商品成本": round(cogs, 2),
        "人工成本": round(wage, 2),
        "净利润": round(cash_values["预计银行到账"] - cogs - wage, 2),
    }


def compute_daily_profit_diagnosis(stock_df, sales_df, attendance_df, target_date):
    target_date = pd.to_datetime(target_date).date()
    detail_columns = [
        "商品名称",
        "颜色",
        "销售数量",
        "实际成交单价",
        "当前商品原价",
        "折扣率%",
        "单件成本",
        "实际单件净贡献",
        "原价单件净贡献",
        "利润损失",
        "状态",
    ]

    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for col in BI_SKU_KEYS:
        if col not in stock.columns:
            stock[col] = ""
        stock[col] = stock[col].fillna("").astype(str).str.strip()
    for col in ["进价成本", "售卖价格"]:
        if col not in stock.columns:
            stock[col] = pd.NA
    stock_cost = pd.to_numeric(stock["进价成本"], errors="coerce")
    stock_price = pd.to_numeric(stock["售卖价格"], errors="coerce")
    stock["成本缺失"] = stock_cost.isna() | stock_cost.le(0)
    stock["原价缺失"] = stock_price.isna() | stock_price.le(0)
    stock["进价成本"] = stock_cost.where(stock_cost.gt(0), 0.0).fillna(0.0)
    stock["售卖价格"] = stock_price.where(stock_price.gt(0), 0.0).fillna(0.0)
    stock = stock.drop_duplicates(subset=BI_SKU_KEYS, keep="last")

    sales = sales_df.copy() if sales_df is not None else pd.DataFrame()
    for col in BI_SKU_KEYS:
        if col not in sales.columns:
            sales[col] = ""
        sales[col] = sales[col].fillna("").astype(str).str.strip()
    if "日期" not in sales.columns:
        sales["日期"] = ""
    sales["日期_dt"] = _bi_dates(sales, "日期")
    for col in ["销售数量", "成交单价"]:
        if col not in sales.columns:
            sales[col] = 0
    quantity_values = pd.to_numeric(sales["销售数量"], errors="coerce")
    unit_price_values = pd.to_numeric(sales["成交单价"], errors="coerce")
    for col in ["销售数量", "成交单价"]:
        sales[col] = _bi_num(sales[col])
    if "总营业额" not in sales.columns:
        sales["总营业额"] = pd.NA
    reported_revenue = pd.to_numeric(sales["总营业额"], errors="coerce")
    invalid_reported_revenue = (
        reported_revenue.isna()
        | reported_revenue.eq(float("inf"))
        | reported_revenue.eq(float("-inf"))
    )
    finite_quantity = (
        quantity_values.notna()
        & quantity_values.ne(float("inf"))
        & quantity_values.ne(float("-inf"))
    )
    finite_unit_price = (
        unit_price_values.notna()
        & unit_price_values.ne(float("inf"))
        & unit_price_values.ne(float("-inf"))
    )
    sales["营业额已重建"] = (
        invalid_reported_revenue
        & finite_quantity
        & quantity_values.ne(0)
        & finite_unit_price
    )
    sales["总营业额"] = reported_revenue.mask(invalid_reported_revenue)
    sales.loc[sales["营业额已重建"], "总营业额"] = (
        quantity_values[sales["营业额已重建"]]
        * unit_price_values[sales["营业额已重建"]]
    )
    sales["总营业额"] = _bi_num(sales["总营业额"])
    day_sales = sales[sales["日期_dt"] == target_date].copy()

    attendance = attendance_df.copy() if attendance_df is not None else pd.DataFrame()
    if "日期" not in attendance.columns:
        attendance["日期"] = ""
    attendance["日期_dt"] = _bi_dates(attendance, "日期")
    if "核算薪资" not in attendance.columns:
        attendance["核算薪资"] = 0
    attendance["核算薪资"] = _bi_num(attendance["核算薪资"])
    day_attendance = attendance[attendance["日期_dt"] == target_date]
    wage = float(day_attendance["核算薪资"].sum()) if not day_attendance.empty else 0.0

    if day_sales.empty:
        actual = _daily_financial_values(0.0, 0.0, wage)
        return {
            "summary": {
                "实际营业额": actual["营业额"],
                "原价模拟营业额": actual["营业额"],
                "实际抽成后金额(未扣抽成GST)": actual[
                    "抽成后金额(未扣抽成GST)"
                ],
                "原价模拟抽成后金额(未扣抽成GST)": actual[
                    "抽成后金额(未扣抽成GST)"
                ],
                "实际高岛屋抽成GST(9%)": actual["高岛屋抽成GST(9%)"],
                "原价模拟高岛屋抽成GST(9%)": actual["高岛屋抽成GST(9%)"],
                "实际预计银行到账": actual["预计银行到账"],
                "原价模拟预计银行到账": actual["预计银行到账"],
                "商场实际回款": actual["商场实际回款"],
                "原价模拟回款": actual["商场实际回款"],
                "商品成本": actual["商品成本"],
                "人工成本": actual["人工成本"],
                "实际净利润": actual["净利润"],
                "原价模拟净利润": actual["净利润"],
                "折扣减少营业额": 0.0,
                "折扣减少净利润": 0.0,
            },
            "sku_detail": pd.DataFrame(columns=detail_columns),
            "warnings": [],
            "has_data": not day_attendance.empty,
        }

    stock_columns = BI_SKU_KEYS + ["进价成本", "售卖价格", "成本缺失", "原价缺失"]
    day_sales = day_sales.merge(stock[stock_columns], on=BI_SKU_KEYS, how="left")
    day_sales["成本缺失"] = (
        day_sales["成本缺失"].isna() | day_sales["成本缺失"].eq(True)
    )
    day_sales["原价缺失"] = (
        day_sales["原价缺失"].isna() | day_sales["原价缺失"].eq(True)
    )
    day_sales["进价成本"] = _bi_num(day_sales["进价成本"])
    day_sales["售卖价格"] = _bi_num(day_sales["售卖价格"])

    day_sales["实际成交单价"] = day_sales["成交单价"]
    nonzero_quantity = day_sales["销售数量"] != 0
    day_sales.loc[nonzero_quantity, "实际成交单价"] = (
        day_sales.loc[nonzero_quantity, "总营业额"]
        / day_sales.loc[nonzero_quantity, "销售数量"]
    )
    positive_quantity = day_sales["销售数量"] > 0
    day_sales["模拟单价"] = day_sales["实际成交单价"]
    repriced = positive_quantity & ~day_sales["原价缺失"]
    day_sales.loc[repriced, "模拟单价"] = day_sales.loc[
        repriced, ["售卖价格", "实际成交单价"]
    ].max(axis=1)
    day_sales["总进价成本"] = day_sales["销售数量"] * day_sales["进价成本"]
    day_sales["原价模拟营业额"] = day_sales["总营业额"]
    day_sales.loc[positive_quantity, "原价模拟营业额"] = (
        day_sales.loc[positive_quantity, "销售数量"]
        * day_sales.loc[positive_quantity, "模拟单价"]
    )

    actual_gross = float(day_sales["总营业额"].sum())
    simulated_gross = float(day_sales["原价模拟营业额"].sum())
    discount_gross = max(simulated_gross - actual_gross, 0.0)
    simulated_gross = actual_gross + discount_gross
    cogs = float(day_sales["总进价成本"].sum())
    actual = _daily_financial_values(actual_gross, cogs, wage)
    simulated = _daily_financial_values(simulated_gross, cogs, wage)

    grouped = day_sales.groupby(BI_SKU_KEYS, as_index=False).agg(
        {
            "销售数量": "sum",
            "总营业额": "sum",
            "原价模拟营业额": "sum",
            "进价成本": "last",
            "售卖价格": "last",
            "成本缺失": "max",
            "原价缺失": "max",
        }
    )
    grouped["实际成交单价"] = grouped["总营业额"] / grouped["销售数量"].replace(0, pd.NA)
    zero_quantity = grouped["销售数量"] == 0
    grouped.loc[zero_quantity, "实际成交单价"] = 0.0
    grouped["成交高于档案价"] = (
        grouped["销售数量"].gt(0)
        & ~grouped["原价缺失"]
        & grouped["实际成交单价"].gt(grouped["售卖价格"])
    )
    grouped["模拟单价"] = (
        grouped["原价模拟营业额"] / grouped["销售数量"].replace(0, pd.NA)
    )
    grouped.loc[zero_quantity, "模拟单价"] = 0.0
    grouped["模拟单价"] = grouped[["模拟单价", "实际成交单价"]].max(axis=1)
    grouped["折扣率%"] = (
        grouped["实际成交单价"] / grouped["售卖价格"].replace(0, pd.NA) * 100
    )
    grouped["折扣率%"] = pd.to_numeric(grouped["折扣率%"], errors="coerce").fillna(100.0)
    retained_cash_factor = (
        1
        - TAKASHIMAYA_COMMISSION_RATE
        - TAKASHIMAYA_COMMISSION_RATE * TAKASHIMAYA_COMMISSION_GST_RATE
    ) / (1 + CUSTOMER_GST_RATE)
    grouped["实际单件净贡献"] = (
        grouped["实际成交单价"] * retained_cash_factor - grouped["进价成本"]
    )
    grouped["原价单件净贡献"] = (
        grouped["模拟单价"] * retained_cash_factor - grouped["进价成本"]
    )
    nonpositive_quantity = grouped["销售数量"] <= 0
    grouped.loc[
        nonpositive_quantity,
        ["实际单件净贡献", "原价单件净贡献"],
    ] = 0.0
    grouped["利润损失"] = (
        grouped["原价模拟营业额"] - grouped["总营业额"]
    ).clip(lower=0) * retained_cash_factor

    def status_for(row):
        if row["成本缺失"] or row["原价缺失"]:
            return "资料不完整"
        if row["销售数量"] <= 0:
            return "退款/数量冲抵"
        if row["实际单件净贡献"] < 0:
            return "亏损销售"
        if row["成交高于档案价"]:
            return "成交价高于当前档案价"
        if row["折扣率%"] < 80:
            return "深度折扣"
        if row["折扣率%"] < 95:
            return "轻度折扣"
        return "接近原价"

    grouped["状态"] = grouped.apply(status_for, axis=1)
    detail = grouped.rename(
        columns={"售卖价格": "当前商品原价", "进价成本": "单件成本"}
    )[detail_columns]
    detail = detail.round(
        {
            "实际成交单价": 2,
            "当前商品原价": 2,
            "折扣率%": 1,
            "单件成本": 2,
            "实际单件净贡献": 2,
            "原价单件净贡献": 2,
            "利润损失": 2,
        }
    )

    warnings = []
    if bool(day_sales["营业额已重建"].any()):
        warnings.append("部分交易缺少有效总营业额，已按销售数量乘以成交单价重建。")
    if bool(day_sales["原价缺失"].any()):
        warnings.append("部分 SKU 缺少当前原价，相关行按实际成交价保守模拟。")
    if bool(day_sales["成本缺失"].any()):
        warnings.append("部分 SKU 缺少进价成本，已按 0 计算，当前净利润可能偏高。")
    if bool(grouped["成交高于档案价"].any()):
        warnings.append("部分 SKU 的平均成交价高于当前档案价，请核对当前档案价。")

    return {
        "summary": {
            "实际营业额": actual["营业额"],
            "原价模拟营业额": simulated["营业额"],
            "实际抽成后金额(未扣抽成GST)": actual[
                "抽成后金额(未扣抽成GST)"
            ],
            "原价模拟抽成后金额(未扣抽成GST)": simulated[
                "抽成后金额(未扣抽成GST)"
            ],
            "实际高岛屋抽成GST(9%)": actual["高岛屋抽成GST(9%)"],
            "原价模拟高岛屋抽成GST(9%)": simulated["高岛屋抽成GST(9%)"],
            "实际预计银行到账": actual["预计银行到账"],
            "原价模拟预计银行到账": simulated["预计银行到账"],
            "商场实际回款": actual["商场实际回款"],
            "原价模拟回款": simulated["商场实际回款"],
            "商品成本": actual["商品成本"],
            "人工成本": actual["人工成本"],
            "实际净利润": actual["净利润"],
            "原价模拟净利润": simulated["净利润"],
            "折扣减少营业额": round(discount_gross, 2),
            "折扣减少净利润": round(discount_gross * retained_cash_factor, 2),
        },
        "sku_detail": detail,
        "warnings": warnings,
        "has_data": True,
    }


def allocate_category_wages(revenue_by_system, total_wage):
    revenues = {}
    for key, value in (revenue_by_system or {}).items():
        numeric = _bi_num(value)
        revenues[str(key)] = max(float(numeric), 0.0)

    wage = max(float(_bi_num(total_wage)), 0.0)
    wage_cents = int(round(wage * 100))
    total_revenue = sum(revenues.values())
    if total_revenue <= 0 or wage_cents <= 0:
        return {key: 0.0 for key in revenues}

    raw_cents = {
        key: wage_cents * revenue / total_revenue
        for key, revenue in revenues.items()
    }
    allocated_cents = {
        key: int(value)
        for key, value in raw_cents.items()
    }
    remaining_cents = wage_cents - sum(allocated_cents.values())
    remainder_order = sorted(
        revenues,
        key=lambda key: (
            raw_cents[key] - allocated_cents[key],
            revenues[key],
        ),
        reverse=True,
    )
    for index in range(remaining_cents):
        allocated_cents[remainder_order[index % len(remainder_order)]] += 1

    return {
        key: round(cents / 100, 2)
        for key, cents in allocated_cents.items()
    }


def _staff_identity(value):
    if value is None or pd.isna(value):
        return ""
    return str(value).strip().casefold()


def build_daily_close_summary(
    stock_df,
    sales_df,
    attendance_df,
    restock_df,
    report_date,
    allocated_wage=None,
):
    report_date = pd.to_datetime(report_date).date()

    sales = sales_df.copy() if sales_df is not None else pd.DataFrame()
    for col in ["订单号", "收银员", "商品名称", "颜色"]:
        if col not in sales.columns:
            sales[col] = ""
        sales[col] = sales[col].fillna("").astype(str).str.strip()
    if "日期" not in sales.columns:
        sales["日期"] = ""
    sales["日期_dt"] = _bi_dates(sales, "日期")
    for col in ["销售数量", "成交单价", "总营业额"]:
        if col not in sales.columns:
            sales[col] = 0
        sales[col] = _bi_num(sales[col])
    sales["收银员键"] = sales["收银员"].map(_staff_identity)

    date_sales = sales[sales["日期_dt"] == report_date].copy()
    exchange_rows = date_sales[
        date_sales["订单号"].str.startswith("EXC-", na=False)
    ].copy()
    excluded_order = date_sales["订单号"].str.startswith(
        ("EXC-", "EMPBUY-"),
        na=False,
    )
    pos_sales = date_sales[~excluded_order].copy()
    positive_sales = pos_sales[pos_sales["销售数量"] > 0].copy()
    refund_rows = pos_sales[pos_sales["销售数量"] < 0].copy()

    attendance = (
        attendance_df.copy()
        if attendance_df is not None
        else pd.DataFrame()
    )
    attendance_business_columns = [
        "员工姓名",
        "日期",
        "开始时间",
        "结束时间",
        "工作时长",
        "核算薪资",
    ]
    for col in ["员工姓名", "日期", "开始时间", "结束时间"]:
        if col not in attendance.columns:
            attendance[col] = ""
        attendance[col] = attendance[col].fillna("").astype(str).str.strip()
    for col in ["工作时长", "核算薪资"]:
        if col not in attendance.columns:
            attendance[col] = 0
        attendance[col] = _bi_num(attendance[col])
    attendance["日期_dt"] = _bi_dates(attendance, "日期")
    duplicate_attendance = attendance.duplicated(
        subset=attendance_business_columns,
        keep="first",
    )
    duplicate_attendance_count = int(
        (
            duplicate_attendance
            & attendance["日期_dt"].eq(report_date)
        ).sum()
    )
    attendance = attendance.loc[~duplicate_attendance].copy()
    attendance["员工键"] = attendance["员工姓名"].map(_staff_identity)

    diagnosis = compute_daily_profit_diagnosis(
        stock_df,
        pos_sales.assign(日期=report_date.strftime("%Y/%m/%d")),
        attendance,
        report_date,
    )
    financial = diagnosis["summary"]

    day_attendance = attendance[
        attendance["日期_dt"] == report_date
    ].copy()

    if pos_sales.empty:
        staff_sales = pd.DataFrame(
            columns=["员工键", "销售显示名", "个人销售额", "销售件数"]
        )
    else:
        staff_revenue = (
            pos_sales.groupby("收银员键", as_index=False)
            .agg(
                销售显示名=("收银员", "first"),
                个人销售额=("总营业额", "sum"),
            )
        )
        staff_items = (
            positive_sales.groupby("收银员键", as_index=False)["销售数量"]
            .sum()
            .rename(
                columns={
                    "销售数量": "销售件数",
                }
            )
        )
        staff_sales = pd.merge(
            staff_revenue,
            staff_items,
            on="收银员键",
            how="outer",
        ).rename(columns={"收银员键": "员工键"})
        staff_sales = staff_sales.fillna(
            {"个人销售额": 0.0, "销售件数": 0.0}
        )

    if positive_sales.empty:
        top_skus = pd.DataFrame(
            columns=["商品名称", "颜色", "销售数量", "总营业额"]
        )
        order_count = 0
        blank_order_count = 0
    else:
        top_skus = (
            positive_sales.groupby(["商品名称", "颜色"], as_index=False)[
                ["销售数量", "总营业额"]
            ]
            .sum()
            .sort_values(
                ["销售数量", "总营业额"],
                ascending=False,
                kind="stable",
            )
            .head(5)
            .reset_index(drop=True)
        )
        blank_order_rows = positive_sales["订单号"].eq("")
        historical_rows = positive_sales["订单号"].str.contains(
            "历史单",
            na=False,
        )
        regular_rows = ~(blank_order_rows | historical_rows)
        blank_order_count = int(blank_order_rows.sum())
        order_count = int(
            positive_sales.loc[regular_rows, "订单号"].nunique()
            + historical_rows.sum()
            + blank_order_count
        )

    staff_attendance = (
        day_attendance.groupby("员工键", as_index=False)
        .agg(
            员工姓名=("员工姓名", "first"),
            工作时长=("工作时长", "sum"),
            核算薪资=("核算薪资", "sum"),
        )
    )
    staff = pd.merge(
        staff_attendance,
        staff_sales,
        on="员工键",
        how="outer",
    )
    if "员工姓名" not in staff.columns:
        staff["员工姓名"] = ""
    if "销售显示名" not in staff.columns:
        staff["销售显示名"] = ""
    attendance_name = staff["员工姓名"].fillna("").astype(str).str.strip()
    sales_name = staff["销售显示名"].fillna("").astype(str).str.strip()
    staff["员工姓名"] = attendance_name.where(
        attendance_name.ne(""),
        sales_name,
    )
    staff = staff.drop(columns=["员工键", "销售显示名"], errors="ignore")
    for col in ["工作时长", "核算薪资", "个人销售额", "销售件数"]:
        if col not in staff.columns:
            staff[col] = 0.0
        staff[col] = _bi_num(staff[col])

    restock = restock_df.copy() if restock_df is not None else pd.DataFrame()
    if "记录日期" not in restock.columns:
        restock["记录日期"] = ""
    restock["记录日期_dt"] = _bi_dates(restock, "记录日期")
    inventory_events = restock[
        restock["记录日期_dt"] == report_date
    ].copy()
    event_columns = [
        "记录日期",
        "操作类型",
        "商品名称",
        "颜色",
        "变动数量",
        "库位详情",
        "备注",
    ]
    for col in event_columns:
        if col not in inventory_events.columns:
            inventory_events[col] = ""
    inventory_events = inventory_events[event_columns].reset_index(drop=True)

    diagnosed_wage = max(float(_bi_num(financial["人工成本"])), 0.0)
    wage = (
        diagnosed_wage
        if allocated_wage is None
        else max(float(_bi_num(allocated_wage)), 0.0)
    )
    settlement = float(financial["商场实际回款"])
    product_cost = float(financial["商品成本"])
    gross = float(financial["实际营业额"])
    contribution = settlement - product_cost
    breakeven = round(contribution / wage * 100, 2) if wage > 0 else None

    admin_summary = {
        "营业额": round(gross, 2),
        "订单数": order_count,
        "售出件数": int(positive_sales["销售数量"].sum())
        if not positive_sales.empty
        else 0,
        "商场实际回款": round(settlement, 2),
        "商场抽成": round(gross / 1.09 * 0.36, 2),
        "商品成本": round(product_cost, 2),
        "人工成本": round(wage, 2),
        "真实净利润": round(contribution - wage, 2),
        "保本完成度%": breakeven,
    }
    public_summary = {
        key: admin_summary[key]
        for key in ["营业额", "订单数", "售出件数"]
    }
    alert_statuses = {"深度折扣", "亏损销售", "资料不完整"}
    discount_alerts = diagnosis["sku_detail"]
    if "状态" in discount_alerts.columns:
        discount_alerts = discount_alerts[
            discount_alerts["状态"].isin(alert_statuses)
        ].copy()
    else:
        discount_alerts = discount_alerts.iloc[0:0].copy()
    warnings = list(diagnosis.get("warnings", []))
    if blank_order_count:
        warnings.append(
            f"发现 {blank_order_count} 条空订单号正向销售，订单数已按逐行口径计算。"
        )
    if duplicate_attendance_count:
        warnings.append(
            f"发现并忽略 {duplicate_attendance_count} 条完全重复考勤，"
            "人工成本和工时均按去重后记录计算。"
        )

    return {
        "admin_summary": admin_summary,
        "public_summary": public_summary,
        "staff": staff.reset_index(drop=True),
        "top_skus": top_skus,
        "discount_alerts": discount_alerts.reset_index(drop=True),
        "inventory_events": inventory_events,
        "exchange_count": int(len(exchange_rows)),
        "refund_count": int(len(refund_rows)),
        "refunded_items": int(abs(refund_rows["销售数量"].sum())),
        "warnings": warnings,
    }


def get_daily_close_view(close_result, role, staff_name=""):
    if str(role or "").strip().lower() == "admin":
        return close_result

    staff_key = _staff_identity(staff_name)
    staff = close_result.get("staff", pd.DataFrame()).copy()
    if "员工姓名" in staff.columns:
        staff = staff[
            staff["员工姓名"].map(_staff_identity) == staff_key
        ]
    else:
        staff = staff.iloc[0:0]
    my_sales = (
        float(_bi_num(staff["个人销售额"]).sum())
        if "个人销售额" in staff.columns
        else 0.0
    )
    my_hours = (
        float(_bi_num(staff["工作时长"]).sum())
        if "工作时长" in staff.columns
        else 0.0
    )

    public = close_result.get("public_summary", {})
    summary = {
        key: public.get(key, 0)
        for key in ["营业额", "订单数", "售出件数"]
    }
    summary["我的销售额"] = round(my_sales, 2)
    summary["我的工时"] = round(my_hours, 2)

    top_skus = close_result.get("top_skus", pd.DataFrame()).copy()
    safe_top_columns = ["商品名称", "颜色", "销售数量", "总营业额"]
    for col in safe_top_columns:
        if col not in top_skus.columns:
            top_skus[col] = "" if col in BI_SKU_KEYS else 0
    return {
        "summary": summary,
        "top_skus": top_skus[safe_top_columns],
        "exchange_count": int(close_result.get("exchange_count", 0)),
    }


def _close_text(value):
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def validate_daily_close_payload(inventory_status, special_status, explanation):
    inventory_status = _close_text(inventory_status)
    special_status = _close_text(special_status)
    if (
        inventory_status not in {"正常", "有异常"}
        or special_status not in {"没有", "有"}
    ):
        return False, "库存状态或特殊事项状态无效。"
    has_abnormal = inventory_status == "有异常" or special_status == "有"
    if has_abnormal and not _close_text(explanation):
        return False, "存在异常或特殊事项时，必须填写异常说明。"
    return True, ""


def close_report_status(row):
    if row is None or not hasattr(row, "get"):
        return "未提交"
    inventory_status = _close_text(row.get("库存状态", ""))
    special_status = _close_text(row.get("特殊事项状态", ""))
    if (
        inventory_status not in {"正常", "有异常"}
        or special_status not in {"没有", "有"}
    ):
        return "未提交"
    if inventory_status == "有异常" or special_status == "有":
        return "有异常"
    return "已提交"


def daily_close_snapshot_statuses(snapshot):
    statuses = {key: "待加载" for key in ("titanium", "silk", "titanium_new", "ceramic")}
    if not snapshot:
        return statuses

    report_day = pd.to_datetime(snapshot.get("date"), errors="coerce")
    records = snapshot.get("records")
    if pd.isna(report_day) or not isinstance(records, pd.DataFrame):
        return statuses

    record_dates = pd.to_datetime(
        records.get("报告日期", pd.Series(dtype="object", index=records.index)),
        errors="coerce",
    ).dt.date
    record_systems = (
        records.get("品类系统", pd.Series(dtype="object", index=records.index))
        .fillna("")
        .astype(str)
        .str.strip()
    )
    system_labels = {"titanium": "钛杯系统", "silk": "丝绸系统",
                     "titanium_new": "钛杯新品牌", "ceramic": "景德镇瓷器"}
    for system_key, system_label in system_labels.items():
        matching_rows = records.loc[
            record_dates.eq(report_day.date())
            & record_systems.isin([system_key, system_label])
        ]
        row = matching_rows.iloc[-1] if not matching_rows.empty else None
        statuses[system_key] = close_report_status(row)
    return statuses


def upsert_daily_close_record(frame, record, columns):
    frame = (
        frame.copy()
        if frame is not None
        else pd.DataFrame(columns=columns)
    )
    for col in columns:
        if col not in frame.columns:
            frame[col] = ""
    frame = frame[columns]

    raw_report_date = record.get("报告日期", "")
    report_date = pd.to_datetime(
        raw_report_date,
        errors="coerce",
    )
    normalized_date = (
        report_date.strftime("%Y-%m-%d")
        if not pd.isna(report_date)
        else _close_text(raw_report_date)
    )
    system_key = _close_text(record.get("品类系统", ""))
    frame_dates = pd.to_datetime(
        frame["报告日期"],
        errors="coerce",
    ).dt.strftime("%Y-%m-%d")
    frame_dates = frame_dates.fillna(
        frame["报告日期"].fillna("").astype(str).str.strip()
    )
    frame_systems = frame["品类系统"].map(_close_text)
    if normalized_date and system_key:
        keep_mask = ~(
            frame_dates.eq(normalized_date)
            & frame_systems.eq(system_key)
        )
    else:
        keep_mask = pd.Series(True, index=frame.index)

    new_record = {
        col: record.get(col, "")
        for col in columns
    }
    new_record["报告日期"] = normalized_date
    new_record["品类系统"] = system_key
    new_row = pd.DataFrame([new_record], columns=columns)
    return pd.concat(
        [new_row, frame.loc[keep_mask]],
        ignore_index=True,
    )


def _dashboard_traffic(traffic_df):
    traffic = traffic_df.copy()
    if traffic.empty:
        return pd.DataFrame(columns=["日期_dt", "有效客流"])
    if "日期" not in traffic.columns:
        traffic["日期"] = ""
    traffic["日期_dt"] = _bi_dates(traffic, "日期")
    if "有效客流" not in traffic.columns:
        traffic["有效客流"] = 0
    traffic["有效客流"] = _bi_num(traffic["有效客流"])
    return traffic

def _dashboard_sales_with_cost(stock_df, sales_df, start_date, end_date):
    sales = _bi_norm_sales(sales_df)
    stock = _bi_norm_stock(stock_df)
    period_sales = sales[(sales["日期_dt"] >= start_date) & (sales["日期_dt"] <= end_date)].copy()
    if period_sales.empty:
        period_sales["进价成本"] = pd.Series(dtype="float64")
        period_sales["总进价成本"] = pd.Series(dtype="float64")
        period_sales["具体毛利"] = pd.Series(dtype="float64")
        return period_sales
    period_sales = period_sales.merge(stock[BI_SKU_KEYS + ["进价成本"]], on=BI_SKU_KEYS, how="left")
    period_sales["进价成本"] = _bi_num(period_sales["进价成本"])
    period_sales["总进价成本"] = period_sales["销售数量"] * period_sales["进价成本"]
    period_sales["具体毛利"] = period_sales["总营业额"] - period_sales["总进价成本"]
    return period_sales


def _period_daily_financials(period_sales, attendance_df, start_date, end_date):
    output_columns = [
        "日期",
        "总营业额",
        "销售数量",
        "具体毛利",
        "总进价成本",
        "人工成本",
        "免税净营业额",
        "代扣GST(9%)",
        "商场抽成(36%)",
        "抽成后金额(未扣抽成GST)",
        "高岛屋抽成GST(9%)",
        "预计银行到账",
        "商场实际回款",
        "毛利润",
        "真实净利润",
    ]

    if period_sales.empty:
        daily_sales = pd.DataFrame(
            columns=[
                "日期_dt",
                "总营业额",
                "销售数量",
                "具体毛利",
                "总进价成本",
            ]
        )
    else:
        daily_sales = period_sales.copy()
        for col in ("总营业额", "销售数量", "具体毛利", "总进价成本"):
            if col not in daily_sales.columns:
                daily_sales[col] = 0.0
            daily_sales[col] = _bi_num(daily_sales[col])
        daily_sales = daily_sales.groupby("日期_dt", as_index=False).agg(
            {
                "总营业额": "sum",
                "销售数量": "sum",
                "具体毛利": "sum",
                "总进价成本": "sum",
            }
        )

    attendance = (
        attendance_df.copy()
        if attendance_df is not None
        else pd.DataFrame()
    )
    if attendance.empty:
        daily_wages = pd.DataFrame(columns=["日期_dt", "人工成本"])
    else:
        if "日期" not in attendance.columns:
            attendance["日期"] = ""
        attendance["日期_dt"] = _bi_dates(attendance, "日期")
        if "核算薪资" not in attendance.columns:
            attendance["核算薪资"] = 0.0
        attendance["核算薪资"] = _bi_num(attendance["核算薪资"])
        attendance = attendance[
            (attendance["日期_dt"] >= start_date)
            & (attendance["日期_dt"] <= end_date)
        ]
        daily_wages = (
            attendance.groupby("日期_dt", as_index=False)["核算薪资"].sum()
            .rename(columns={"核算薪资": "人工成本"})
        )

    daily = pd.merge(daily_sales, daily_wages, on="日期_dt", how="outer")
    if daily.empty:
        return pd.DataFrame(columns=output_columns)

    numeric_columns = [
        "总营业额",
        "销售数量",
        "具体毛利",
        "总进价成本",
        "人工成本",
    ]
    for col in numeric_columns:
        if col not in daily.columns:
            daily[col] = 0.0
        daily[col] = _bi_num(daily[col])

    daily_cash = daily["总营业额"].apply(
        _takashimaya_cash_values
    ).apply(pd.Series)
    for cash_field in (
        "免税净营业额",
        "代扣GST(9%)",
        "商场抽成(36%)",
        "抽成后金额(未扣抽成GST)",
        "高岛屋抽成GST(9%)",
        "预计银行到账",
    ):
        daily[cash_field] = daily_cash[cash_field]
    daily["商场实际回款"] = daily["预计银行到账"]
    daily["毛利润"] = daily["预计银行到账"] - daily["总进价成本"]
    daily["真实净利润"] = daily["毛利润"] - daily["人工成本"]
    daily["日期"] = pd.to_datetime(daily["日期_dt"]).dt.strftime("%Y/%m/%d")
    return daily[output_columns].sort_values("日期").reset_index(drop=True)


def compute_period_operations_dashboard(sales_df, traffic_df, start_date, end_date):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date

    sales = _bi_norm_sales(sales_df)
    period_sales = sales[
        (sales["日期_dt"] >= start_date)
        & (sales["日期_dt"] <= end_date)
    ].copy()
    traffic = _dashboard_traffic(traffic_df)
    period_traffic = traffic[
        (traffic["日期_dt"] >= start_date)
        & (traffic["日期_dt"] <= end_date)
    ]

    total_traffic = (
        float(period_traffic["有效客流"].sum())
        if not period_traffic.empty
        else 0.0
    )
    total_revenue = (
        float(period_sales["总营业额"].sum())
        if not period_sales.empty
        else 0.0
    )
    total_items = (
        float(period_sales["销售数量"].sum())
        if not period_sales.empty
        else 0.0
    )
    if period_sales.empty:
        order_count = 0
        daily = pd.DataFrame(columns=["日期", "总营业额", "销售数量"])
    else:
        valid_orders = period_sales[
            (~period_sales["订单号"].astype(str).str.contains("历史单", na=False))
            & (~period_sales["订单号"].astype(str).str.contains("EXC-", na=False))
        ]
        legacy_orders = period_sales[
            period_sales["订单号"].astype(str).str.contains("历史单", na=False)
        ]
        order_count = int(valid_orders["订单号"].nunique() + len(legacy_orders))
        daily = (
            period_sales.groupby("日期_dt", as_index=False)[
                ["总营业额", "销售数量"]
            ]
            .sum()
            .sort_values("日期_dt")
        )
        daily["日期"] = pd.to_datetime(daily["日期_dt"]).dt.strftime("%Y/%m/%d")
        daily = daily[["日期", "总营业额", "销售数量"]].reset_index(drop=True)

    conversion = (order_count / total_traffic * 100) if total_traffic > 0 else 0.0
    acv = total_revenue / order_count if order_count > 0 else 0.0
    upt = total_items / order_count if order_count > 0 else 0.0
    days = max((end_date - start_date).days + 1, 1)
    summary = {
        "有效客流": int(total_traffic),
        "交易单数": int(order_count),
        "购买转化率%": round(conversion, 2),
        "总营业额": round(total_revenue, 2),
        "平均客单价": round(acv, 2),
        "连带率": round(upt, 2),
        "总售出件数": int(total_items),
        "日均营收": round(total_revenue / days, 2),
    }
    return {"summary": summary, "daily": daily}


def compute_period_dashboard(stock_df, sales_df, attendance_df, traffic_df, start_date, end_date):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    operations = compute_period_operations_dashboard(
        sales_df,
        traffic_df,
        start_date,
        end_date,
    )
    period_sales = _dashboard_sales_with_cost(stock_df, sales_df, start_date, end_date)
    financials = compute_period_financials(stock_df, sales_df, attendance_df, start_date, end_date)
    total_revenue = float(period_sales["总营业额"].sum()) if not period_sales.empty else 0.0
    gross_margin = float(period_sales["具体毛利"].sum()) if not period_sales.empty else 0.0
    avg_margin_rate = (gross_margin / total_revenue * 100) if total_revenue > 0 else 0.0
    financial_daily = _period_daily_financials(
        period_sales,
        attendance_df,
        start_date,
        end_date,
    )
    summary = dict(operations["summary"])
    summary.update({
        "具体毛利": round(gross_margin, 2),
        "平均毛利率%": round(avg_margin_rate, 2),
    })
    summary.update(financials)
    return {"summary": summary, "daily": financial_daily}

def _period_timeline_frame(daily_df, start_date, end_date, label):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    metrics = ["总营业额", "销售数量", "具体毛利", "真实净利润"]
    base = pd.DataFrame({"日期_dt": pd.date_range(start_date, end_date, freq="D")})
    daily = daily_df.copy()
    if daily.empty:
        daily = pd.DataFrame(columns=["日期"] + metrics)
    for col in metrics:
        if col not in daily.columns:
            daily[col] = 0.0
        daily[col] = _bi_num(daily[col])
    if "日期" not in daily.columns:
        daily["日期"] = ""
    daily["日期_dt"] = pd.to_datetime(daily["日期"], errors="coerce")
    daily = daily.dropna(subset=["日期_dt"])
    if not daily.empty:
        daily = daily.groupby("日期_dt", as_index=False)[metrics].sum()
    timeline = base.merge(daily, on="日期_dt", how="left")
    for col in metrics:
        timeline[col] = _bi_num(timeline[col])
        timeline[f"累计{col}"] = timeline[col].cumsum()
    timeline["日期"] = timeline["日期_dt"].dt.strftime("%Y/%m/%d")
    timeline["档期第N天"] = range(1, len(timeline) + 1)
    timeline["档期"] = label
    return timeline[["档期", "档期第N天", "日期"] + metrics + [f"累计{col}" for col in metrics]]

def build_period_timeline_comparison(stock_df, sales_df, attendance_df, traffic_df, period_a, period_b):
    name_a, start_a, end_a = period_a
    name_b, start_b, end_b = period_b
    dashboard_a = compute_period_dashboard(stock_df, sales_df, attendance_df, traffic_df, start_a, end_a)
    dashboard_b = compute_period_dashboard(stock_df, sales_df, attendance_df, traffic_df, start_b, end_b)
    timeline_a = _period_timeline_frame(dashboard_a["daily"], start_a, end_a, f"A {name_a}")
    timeline_b = _period_timeline_frame(dashboard_b["daily"], start_b, end_b, f"B {name_b}")
    return pd.concat([timeline_a, timeline_b], ignore_index=True)

def _period_change_rate(after, before):
    after = float(after)
    before = float(before)
    if before == 0:
        return 0.0 if after == 0 else 100.0
    return (after - before) / abs(before) * 100

def compare_financial_periods(stock_df, sales_df, attendance_df, period_a, period_b):
    name_a, start_a, end_a = period_a
    name_b, start_b, end_b = period_b
    summary_a = compute_period_financials(stock_df, sales_df, attendance_df, start_a, end_a)
    summary_b = compute_period_financials(stock_df, sales_df, attendance_df, start_b, end_b)
    metric_order = [
        "总营业额",
        "免税净营业额",
        "代扣GST(9%)",
        "商场抽成(36%)",
        "抽成后金额(未扣抽成GST)",
        "高岛屋抽成GST(9%)",
        "预计银行到账",
        "总进价成本",
        "人工成本",
        "毛利润",
        "真实净利润",
        "含税净利率%",
    ]
    rows = []
    for metric in metric_order:
        a_val = summary_a.get(metric, 0.0)
        b_val = summary_b.get(metric, 0.0)
        rows.append({
            "指标": metric,
            "档期A": name_a,
            "A值": a_val,
            "档期B": name_b,
            "B值": b_val,
            "变化": round(b_val - a_val, 2),
            "变化率%": round(_period_change_rate(b_val, a_val), 2),
        })
    return pd.DataFrame(rows)

COMMISSION_TIERS = [
    (15000, 0.004),
    (20000, 0.006),
    (30000, 0.008),
    (50000, 0.012),
    (65000, 0.015),
    (80000, 0.018),
    (100000, 0.022),
    (120000, 0.025),
]
COMMISSION_PROFIT_CAP_RATE = 0.20
DEFAULT_MANAGER_CASHIERS = {"店长", "店长/历史", "老板", "admin", "Admin", "Manager", "Unknown"}

def _commission_num(value, default=0.0):
    converted = pd.to_numeric(value, errors="coerce")
    if isinstance(converted, pd.Series):
        return converted.fillna(default)
    return default if pd.isna(converted) else converted

def _commission_dates(df, col):
    if df.empty or col not in df.columns:
        return pd.Series(pd.NaT, index=df.index)
    return pd.to_datetime(df[col], errors="coerce").dt.date

def _commission_norm_sales(sales_df):
    sales = sales_df.copy()
    if sales.empty:
        return pd.DataFrame(columns=["订单号", "日期_dt", "收银员", "商品名称", "颜色", "销售数量", "总营业额"])
    for col in ["订单号", "收银员", "商品名称", "颜色"]:
        if col not in sales.columns:
            sales[col] = ""
        sales[col] = sales[col].fillna("").astype(str).str.strip()
    if "日期" not in sales.columns:
        sales["日期"] = ""
    sales["日期_dt"] = _commission_dates(sales, "日期")
    for col in ["销售数量", "总营业额"]:
        if col not in sales.columns:
            sales[col] = 0
        sales[col] = _commission_num(sales[col])
    return sales

def _commission_rate_for_gross(gross):
    gross = float(gross or 0)
    rate = 0.0
    for threshold, tier_rate in COMMISSION_TIERS:
        if gross >= threshold:
            rate = tier_rate
    return rate

def _commission_annualized_gross(gross, start_date, end_date):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    days = max((end_date - start_date).days + 1, 1)
    return float(gross or 0.0) / days * 30

def _commission_period_financials(stock_df, sales_df, attendance_df, start_date, end_date):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date

    sales = _commission_norm_sales(sales_df)
    period_sales = sales[(sales["日期_dt"] >= start_date) & (sales["日期_dt"] <= end_date)].copy()
    cogs = 0.0
    if not period_sales.empty and stock_df is not None and not stock_df.empty:
        stock = stock_df.copy()
        for col in ["商品名称", "颜色"]:
            if col not in stock.columns:
                stock[col] = ""
            stock[col] = stock[col].fillna("").astype(str).str.strip()
        if "进价成本" not in stock.columns:
            stock["进价成本"] = 0
        stock["进价成本"] = _commission_num(stock["进价成本"])
        period_sales = period_sales.merge(
            stock[["商品名称", "颜色", "进价成本"]].drop_duplicates(["商品名称", "颜色"], keep="last"),
            on=["商品名称", "颜色"],
            how="left",
        )
        period_sales["进价成本"] = _commission_num(period_sales["进价成本"])
        cogs = float((period_sales["销售数量"] * period_sales["进价成本"]).sum())

    wage_total = 0.0
    attendance = attendance_df.copy() if attendance_df is not None else pd.DataFrame()
    if not attendance.empty:
        if "日期" not in attendance.columns:
            attendance["日期"] = ""
        attendance["日期_dt"] = _commission_dates(attendance, "日期")
        if "核算薪资" not in attendance.columns:
            attendance["核算薪资"] = 0
        attendance["核算薪资"] = _commission_num(attendance["核算薪资"])
        period_att = attendance[(attendance["日期_dt"] >= start_date) & (attendance["日期_dt"] <= end_date)]
        wage_total = float(period_att["核算薪资"].sum()) if not period_att.empty else 0.0

    gross = float(period_sales["总营业额"].sum()) if not period_sales.empty else 0.0
    settlement = _takashimaya_cash_values(gross)["预计银行到账"]
    return {
        "总营业额": round(gross, 2),
        "总进价成本": round(cogs, 2),
        "人工成本": round(wage_total, 2),
        "真实净利润": round(settlement - cogs - wage_total, 2),
    }

def compute_monthly_commission(
    sales_df,
    attendance_df,
    staff_purchase_df,
    stock_df,
    start_date,
    end_date,
    manager_cashiers=None,
    pre_commission_net_profit=None,
    profit_cap_rate=COMMISSION_PROFIT_CAP_RATE,
    tier_basis_gross=None,
):
    start_date = pd.to_datetime(start_date).date()
    end_date = pd.to_datetime(end_date).date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    manager_cashiers = set(manager_cashiers or DEFAULT_MANAGER_CASHIERS)

    sales = _commission_norm_sales(sales_df)
    period_sales = sales[(sales["日期_dt"] >= start_date) & (sales["日期_dt"] <= end_date)].copy()
    retail_sales = period_sales[~period_sales["订单号"].astype(str).str.startswith("EXC-")].copy() if not period_sales.empty else period_sales

    monthly_gross = float(retail_sales["总营业额"].sum()) if not retail_sales.empty else 0.0
    manager_sales = retail_sales[retail_sales["收银员"].isin(manager_cashiers)].copy()
    employee_sales = retail_sales[~retail_sales["收银员"].isin(manager_cashiers)].copy()
    manager_sales_total = float(manager_sales["总营业额"].sum()) if not manager_sales.empty else 0.0
    employee_sales_total = float(employee_sales["总营业额"].sum()) if not employee_sales.empty else 0.0

    tier_basis_gross = monthly_gross if tier_basis_gross is None else float(tier_basis_gross or 0.0)
    tier_rate = _commission_rate_for_gross(tier_basis_gross)
    theoretical_pool = monthly_gross * tier_rate
    if pre_commission_net_profit is None:
        pre_commission_net_profit = _commission_period_financials(stock_df, sales_df, attendance_df, start_date, end_date)["真实净利润"]
    profit_cap = max(0.0, float(pre_commission_net_profit or 0.0) * float(profit_cap_rate or 0.0))
    final_pool = min(theoretical_pool, profit_cap) if profit_cap_rate is not None else theoretical_pool

    sales_by_staff = pd.DataFrame(columns=["员工姓名", "个人销售额"])
    if not employee_sales.empty:
        sales_by_staff = employee_sales.groupby("收银员", as_index=False)["总营业额"].sum()
        sales_by_staff = sales_by_staff.rename(columns={"收银员": "员工姓名", "总营业额": "个人销售额"})

    wage_by_staff = pd.DataFrame(columns=["员工姓名", "工作时长", "基础工资"])
    attendance = attendance_df.copy() if attendance_df is not None else pd.DataFrame()
    if not attendance.empty:
        if "日期" not in attendance.columns:
            attendance["日期"] = ""
        attendance["日期_dt"] = _commission_dates(attendance, "日期")
        if "员工姓名" not in attendance.columns:
            attendance["员工姓名"] = ""
        attendance["员工姓名"] = attendance["员工姓名"].fillna("").astype(str).str.strip()
        for col in ["工作时长", "核算薪资"]:
            if col not in attendance.columns:
                attendance[col] = 0
            attendance[col] = _commission_num(attendance[col])
        period_att = attendance[(attendance["日期_dt"] >= start_date) & (attendance["日期_dt"] <= end_date)]
        if not period_att.empty:
            wage_by_staff = period_att.groupby("员工姓名", as_index=False).agg({"工作时长": "sum", "核算薪资": "sum"})
            wage_by_staff = wage_by_staff.rename(columns={"核算薪资": "基础工资"})

    deduct_by_staff = pd.DataFrame(columns=["员工姓名", "内购扣款"])
    purchases = staff_purchase_df.copy() if staff_purchase_df is not None else pd.DataFrame()
    if not purchases.empty:
        if "日期" not in purchases.columns:
            purchases["日期"] = ""
        purchases["日期_dt"] = _commission_dates(purchases, "日期")
        if "员工姓名" not in purchases.columns:
            purchases["员工姓名"] = ""
        purchases["员工姓名"] = purchases["员工姓名"].fillna("").astype(str).str.strip()
        if "扣款金额" not in purchases.columns:
            purchases["扣款金额"] = 0
        purchases["扣款金额"] = _commission_num(purchases["扣款金额"])
        period_purchases = purchases[(purchases["日期_dt"] >= start_date) & (purchases["日期_dt"] <= end_date)]
        if not period_purchases.empty:
            deduct_by_staff = period_purchases.groupby("员工姓名", as_index=False)["扣款金额"].sum()
            deduct_by_staff = deduct_by_staff.rename(columns={"扣款金额": "内购扣款"})

    employees = pd.merge(wage_by_staff, sales_by_staff, on="员工姓名", how="outer")
    employees = pd.merge(employees, deduct_by_staff, on="员工姓名", how="outer")
    if employees.empty:
        employees = pd.DataFrame(columns=["员工姓名", "工作时长", "基础工资", "个人销售额", "销售贡献占比", "Commission", "内购扣款", "最终应发"])
    else:
        employees["员工姓名"] = employees["员工姓名"].fillna("").astype(str).str.strip()
        for col in ["工作时长", "基础工资", "个人销售额", "内购扣款"]:
            if col not in employees.columns:
                employees[col] = 0.0
            employees[col] = pd.to_numeric(employees[col], errors="coerce").fillna(0.0)
        employees["销售贡献占比"] = employees["个人销售额"] / employee_sales_total if employee_sales_total > 0 else 0.0
        employees["Commission"] = employees["销售贡献占比"] * final_pool
        employees["最终应发"] = employees["基础工资"] + employees["Commission"] - employees["内购扣款"]
        for col in ["工作时长", "基础工资", "个人销售额", "销售贡献占比", "Commission", "内购扣款", "最终应发"]:
            employees[col] = pd.to_numeric(employees[col], errors="coerce").fillna(0.0).round(4)
        employees = employees[["员工姓名", "工作时长", "基础工资", "个人销售额", "销售贡献占比", "Commission", "内购扣款", "最终应发"]].sort_values(
            ["Commission", "个人销售额", "员工姓名"], ascending=[False, False, True]
        )

    summary = {
        "月总营业额": round(monthly_gross, 2),
        "老板/店长销售额": round(manager_sales_total, 2),
        "员工可分配销售额": round(employee_sales_total, 2),
        "月化档位营业额": round(tier_basis_gross, 2),
        "当前档位比例": round(tier_rate, 4),
        "理论提成池": round(theoretical_pool, 2),
        "扣提成前真实净利润": round(float(pre_commission_net_profit or 0.0), 2),
        "利润保护上限": round(profit_cap, 2),
        "最终提成池": round(final_pool, 2),
        "提成后真实净利润": round(float(pre_commission_net_profit or 0.0) - final_pool, 2),
    }
    return {"summary": summary, "employees": employees.reset_index(drop=True)}

def get_employee_commission_view(commission_result, staff_name):
    staff_name = str(staff_name).strip()
    summary = commission_result.get("summary", {}) if isinstance(commission_result, dict) else {}
    employees = commission_result.get("employees", pd.DataFrame()) if isinstance(commission_result, dict) else pd.DataFrame()
    if employees.empty:
        employee = pd.DataFrame(columns=["员工姓名", "工作时长", "基础工资", "个人销售额", "销售贡献占比", "Commission", "内购扣款", "最终应发"])
    else:
        employee = employees[employees["员工姓名"].astype(str).str.strip() == staff_name].copy()
        employee = employee[["员工姓名", "工作时长", "基础工资", "个人销售额", "销售贡献占比", "Commission", "内购扣款", "最终应发"]]
    return {
        "summary": {
            "当前档位比例": summary.get("当前档位比例", 0.0),
            "最终提成池": summary.get("最终提成池", 0.0),
        },
        "employee": employee.reset_index(drop=True),
    }

# --- 1. 配置与云端数据库初始化 ---
st.set_page_config(page_title="Taka 零售终极管理系统", layout="wide")

erp_workbook = None
manager_identity = None
try:
    config = st.secrets.get("erp_supabase", {})
    if config.get("maintenance", False):
        st.info("系统正在做数据迁移，暂时无法录单或修改库存。请稍后刷新。")
        st.stop()
    if config.get("active", False):
        previous_config = st.secrets.get("supabase", {})
        project_url = config.get("url") or previous_config.get("url", "")
        publishable_key = config.get("publishable_key")
        if not publishable_key and previous_config.get("url", "").rstrip("/") == project_url.rstrip("/"):
            publishable_key = previous_config.get("publishable_key", "")
        manager_identity = ManagerIdentity(publishable_key or "")
        erp_workbook = ErpWorkbook(SupabaseApi(project_url, config["secret_key"]))
        erp_workbook.prefetch(["Employee", "System_Settings"])
        if len(config.get("session_signing_key", "")) < 32:
            raise WorkbookUnavailable("缺少正式版登录配置。")
        sh = erp_workbook
    else:
        key_dict = json.loads(st.secrets["google_key"])
        gc = gspread.service_account_from_dict(key_dict)
        sh = gc.open_by_url(st.secrets["sheet_url"])
except Exception:
    st.error("🔴 数据库连接失败。请联系管理员检查配置。 Database connection failed.")
    st.stop()


@contextmanager
def atomic_erp_write():
    if erp_workbook is None:
        yield
        return
    try:
        with erp_workbook.atomic():
            yield
    except (WriteConflict, WorkbookUnavailable) as error:
        st.error(str(error))
        st.stop()

# ================= 🚀 国际化 (i18n) 双语翻译引擎 =================
if "lang" not in st.session_state:
    st.session_state.lang = "cn"

def t(cn_text, en_text):
    return cn_text if st.session_state.lang == "cn" else en_text

col_map = {
    '商品名称': 'Product', '颜色': 'Variant', '进价成本': 'Cost', '人民币进价': 'Purchase Cost CNY', '售卖价格': 'Price',
    '应收到数量': 'Expected', '展示数量': 'Display', '货柜数量': 'Cabinet', '储物间数量': 'Storage', 
    '坏货数量': 'Damaged', '已售出数量': 'Total Sold', '总库存': 'Total Stock', '期间售出': 'Period Sales',
    '订单号': 'Order ID', '日期': 'Date', '收银员': 'Cashier', '销售数量': 'Qty', '成交单价': 'Unit Price', 
    '总营业额': 'Total Amount', '小计': 'Subtotal', '有效客流': 'Traffic',
    '员工姓名': 'Staff Name', '职位': 'Role', '时薪': 'Hourly Wage', '状态': 'Status',
    '创建日期': 'Create Date', '客户名称': 'Client', '采购数量': 'Purchase Qty', 'B2B单价': 'B2B Price',
    '总计应收': 'Total Recv.', '已收定金': 'Deposit', '待收尾款': 'Balance', '约定交期': 'Deadline', '订单状态': 'Order Status', '备注': 'Notes',
    '记录日期': 'Log Date', '操作类型': 'Operation', '变动数量': 'Change Qty', '库位详情': 'Location Det.',
    '开始时间': 'Start Time', '结束时间': 'End Time', '工作时长': 'Hours', '核算薪资': 'Est. Wage',
    '内购单号': 'Staff Purchase ID', '购买数量': 'Purchase Qty', '内购单价': 'Staff Price',
    '扣款金额': 'Deduction Amount', '成本合计': 'Cost Total', '记录人': 'Recorded By', '是否扣库存': 'Deduct Stock'
}

val_map_cn_to_en = {
    "黑": "Black", "金缮": "Kintsugi", "墨金": "Ink Gold", "银霜": "Silver", "黑玉": "Black Jade",
    "陨星黑": "Meteorite Black", "陨星": "Meteorite", "天蓝": "Sky Blue", 
    "金色": "Gold", "蓝色": "Blue", "灰色": "Grey", "银色": "Silver", "黑色": "Black", "默认": "Default", "多件混装": "Mixed Combo",
    "粉色": "Pink", "绿色": "Green", "紫色": "Purple", "枫叶红": "Maple Red",
    "口红杯": "Lipstick Cup", "咖啡吸管杯 480ml": "Coffee Cup With Straw 480 ML", "臻享 焖茶壶": "Brew Bottle", "冲锋壶680ML": "Canteen Bottle 680ML",
    "焖茶杯": "Brew Bottle", "纯钛酒壶": "Pure Ti Wine Flask", "直滤杯": "Flat Bottom", "冲锋壶": "Canteen",
    "咖啡杯": "Coffee Cup With Straw", "口袋杯": "Pocket Cup", "筷子": "Chopstick", "保温壶": "Thermal Flask",
    "托盘": "Tray", "盘子": "Plate", "叶碟": "Leaf Plate", "随心杯": "Easy Cup", "主人杯": "Host Cup",
    "迷你杯": "Mini Cup", "钛艺T杯": "Ti Artisan Bottle", "圆融杯": "Round cup",
    "钛杯": "Titanium Cup", "常规水杯": "Standard Cup", "低价配件": "Accessories", "T杯": "T-Cup", "钛碗": "Titanium Bowl",
    "在职": "Active", "离职": "Resigned", "店长": "Manager", "全职店员": "Full-time", "兼职店员": "Part-time", "实习生": "Intern", "合作厂商": "Supplier", "其他": "Other",
    "意向/沟通中": "In Communication", "已付定金/备货中": "Deposit Paid", "已发货/待结尾款": "Shipped/Pending", "✅ 订单已完成": "✅ Completed",
    "入库": "Inbound", "调拨": "Transfer", "盘盈": "Surplus (+)", "盘亏": "Shortage (-)", "初始建档": "Initial Setup"
}
val_map_en_to_cn = {v: k for k, v in val_map_cn_to_en.items()}

def t_val(val, to_lang):
    if pd.isna(val): return ""
    val_str = str(val).strip()
    if to_lang == 'en': return val_map_cn_to_en.get(val_str, val_str)
    else: return val_map_en_to_cn.get(val_str, val_str)

def translate_series(series):
    if st.session_state.lang == 'en':
        return series.fillna('').astype(str).map(lambda x: val_map_cn_to_en.get(x.strip(), x.strip()))
    return series.fillna('').astype(str)

# ---------- 稳定性工具函数：避免 Google Sheet 空值/非法数字导致 ValueError ----------
def to_int(value, default=0):
    v = pd.to_numeric(value, errors='coerce')
    return int(v) if pd.notna(v) else default

def to_float(value, default=0.0):
    v = pd.to_numeric(value, errors='coerce')
    return float(v) if pd.notna(v) else default

def recalc_total_stock(df, idx):
    return sum(to_int(df.at[idx, col]) for col in ['展示数量', '货柜数量', '储物间数量'])

# POS 出库策略：用【总库存】判断是否可卖，但实际扣减仍从具体库位扣，避免库位出现负数。
def deduct_pos_stock_from_locations(df, idx, qty, priority=None):
    if priority is None:
        priority = ['货柜数量', '展示数量', '储物间数量']
    remaining = int(qty)
    for col in priority:
        available = to_int(df.at[idx, col])
        if available <= 0:
            continue
        take = min(available, remaining)
        df.at[idx, col] = available - take
        remaining -= take
        if remaining <= 0:
            break
    df.at[idx, '总库存'] = recalc_total_stock(df, idx)
    return remaining == 0

def split_sku_label(label):
    label = str(label)
    if " (" not in label:
        return label.strip(), ""
    name, color = label.rsplit(" (", 1)
    return name.strip(), color.replace(")", "").strip()

# 日期区间默认值：从今天到今天。
# 之前这里固定为 2026/03/26，导致每次打开毛利/考勤/净利润等区间都要从 3 月手动调到当天。
def date_range_picker(label_cn, label_en, key, default_start=None, default_end=None):
    today = datetime.now().date()
    start_default = default_start if default_start is not None else today
    end_default = default_end if default_end is not None else today
    selected = st.date_input(
        t(label_cn, label_en),
        value=(start_default, end_default),
        key=key
    )
    if isinstance(selected, (list, tuple)):
        if len(selected) >= 2:
            start_date, end_date = selected[0], selected[1]
        elif len(selected) == 1:
            start_date = end_date = selected[0]
        else:
            start_date, end_date = start_default, end_default
    else:
        start_date = end_date = selected
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    st.caption(t(f"当前查询日期：{start_date} 至 {end_date}", f"Current range: {start_date} to {end_date}"))
    return start_date, end_date

def filter_by_date_range(df, date_col, start_date, end_date):
    if df.empty or date_col not in df.columns:
        return df.copy()
    out = df.copy()
    out['_date_filter_dt'] = pd.to_datetime(out[date_col], errors='coerce').dt.date
    out = out.dropna(subset=['_date_filter_dt'])
    out = out[(out['_date_filter_dt'] >= start_date) & (out['_date_filter_dt'] <= end_date)]
    return out.drop(columns=['_date_filter_dt'])

def sort_sales_latest_first(df):
    """让最新 POS 流水显示在最上面。append_rows 会把新数据写到 Sheet 底部，
    如果界面不排序，用户会误以为销售记录没有更新。"""
    if df.empty:
        return df.copy()
    out = df.copy()
    order_str = out['订单号'].fillna('').astype(str) if '订单号' in out.columns else pd.Series('', index=out.index)
    # 支持 ORD-20260520-133803 和 ORD-20260520-133803-123456 两种格式。
    extracted = order_str.str.extract(r'(\d{8}-\d{6})', expand=False)
    out['_order_sort_dt'] = pd.to_datetime(extracted, format='%Y%m%d-%H%M%S', errors='coerce')
    out['_date_sort_dt'] = pd.to_datetime(out['日期'], errors='coerce') if '日期' in out.columns else pd.NaT
    out['_orig_sort_pos'] = range(len(out))
    out = out.sort_values(
        by=['_order_sort_dt', '_date_sort_dt', '_orig_sort_pos'],
        ascending=[False, False, False],
        na_position='last'
    )
    return out.drop(columns=['_order_sort_dt', '_date_sort_dt', '_orig_sort_pos'], errors='ignore')

def append_rows_data(sheet_name, rows, columns, value_input_option="USER_ENTERED"):
    if not rows:
        return
    _assert_legacy_sheet_write_allowed(sheet_name)
    try:
        worksheet = get_worksheet_cached(sheet_name)
    except WorksheetNotFound:
        worksheet = sh.add_worksheet(title=sheet_name, rows="1000", cols=str(max(20, len(columns) + 5)))
        worksheet.update(values=[columns], range_name='A1')

    safe_rows = [["" if pd.isna(v) else str(v) for v in row] for row in rows]
    last_error = None
    for attempt in range(3):
        try:
            worksheet.append_rows(safe_rows, value_input_option=value_input_option)
            # 写入成功后必须清掉全局 cache。否则刷新页面后新 session 的 sheet_versions 会回到 0，
            # 可能命中旧的 load_raw_data(sheet_name, 0) 缓存，导致新销售/SKU/补货看起来消失。
            st.session_state.sheet_versions[sheet_name] = st.session_state.sheet_versions.get(sheet_name, 0) + 1
            invalidate_data_cache(sheet_name)
            return
        except APIError as e:
            last_error = e
            msg = str(e)
            if ('429' in msg or 'Quota exceeded' in msg) and attempt < 2:
                pytime.sleep(2 + attempt * 3)
                continue
            st.error(f"🔴 追加写入 {sheet_name} 失败。Google Sheets 额度可能暂时超限，请等 30-60 秒再试。Error: {e}")
            st.stop()
        except Exception as e:
            last_error = e
            st.error(f"🔴 追加写入 {sheet_name} 失败。请检查网络/Google Sheet权限后重试。Error: {e}")
            st.stop()
    st.error(f"🔴 追加写入 {sheet_name} 失败。Error: {last_error}")
    st.stop()

# ================= 🚀 数据定义与初始化 =================
DEFAULT_CATEGORY_SYSTEM = "titanium"
SYSTEM_PERMISSION_COL = "可进入系统"
CATEGORY_SYSTEMS = {
    "titanium": {
        "label": "钛杯系统",
        "stock": "Stock",
        "sales": "Sales",
        "restock": "Restock_Log",
        "traffic": "Traffic_Log",
        "campaign": "Campaigns",
        "b2b": "B2B_Orders",
        "feedback": "Feedback",
        "staff_purchase": "Staff_Purchases",
        "inventory_snapshot": "Inventory_Snapshots",
    },
    "silk": {
        "label": "丝绸系统",
        "stock": "Silk_Stock",
        "sales": "Silk_Sales",
        "restock": "Silk_Restock_Log",
        "traffic": "Silk_Traffic_Log",
        "campaign": "Silk_Campaigns",
        "b2b": "Silk_B2B_Orders",
        "feedback": "Silk_Feedback",
        "staff_purchase": "Silk_Staff_Purchases",
        "inventory_snapshot": "Silk_Inventory_Snapshots",
    },
    "titanium_new": {
        "label": "钛杯新品牌",
        "stock": "NewTi_Stock",
        "sales": "NewTi_Sales",
        "restock": "NewTi_Restock_Log",
        "traffic": "NewTi_Traffic_Log",
        "campaign": "NewTi_Campaigns",
        "b2b": "NewTi_B2B_Orders",
        "feedback": "NewTi_Feedback",
        "staff_purchase": "NewTi_Staff_Purchases",
        "inventory_snapshot": "NewTi_Inventory_Snapshots",
    },
    "ceramic": {
        "label": "景德镇瓷器",
        "stock": "Ceramic_Stock",
        "sales": "Ceramic_Sales",
        "restock": "Ceramic_Restock_Log",
        "traffic": "Ceramic_Traffic_Log",
        "campaign": "Ceramic_Campaigns",
        "b2b": "Ceramic_B2B_Orders",
        "feedback": "Ceramic_Feedback",
        "staff_purchase": "Ceramic_Staff_Purchases",
        "inventory_snapshot": "Ceramic_Inventory_Snapshots",
    },
}
CATEGORY_SCOPED_SESSION_KEYS = ["pos_cart", "last_order_id", "lazada_cart"]
SYSTEM_SETTINGS_SHEET = "System_Settings"
SYSTEM_SETTINGS_COLS = ["系统键", "状态", "更新时间"]

def system_operating_state(settings, system_key):
    rows = settings.to_dict('records') if hasattr(settings, 'to_dict') else settings
    for row in rows or []:
        if str(row.get('系统键', '')).strip() == system_key:
            return '暂停' if str(row.get('状态', '')).strip() == '暂停' else '运营中'
    return '运营中'

def filter_operating_systems(system_keys, settings):
    return [key for key in system_keys if key in CATEGORY_SYSTEMS
            and system_operating_state(settings, key) == '运营中']

def legacy_write_allowed(sheet_name, settings):
    legacy_sheets = set(resolve_system_sheets('titanium').values())
    return sheet_name not in legacy_sheets or system_operating_state(settings, 'titanium') == '运营中'

def get_category_system_config(system_key):
    system_key = str(system_key or DEFAULT_CATEGORY_SYSTEM).strip()
    return CATEGORY_SYSTEMS.get(system_key, CATEGORY_SYSTEMS[DEFAULT_CATEGORY_SYSTEM])

def resolve_system_sheets(system_key):
    config = get_category_system_config(system_key)
    return {k: config[k] for k in ["stock", "sales", "restock", "traffic", "campaign", "b2b", "feedback", "staff_purchase", "inventory_snapshot"]}

def parse_allowed_systems(value):
    raw = "" if value is None else str(value)
    normalized = raw.replace("，", ",")
    labels = {cfg["label"]: key for key, cfg in CATEGORY_SYSTEMS.items()}
    allowed = []
    for part in normalized.split(","):
        token = part.strip()
        if not token:
            continue
        key = labels.get(token, token)
        if key in CATEGORY_SYSTEMS and key not in allowed:
            allowed.append(key)
    if not allowed:
        allowed = [DEFAULT_CATEGORY_SYSTEM]
    return [key for key in CATEGORY_SYSTEMS if key in allowed]

def get_active_system_from_state(state):
    selected = state.get("current_category_system", DEFAULT_CATEGORY_SYSTEM)
    return selected if selected in CATEGORY_SYSTEMS else DEFAULT_CATEGORY_SYSTEM

def choose_employee_default_system(allowed_systems):
    allowed = [s for s in allowed_systems if s in CATEGORY_SYSTEMS]
    if len(allowed) == 1:
        return allowed[0]
    return None

def update_category_system_state(state, system_key):
    selected = system_key if system_key in CATEGORY_SYSTEMS else DEFAULT_CATEGORY_SYSTEM
    current = state.get("current_category_system", DEFAULT_CATEGORY_SYSTEM)
    if current == selected:
        state["current_category_system"] = selected
        return False

    for key in CATEGORY_SCOPED_SESSION_KEYS:
        state.pop(key, None)
    state["current_category_system"] = selected
    return True

def employee_has_system_access(permission_value, system_key):
    return system_key in parse_allowed_systems(permission_value)

def grant_new_titanium_permission(permission_value):
    allowed = parse_allowed_systems(permission_value)
    if 'titanium_new' not in allowed:
        allowed.append('titanium_new')
    return ', '.join(CATEGORY_SYSTEMS[key]['label'] for key in allowed)

ACTIVE_CATEGORY_SYSTEM = get_active_system_from_state(st.session_state)
ACTIVE_SYSTEM_CONFIG = get_category_system_config(ACTIVE_CATEGORY_SYSTEM)
ACTIVE_SYSTEM_SHEETS = resolve_system_sheets(ACTIVE_CATEGORY_SYSTEM)

STOCK_SHEET = ACTIVE_SYSTEM_SHEETS["stock"]
SALES_SHEET = ACTIVE_SYSTEM_SHEETS["sales"]
EMP_SHEET = "Employee"
ATT_SHEET = "Attendance"
B2B_SHEET = ACTIVE_SYSTEM_SHEETS["b2b"]
FEEDBACK_SHEET = ACTIVE_SYSTEM_SHEETS["feedback"]
RESTOCK_SHEET = ACTIVE_SYSTEM_SHEETS["restock"]
TRAFFIC_SHEET = ACTIVE_SYSTEM_SHEETS["traffic"]
CAMP_SHEET = ACTIVE_SYSTEM_SHEETS["campaign"]
STAFF_PURCHASE_SHEET = ACTIVE_SYSTEM_SHEETS["staff_purchase"]
INVENTORY_SNAPSHOT_SHEET = ACTIVE_SYSTEM_SHEETS["inventory_snapshot"]
DAILY_CLOSE_SHEET = "Daily_Close_Reports"

STOCK_COLS = ['商品名称', '颜色', '进价成本', '人民币进价', '售卖价格', '应收到数量', '展示数量', '货柜数量', '储物间数量', '坏货数量', '已售出数量', '总库存']
SALES_COLS = ['订单号', '日期', '收银员', '商品名称', '颜色', '销售数量', '成交单价', '总营业额']
EMP_COLS = ['员工姓名', '职位', '时薪', '联系方式', '入职日期', '登录密码', '状态', SYSTEM_PERMISSION_COL]
ATT_SCOPE_COL = '归属系统'
ATT_SCOPES = ['钛杯系统', '丝绸系统', '钛杯新品牌', '景德镇瓷器', '共用']
ATT_COLS = ['员工姓名', '日期', '开始时间', '结束时间', '工作时长', '核算薪资', ATT_SCOPE_COL]
B2B_COLS = ['创建日期', '客户名称', '商品名称', '颜色', '采购数量', 'B2B单价', '总计应收', '货物成本', '物流成本', '关税', '已收定金', '待收尾款', '约定交期', '订单状态', '备注']
FEEDBACK_COLS = ['反馈日期', '商品名称', '客户画像', '反馈类型', '详细原话', '跟进状态']
RESTOCK_COLS = ['记录日期', '操作类型', '商品名称', '颜色', '变动数量', '库位详情', '单件成本', '备注']
TRAFFIC_COLS = ['日期', '有效客流']
CAMP_COLS = ['档期名称', '开始日期', '结束日期']
STAFF_PURCHASE_COLS = ['内购单号', '日期', '员工姓名', '商品名称', '颜色', '购买数量', '内购单价', '扣款金额', '成本合计', '记录人', '是否扣库存', '备注']
INVENTORY_SNAPSHOT_COLS = ['档期键', '档期名称', '开始日期', '结束日期', '快照日期', '商品名称', '颜色', '开档库存', '记录人', '备注']
LAZADA_SHEET = "Lazada_Sales"
LAZADA_COLS = [
    'Lazada订单号', '日期', '商品名称', '颜色', '销售数量',
    '成交单价', '商品营业额', '录入方式', '备注',
]
LAZADA_IMPORT_COLUMNS = [
    'Lazada订单号', '日期', '商品名称', '颜色', '销售数量',
    '成交单价', '商品营业额', '备注',
]
PRODUCT_CATEGORY_SHEET = "Product_Category_Map"
MARKET_INSIGHT_SHEET = "Market_Insight_Snapshots"
EXPENSE_SHEET = "Operating_Expenses"
EXPENSE_COLS = [
    "记录ID", "日期", "归属系统", "类别", "项目", "原币金额", "币种",
    "换算汇率", "新币金额", "备注", "状态", "记录人", "更新时间",
]
EXPENSE_SCOPES = ["钛杯系统", "丝绸系统", "钛杯新品牌", "景德镇瓷器", "共同支出"]
EXPENSE_DEFAULT_CATEGORIES = ["物流运输", "场地与租赁", "营销推广", "包装耗材", "设备与工具", "行政杂费", "其他"]
OTHER_INCOME_SHEET = "Other_Income"
OTHER_INCOME_COLS = [
    "记录ID", "日期", "归属系统", "类别", "项目", "原币金额", "币种",
    "换算汇率", "新币金额", "备注", "状态", "记录人", "更新时间",
]
MARKET_INSIGHT_COLS = [
    "来源档期指纹", "公开档期名称", "品类", "偏好占比%",
    "偏好等级", "排名", "发布状态", "发布时间", "发布人",
]
PRODUCT_CATEGORIES = [
    "日常杯具类", "茶具类", "礼品礼盒类", "咖啡杯类", "餐具类",
    "钛艺类", "壶具类", "酒具类", "配件类", "其他/待分类",
]
PRODUCT_BRANDS = ["太可", "小黑杯"]
CONFIRMED_GIFT_PRODUCTS = {
    "观锦 Pro", "迷梦鸢尾礼盒Pro", "观茗Pro", "悦见礼盒", "Leuch1917联名礼盒",
}
CONFIRMED_CATEGORY_OVERRIDES = {
    "纯钛玲珑杯 50mL": "茶具类",
    "纯钛壶": "茶具类",
    "纯钛马克杯": "日常杯具类",
    "筷子套装6pc": "餐具类",
}
PRODUCT_CATEGORY_COLS = [
    "品类系统", "商品名称", "确认品类", "系统建议品类", "分类状态",
    "最后确认人", "最后确认时间", "备注",
]
CATEGORY_SALES_COLS = [
    "日期", "渠道", "订单号", "商品名称", "颜色", "销售数量", "商品营业额",
]
DAILY_CLOSE_COLS = [
    '报告日期',
    '品类系统',
    '库存状态',
    '特殊事项状态',
    '异常说明',
    '客户反馈',
    '明日交接事项',
    '最后提交人',
    '最后提交时间',
]

all_sheets = [STOCK_SHEET, SALES_SHEET, EMP_SHEET, ATT_SHEET, B2B_SHEET, FEEDBACK_SHEET, RESTOCK_SHEET, TRAFFIC_SHEET, CAMP_SHEET, STAFF_PURCHASE_SHEET, INVENTORY_SNAPSHOT_SHEET, LAZADA_SHEET, PRODUCT_CATEGORY_SHEET, MARKET_INSIGHT_SHEET, SYSTEM_SETTINGS_SHEET]


def _normalize_expense_rows(frame):
    result = frame.copy()
    for column in EXPENSE_COLS:
        if column not in result.columns:
            result[column] = ""
    result = result[EXPENSE_COLS].copy()
    for column in ["原币金额", "换算汇率", "新币金额"]:
        result[column] = pd.to_numeric(result[column], errors="coerce").fillna(0.0)
    result["状态"] = result["状态"].fillna("").astype(str).str.strip()
    result.loc[result["状态"].eq(""), "状态"] = "有效"
    result["日期"] = pd.to_datetime(result["日期"], errors="coerce", format="mixed")
    return result


def _upsert_expense_row(frame, row):
    result = frame.copy()
    for column in EXPENSE_COLS:
        if column not in result.columns:
            result[column] = ""
    result = result[EXPENSE_COLS].copy()
    record_id = str(row.get("记录ID", "")).strip()
    if not record_id:
        raise ValueError("支出记录缺少 ID")
    matching = result["记录ID"].astype(str).eq(record_id)
    if matching.sum() > 1:
        raise ValueError("支出记录 ID 重复，请先核对后台数据")
    values = [row.get(column, "") for column in EXPENSE_COLS]
    if matching.any():
        result.loc[matching, EXPENSE_COLS] = values
    else:
        result.loc[len(result)] = values
    return result


def _expense_category_summary(frame):
    valid = _normalize_expense_rows(frame)
    valid = valid.loc[valid["状态"].eq("有效")]
    return (
        valid.groupby(["类别", "归属系统"], as_index=False)["新币金额"]
        .sum()
        .sort_values("新币金额", ascending=False)
        .reset_index(drop=True)
    )


def _expense_income_summary(titanium_sales, silk_sales, lazada_sales, start_date, end_date, scope="全部",
                            new_titanium_sales=None, ceramic_sales=None):
    def channel_total(frame, amount_column, order_column):
        if frame is None or frame.empty or "日期" not in frame.columns or amount_column not in frame.columns:
            return 0.0
        dates = pd.to_datetime(frame["日期"], errors="coerce", format="mixed").dt.date
        amounts = pd.to_numeric(frame[amount_column], errors="coerce").fillna(0.0)
        included = dates.between(start_date, end_date)
        if order_column in frame.columns:
            order_ids = frame[order_column].fillna("").astype(str).str.upper().str.strip()
            included &= ~order_ids.str.startswith(("EXC-", "EMPBUY-"))
        return round(float(amounts.loc[included].sum()), 2)

    totals = {
        "钛杯POS": channel_total(titanium_sales, "总营业额", "订单号"),
        "丝绸POS": channel_total(silk_sales, "总营业额", "订单号"),
        "Lazada": channel_total(lazada_sales, "商品营业额", "Lazada订单号"),
    }
    if new_titanium_sales is not None:
        totals["新钛杯POS"] = channel_total(new_titanium_sales, "总营业额", "订单号")
    if ceramic_sales is not None:
        totals["瓷器POS"] = channel_total(ceramic_sales, "总营业额", "订单号")
    scoped_channels = {
        "钛杯系统": {"钛杯POS", "Lazada"},
        "丝绸系统": {"丝绸POS"},
        "钛杯新品牌": {"新钛杯POS"},
        "景德镇瓷器": {"瓷器POS"},
    }
    if scope != "全部":
        included = scoped_channels.get(scope, set())
        totals = {key: value if key in included else 0.0 for key, value in totals.items()}
    totals["总销售额"] = round(sum(totals.values()), 2)
    return totals


def _expense_sgd_amount(amount, currency, rate):
    value = pd.to_numeric(amount, errors="coerce")
    if pd.isna(value) or value <= 0:
        raise ValueError("支出金额必须大于 0。")
    if currency == "SGD":
        return round(float(value), 2)
    if currency != "CNY":
        raise ValueError("支出币种无效。")
    numeric_rate = pd.to_numeric(rate, errors="coerce")
    if pd.isna(numeric_rate) or numeric_rate <= 1:
        raise ValueError("人民币支出需填写 1 SGD = CNY 的汇率，不能沿用 SGD 的 1。")
    return round(float(value) / float(numeric_rate), 2)


def _attendance_cost_breakdown(frame, start_date, end_date):
    totals = {scope: 0.0 for scope in ATT_SCOPES}
    totals['待分配'] = 0.0
    if frame is None or frame.empty:
        return totals
    rows = frame.copy()
    for column in ['日期', '核算薪资', ATT_SCOPE_COL]:
        if column not in rows.columns:
            rows[column] = ''
    dates = pd.to_datetime(rows['日期'], errors='coerce', format='mixed').dt.date
    rows = rows.loc[dates.between(start_date, end_date)].copy()
    rows['核算薪资'] = pd.to_numeric(rows['核算薪资'], errors='coerce').fillna(0)
    scopes = rows[ATT_SCOPE_COL].fillna('').astype(str).str.strip()
    rows[ATT_SCOPE_COL] = scopes.where(scopes.isin(ATT_SCOPES), '待分配')
    for scope, amount in rows.groupby(ATT_SCOPE_COL)['核算薪资'].sum().items():
        totals[scope] = round(float(amount), 2)
    return totals


def _lazada_contribution(stock_df, lazada_df, start_date, end_date):
    empty = {'营业额': 0.0, '商品成本': 0.0, '毛贡献': 0.0, '缺成本件数': 0.0}
    if lazada_df is None or lazada_df.empty:
        return empty
    sales = lazada_df.copy()
    for column in ['日期', '商品名称', '颜色', '销售数量', '商品营业额']:
        if column not in sales.columns:
            sales[column] = ''
    dates = pd.to_datetime(sales['日期'], errors='coerce', format='mixed').dt.date
    sales = sales.loc[dates.between(start_date, end_date)].copy()
    if sales.empty:
        return empty
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for column in ['商品名称', '颜色', '进价成本']:
        if column not in stock.columns:
            stock[column] = ''
    stock = stock[['商品名称', '颜色', '进价成本']].drop_duplicates(['商品名称', '颜色'], keep='last')
    sales = sales.merge(stock, on=['商品名称', '颜色'], how='left')
    quantity = pd.to_numeric(sales['销售数量'], errors='coerce').fillna(0)
    revenue = pd.to_numeric(sales['商品营业额'], errors='coerce').fillna(0)
    cost = pd.to_numeric(sales['进价成本'], errors='coerce')
    missing = float(quantity.loc[cost.isna()].clip(lower=0).sum())
    cogs = float((quantity * cost.fillna(0)).sum())
    gross = float(revenue.sum())
    return {'营业额': round(gross, 2), '商品成本': round(cogs, 2),
            '毛贡献': round(gross - cogs, 2), '缺成本件数': missing}


def _other_income_summary(frame, start_date, end_date):
    if frame is None or frame.empty:
        return 0.0
    rows = frame.copy()
    for column in ['日期', '新币金额', '状态']:
        if column not in rows.columns:
            rows[column] = ''
    dates = pd.to_datetime(rows['日期'], errors='coerce', format='mixed').dt.date
    active = rows['状态'].fillna('').astype(str).str.strip().isin(['', '有效'])
    amounts = pd.to_numeric(rows['新币金额'], errors='coerce').fillna(0)
    return round(float(amounts.loc[dates.between(start_date, end_date) & active].sum()), 2)


def _calculate_total_earnings(titanium_daily, silk_daily, wages, lazada, other_income, expenses,
                              new_titanium_daily=None, ceramic_daily=None):
    def net(frame):
        if frame is None or frame.empty or '真实净利润' not in frame.columns:
            return 0.0
        return float(pd.to_numeric(frame['真实净利润'], errors='coerce').fillna(0).sum())

    titanium = net(titanium_daily)
    silk = net(silk_daily)
    new_titanium = net(new_titanium_daily)
    ceramic = net(ceramic_daily)
    shared = float(wages.get('共用', 0))
    unassigned = float(wages.get('待分配', 0))
    total = titanium + silk + new_titanium + ceramic + float(lazada['毛贡献']) + float(other_income) - float(expenses) - shared - unassigned
    return {'钛杯净利': round(titanium, 2), '丝绸净利': round(silk, 2),
            '新钛杯净利': round(new_titanium, 2), '瓷器净利': round(ceramic, 2),
            '共用人工': round(shared, 2), '待分配人工': round(unassigned, 2),
            '总收益': round(total, 2)}


def _selected_expense_delete_ids(source_rows, selection_values):
    if len(source_rows) != len(selection_values):
        raise ValueError("勾选行与支出明细不一致，请刷新后重试。")
    selected_ids = [
        str(record_id)
        for record_id, checked in zip(source_rows["记录ID"], selection_values)
        if str(checked).strip().lower() == "true"
    ]
    if len(selected_ids) > 1:
        raise ValueError("为防误删，每次只能删除一条记录。")
    return selected_ids


def _latest_expense_deletion_batch(frame):
    rows = _normalize_expense_rows(frame)
    stamps = rows["更新时间"].fillna("").astype(str).str.strip()
    deleted = rows.loc[
        rows["状态"].eq("已作废")
        & rows["记录ID"].fillna("").astype(str).str.strip().ne("")
        & stamps.ne("")
    ].copy()
    if deleted.empty:
        return deleted
    latest_stamp = deleted["更新时间"].astype(str).max()
    return deleted.loc[deleted["更新时间"].astype(str).eq(latest_stamp)].reset_index(drop=True)


def _expense_editor_updates(original, edited, updated_at):
    editable = ["日期", "归属系统", "类别", "项目", "原币金额", "币种", "换算汇率", "备注", "状态"]
    if len(original) != len(edited) or not original["记录ID"].is_unique or not edited["记录ID"].is_unique:
        raise ValueError("支出记录行数或 ID 已变化，请刷新重试。")
    old_rows = original.set_index("记录ID", drop=False)
    new_rows = edited.set_index("记录ID", drop=False)
    if set(old_rows.index) != set(new_rows.index):
        raise ValueError("支出记录 ID 已变化，请刷新重试。")

    def comparable(column, value):
        if column == "日期":
            parsed = pd.to_datetime(value, errors="coerce")
            return parsed.strftime("%Y/%m/%d") if pd.notna(parsed) else ""
        if column in {"原币金额", "换算汇率"}:
            parsed = pd.to_numeric(value, errors="coerce")
            return float(parsed) if pd.notna(parsed) else None
        return "" if pd.isna(value) else str(value).strip()

    updates = []
    for record_id, row in new_rows.iterrows():
        previous = old_rows.loc[record_id]
        if all(comparable(column, row[column]) == comparable(column, previous[column]) for column in editable):
            continue
        changed = {column: comparable(column, row[column]) for column in editable}
        if changed["状态"] in {"有效", "已作废"} and all(
            changed[column] == comparable(column, previous[column])
            for column in editable if column != "状态"
        ):
            updated = previous.to_dict()
            updated["状态"] = changed["状态"]
            updated["更新时间"] = updated_at
            updates.append(updated)
            continue
        if not changed["日期"] or changed["归属系统"] not in EXPENSE_SCOPES:
            raise ValueError(f"{record_id} 的日期或归属系统无效。")
        if not changed["类别"] or not changed["项目"]:
            raise ValueError(f"{record_id} 的类别和项目不能为空。")
        if changed["原币金额"] is None or changed["原币金额"] <= 0:
            raise ValueError(f"{record_id} 的金额必须大于 0。")
        if changed["币种"] not in {"SGD", "CNY"} or changed["状态"] not in {"有效", "已作废"}:
            raise ValueError(f"{record_id} 的币种或状态无效。")
        sgd_amount = _expense_sgd_amount(changed["原币金额"], changed["币种"], changed["换算汇率"])
        rate = 1 if changed["币种"] == "SGD" else round(changed["换算汇率"], 4)
        amount = round(changed["原币金额"], 2)
        updated = previous.to_dict()
        updated.update(changed)
        updated["原币金额"] = amount
        updated["换算汇率"] = rate
        updated["新币金额"] = sgd_amount
        updated["更新时间"] = updated_at
        updates.append(updated)
    return updates


def _write_expense_updates(worksheet, updates, source_rows):
    if not updates:
        return
    sheet_rows = worksheet.get_all_values()
    if not sheet_rows or sheet_rows[0][:len(EXPENSE_COLS)] != EXPENSE_COLS:
        raise ValueError("后台支出表的列结构不符合预期。")
    positions = {}
    for row_number, values in enumerate(sheet_rows[1:], start=2):
        if values:
            positions.setdefault(values[0], []).append(row_number)
    if not source_rows["记录ID"].is_unique:
        raise ValueError("支出记录 ID 重复，请刷新后重试。")
    original_by_id = source_rows.set_index("记录ID")
    if len({row["记录ID"] for row in updates}) != len(updates):
        raise ValueError("待保存的记录 ID 重复。")
    batch = []
    for update in updates:
        record_id = update["记录ID"]
        matches = positions.get(record_id, [])
        if record_id not in original_by_id.index or len(matches) != 1:
            raise ValueError(f"{record_id} 在后台无法唯一定位，请刷新重试。")
        current_row = sheet_rows[matches[0] - 1]
        current_timestamp = current_row[12] if len(current_row) > 12 else ""
        if current_timestamp != str(original_by_id.loc[record_id, "更新时间"]):
            raise ValueError(f"{record_id} 已被其他操作更新，请刷新后重试。")
        batch.append({
            "range": f"A{matches[0]}:M{matches[0]}",
            "values": [[str(update[column]) for column in EXPENSE_COLS]],
        })
    worksheet.batch_update(batch, value_input_option="RAW")


def _resolve_person_role(position):
    position = str(position or "").strip()
    if position == "合作厂商":
        return "supplier"
    if position == "市场洞察访客":
        return "showcase"
    if position == "Jewel运营访客":
        return "jewel"
    return "employee"


def _market_insight_period_fingerprint(period_name, start_date, end_date):
    start = pd.to_datetime(start_date, errors="coerce")
    end = pd.to_datetime(end_date, errors="coerce")
    if pd.isna(start) or pd.isna(end):
        raise ValueError("档期日期无效。")
    start, end = start.date(), end.date()
    if start > end:
        start, end = end, start
    raw = f"{str(period_name or '').strip()}|{start.isoformat()}|{end.isoformat()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _sanitize_market_insight_preferences(category_summary, small_share_threshold=5.0):
    safe_columns = ["品类", "偏好占比%", "偏好等级", "排名"]
    source = (
        category_summary.copy()
        if category_summary is not None
        else pd.DataFrame(columns=["品类", "销售件数"])
    )
    for column in ("品类", "销售件数"):
        if column not in source.columns:
            source[column] = "" if column == "品类" else 0
    source["品类"] = source["品类"].fillna("").astype(str).str.strip()
    source["销售件数"] = pd.to_numeric(
        source["销售件数"], errors="coerce"
    ).fillna(0.0)
    source = source[source["品类"].ne("") & source["销售件数"].gt(0)]
    if source.empty:
        return pd.DataFrame(columns=safe_columns)

    grouped = source.groupby("品类", as_index=False)["销售件数"].sum()
    total_quantity = float(grouped["销售件数"].sum())
    grouped["_raw_share"] = grouped["销售件数"] / total_quantity * 100
    merge_to_other = (
        grouped["_raw_share"].lt(float(small_share_threshold))
        | grouped["品类"].eq("其他/待分类")
    )
    grouped.loc[merge_to_other, "品类"] = "其他"
    grouped = grouped.groupby("品类", as_index=False)["销售件数"].sum()
    grouped["_raw_share"] = grouped["销售件数"] / total_quantity * 100
    grouped["偏好占比%"] = grouped["_raw_share"].astype(int)

    remainder = 100 - int(grouped["偏好占比%"].sum())
    grouped["_fraction"] = grouped["_raw_share"] - grouped["偏好占比%"]
    remainder_order = grouped.sort_values(
        ["_fraction", "销售件数", "品类"],
        ascending=[False, False, True],
    ).index.tolist()
    for index in remainder_order[:max(0, remainder)]:
        grouped.at[index, "偏好占比%"] += 1

    grouped = grouped.sort_values(
        ["偏好占比%", "品类"], ascending=[False, True]
    ).reset_index(drop=True)
    grouped["排名"] = grouped.index + 1
    grouped["偏好等级"] = grouped["偏好占比%"].apply(
        lambda value: "高偏好" if value >= 30 else ("中偏好" if value >= 15 else "观察")
    )
    return grouped[safe_columns]


def _normalize_market_insight_snapshots(snapshot_df):
    snapshots = (
        snapshot_df.copy()
        if snapshot_df is not None
        else pd.DataFrame(columns=MARKET_INSIGHT_COLS)
    )
    for column in MARKET_INSIGHT_COLS:
        if column not in snapshots.columns:
            snapshots[column] = ""
    snapshots = snapshots[MARKET_INSIGHT_COLS].copy()
    text_columns = [
        "来源档期指纹", "公开档期名称", "品类", "偏好等级",
        "发布状态", "发布时间", "发布人",
    ]
    for column in text_columns:
        snapshots[column] = snapshots[column].fillna("").astype(str).str.strip()
    snapshots["偏好占比%"] = pd.to_numeric(
        snapshots["偏好占比%"], errors="coerce"
    ).fillna(0).clip(0, 100).round(0).astype(int)
    snapshots["排名"] = pd.to_numeric(
        snapshots["排名"], errors="coerce"
    ).fillna(0).round(0).astype(int)
    return snapshots[
        snapshots["来源档期指纹"].ne("")
        & snapshots["公开档期名称"].ne("")
        & snapshots["品类"].ne("")
    ].reset_index(drop=True)


def _upsert_market_insight_snapshot(
    existing_df, safe_preferences, period_fingerprint, public_name, actor, published_at
):
    existing = _normalize_market_insight_snapshots(existing_df)
    fingerprint = str(period_fingerprint or "").strip()
    public_name = str(public_name or "").strip()
    if not fingerprint or not public_name:
        raise ValueError("公开档期名称不能为空。")
    safe = safe_preferences.copy()
    required = ["品类", "偏好占比%", "偏好等级", "排名"]
    if safe.empty or any(column not in safe.columns for column in required):
        raise ValueError("当前档期没有可发布的脱敏品类洞察。")
    existing = existing[existing["来源档期指纹"].ne(fingerprint)].copy()
    published = safe[required].copy()
    published.insert(0, "公开档期名称", public_name)
    published.insert(0, "来源档期指纹", fingerprint)
    published["发布状态"] = "已发布"
    published["发布时间"] = str(published_at or "").strip()
    published["发布人"] = str(actor or "").strip()
    published = _normalize_market_insight_snapshots(published)
    return pd.concat([existing, published], ignore_index=True)[MARKET_INSIGHT_COLS]


def _suggest_product_brand(product_name):
    name = " ".join(str(product_name or "").strip().split())
    if name.upper().startswith(("BC", "BCT")) or "小黑杯" in name:
        return "小黑杯"
    return "太可"


def _suggest_product_category(product_name):
    name = " ".join(str(product_name or "").strip().split())
    if name in CONFIRMED_CATEGORY_OVERRIDES:
        return CONFIRMED_CATEGORY_OVERRIDES[name]
    if "钛艺" in name:
        return "钛艺类"
    if name in CONFIRMED_GIFT_PRODUCTS or "1917联名礼盒" in name:
        return "礼品礼盒类"
    if any(token in name for token in ("咖啡", "马克杯")):
        return "咖啡杯类"
    if any(
        token in name
        for token in (
            "泡茶", "快客", "盖碗", "茶水分离", "主人杯", "茶叶罐",
            "焖茶", "直滤杯", "茶韵",
        )
    ):
        return "茶具类"
    if any(token in name for token in ("啤酒杯", "酒壶")):
        return "酒具类"
    if any(token in name for token in ("筷子", "钛碗", "盘子", "托盘", "叶碟")):
        return "餐具类"
    if any(token in name for token in ("纯钛壶", "保温壶", "冲锋壶")):
        return "壶具类"
    if any(token in name for token in ("杯盖", "吸管")):
        return "配件类"
    if name.upper().startswith(("BC", "BCT")) or "杯" in name or name == "滑盖儿童":
        return "日常杯具类"
    return "其他/待分类"


def _normalize_product_category_map(mapping_df):
    mapping = (
        mapping_df.copy()
        if mapping_df is not None
        else pd.DataFrame(columns=PRODUCT_CATEGORY_COLS)
    )
    for column in PRODUCT_CATEGORY_COLS:
        if column not in mapping.columns:
            mapping[column] = ""
    mapping = mapping[PRODUCT_CATEGORY_COLS].fillna("").astype(str)
    for column in PRODUCT_CATEGORY_COLS:
        mapping[column] = mapping[column].str.strip()
    mapping = mapping[
        mapping["品类系统"].ne("") & mapping["商品名称"].ne("")
    ].copy()
    invalid_confirmed = (
        mapping["确认品类"].ne("")
        & ~mapping["确认品类"].isin(PRODUCT_CATEGORIES)
    )
    mapping.loc[invalid_confirmed, "确认品类"] = ""
    mapping.loc[mapping["确认品类"].eq(""), "分类状态"] = "待确认"
    mapping.loc[mapping["确认品类"].ne(""), "分类状态"] = "已确认"
    return mapping.drop_duplicates(
        subset=["品类系统", "商品名称"], keep="last"
    ).reset_index(drop=True)


def _resolve_product_categories(products_df, mapping_df, system_key):
    products = (
        products_df.copy()
        if products_df is not None
        else pd.DataFrame(columns=["商品名称"])
    )
    if "商品名称" not in products.columns:
        products["商品名称"] = ""
    products["商品名称"] = products["商品名称"].fillna("").astype(str).str.strip()
    products = products[products["商品名称"].ne("")][["商品名称"]].drop_duplicates()
    products["品牌"] = products["商品名称"].map(_suggest_product_brand)
    products["系统建议品类"] = products["商品名称"].map(_suggest_product_category)

    mapping = _normalize_product_category_map(mapping_df)
    system_mapping = mapping[mapping["品类系统"].eq(str(system_key))][
        ["商品名称", "确认品类"]
    ].copy()
    resolved = products.merge(system_mapping, on="商品名称", how="left")
    resolved["确认品类"] = resolved["确认品类"].fillna("").astype(str).str.strip()
    resolved["品类"] = resolved["确认品类"].where(
        resolved["确认品类"].isin(PRODUCT_CATEGORIES),
        resolved["系统建议品类"],
    )
    resolved["分类状态"] = resolved["确认品类"].apply(
        lambda value: "已确认" if value in PRODUCT_CATEGORIES else "待确认"
    )
    return resolved[
        ["商品名称", "品牌", "系统建议品类", "确认品类", "品类", "分类状态"]
    ].reset_index(drop=True)


def _normalize_category_sales_channels(pos_sales_df, lazada_sales_df, channel, system_key):
    frames = []
    if channel in ("高岛屋 POS", "全渠道"):
        pos = (
            pos_sales_df.copy()
            if pos_sales_df is not None
            else pd.DataFrame(columns=SALES_COLS)
        )
        for column in SALES_COLS:
            if column not in pos.columns:
                pos[column] = ""
        pos["订单号"] = pos["订单号"].fillna("").astype(str).str.strip()
        pos["销售数量"] = pd.to_numeric(pos["销售数量"], errors="coerce").fillna(0)
        pos["商品营业额"] = pd.to_numeric(pos["总营业额"], errors="coerce").fillna(0)
        pos = pos[
            pos["销售数量"].gt(0)
            & pos["商品营业额"].gt(0)
            & ~pos["订单号"].str.upper().str.startswith("EXC-")
        ].copy()
        pos["渠道"] = "高岛屋 POS"
        frames.append(pos[CATEGORY_SALES_COLS])

    if channel in ("Lazada", "全渠道") and str(system_key) == "titanium":
        lazada = (
            lazada_sales_df.copy()
            if lazada_sales_df is not None
            else pd.DataFrame(columns=LAZADA_COLS)
        )
        for column in LAZADA_COLS:
            if column not in lazada.columns:
                lazada[column] = ""
        lazada = lazada.rename(columns={"Lazada订单号": "订单号"})
        lazada["销售数量"] = pd.to_numeric(lazada["销售数量"], errors="coerce").fillna(0)
        lazada["商品营业额"] = pd.to_numeric(lazada["商品营业额"], errors="coerce").fillna(0)
        lazada = lazada[
            lazada["销售数量"].gt(0)
            & lazada["商品营业额"].gt(0)
        ].copy()
        lazada["渠道"] = "Lazada"
        frames.append(lazada[CATEGORY_SALES_COLS])

    if not frames:
        return pd.DataFrame(columns=CATEGORY_SALES_COLS)
    sales = pd.concat(frames, ignore_index=True)
    sales["日期"] = pd.to_datetime(sales["日期"], errors="coerce")
    sales = sales[sales["日期"].notna()].copy()
    sales["日期"] = sales["日期"].dt.strftime("%Y/%m/%d")
    for column in ("渠道", "订单号", "商品名称", "颜色"):
        sales[column] = sales[column].fillna("").astype(str).str.strip()
    sales = sales[sales["商品名称"].ne("")]
    return sales[CATEGORY_SALES_COLS].reset_index(drop=True)


def _build_category_sales_analysis(sales_df, resolved_categories):
    sales = (
        sales_df.copy()
        if sales_df is not None
        else pd.DataFrame(columns=CATEGORY_SALES_COLS)
    )
    for column in CATEGORY_SALES_COLS:
        if column not in sales.columns:
            sales[column] = ""
    sales["销售数量"] = pd.to_numeric(sales["销售数量"], errors="coerce").fillna(0)
    sales["商品营业额"] = pd.to_numeric(sales["商品营业额"], errors="coerce").fillna(0)

    categories = (
        resolved_categories.copy()
        if resolved_categories is not None
        else pd.DataFrame(columns=["商品名称", "品牌", "品类", "分类状态"])
    )
    for column in ("商品名称", "品牌", "品类", "分类状态"):
        if column not in categories.columns:
            categories[column] = ""
    categories = categories[["商品名称", "品牌", "品类", "分类状态"]].drop_duplicates(
        subset=["商品名称"], keep="last"
    )
    detail = sales.merge(categories, on="商品名称", how="left")
    inferred_brands = detail["商品名称"].map(_suggest_product_brand)
    detail["品牌"] = detail["品牌"].fillna("").where(
        detail["品牌"].fillna("").isin(PRODUCT_BRANDS), inferred_brands
    )
    detail["品类"] = detail["品类"].fillna("").replace("", "其他/待分类")
    detail["分类状态"] = detail["分类状态"].fillna("").replace("", "待确认")

    total_qty = float(detail["销售数量"].sum())
    total_revenue = float(detail["商品营业额"].sum())
    summary = {
        "销售件数": total_qty,
        "商品营业额": total_revenue,
        "订单数": int(detail["订单号"].replace("", pd.NA).nunique()),
        "有销售品类数": int(detail["品类"].nunique()),
        "有销售商品数": int(detail["商品名称"].nunique()),
        "平均成交价": total_revenue / total_qty if total_qty else 0.0,
    }

    def aggregate(group_columns):
        columns = list(group_columns) + ["销售件数", "商品营业额", "销量占比%", "营收占比%", "平均成交价"]
        if detail.empty:
            return pd.DataFrame(columns=columns)
        grouped = detail.groupby(list(group_columns), dropna=False).agg(
            销售件数=("销售数量", "sum"),
            商品营业额=("商品营业额", "sum"),
        ).reset_index()
        grouped["销量占比%"] = grouped["销售件数"] / total_qty * 100 if total_qty else 0.0
        grouped["营收占比%"] = grouped["商品营业额"] / total_revenue * 100 if total_revenue else 0.0
        grouped["平均成交价"] = grouped["商品营业额"].div(
            grouped["销售件数"].replace(0, pd.NA)
        ).fillna(0)
        return grouped.sort_values("商品营业额", ascending=False).reset_index(drop=True)

    brand_summary = aggregate(["品牌"])
    category_summary = aggregate(["品牌", "品类"])
    if not category_summary.empty:
        product_counts = detail.groupby(["品牌", "品类"])["商品名称"].nunique()
        category_summary["产品数"] = category_summary.set_index(
            ["品牌", "品类"]
        ).index.map(product_counts).fillna(0).astype(int)
    else:
        category_summary["产品数"] = pd.Series(dtype="int64")

    product_summary = aggregate(["品牌", "品类", "商品名称"])
    if not product_summary.empty:
        product_summary["颜色数"] = product_summary.set_index(
            ["品牌", "品类", "商品名称"]
        ).index.map(
            detail.groupby(["品牌", "品类", "商品名称"])["颜色"].nunique()
        )
    else:
        product_summary["颜色数"] = pd.Series(dtype="int64")

    return {
        "summary": summary,
        "brand_summary": brand_summary,
        "brand_daily": detail.groupby(["日期", "品牌"], as_index=False).agg(
            销售件数=("销售数量", "sum"), 商品营业额=("商品营业额", "sum")
        ) if not detail.empty else pd.DataFrame(columns=["日期", "品牌", "销售件数", "商品营业额"]),
        "category_summary": category_summary,
        "category_daily": detail.groupby(["日期", "品牌", "品类"], as_index=False).agg(
            销售件数=("销售数量", "sum"), 商品营业额=("商品营业额", "sum")
        ) if not detail.empty else pd.DataFrame(columns=["日期", "品牌", "品类", "销售件数", "商品营业额"]),
        "product_summary": product_summary,
        "product_daily": detail.groupby(["日期", "品牌", "品类", "商品名称"], as_index=False).agg(
            销售件数=("销售数量", "sum"), 商品营业额=("商品营业额", "sum")
        ) if not detail.empty else pd.DataFrame(columns=["日期", "品牌", "品类", "商品名称", "销售件数", "商品营业额"]),
        "color_summary": aggregate(["品牌", "品类", "商品名称", "颜色"]),
        "channel_summary": aggregate(["品牌", "品类", "商品名称", "渠道"]),
        "detail": detail.reset_index(drop=True),
    }


def _build_taic_market_insight_preferences(
    pos_sales_df, resolved_categories, start_date, end_date
):
    normalized = _normalize_category_sales_channels(
        pos_sales_df,
        pd.DataFrame(columns=LAZADA_COLS),
        "高岛屋 POS",
        "titanium",
    )
    if not normalized.empty:
        sale_dates = pd.to_datetime(normalized["日期"], errors="coerce").dt.date
        normalized = normalized[
            sale_dates.between(start_date, end_date)
        ].copy()
    resolved = resolved_categories.copy()
    if "品牌" not in resolved.columns:
        resolved["品牌"] = resolved["商品名称"].map(_suggest_product_brand)
    brand_lookup = resolved.drop_duplicates("商品名称", keep="last").set_index(
        "商品名称"
    )["品牌"].to_dict()
    taic_sales = normalized[
        normalized["商品名称"].map(brand_lookup).fillna(
            normalized["商品名称"].map(_suggest_product_brand)
        ).eq("太可")
    ].copy()
    analysis = _build_category_sales_analysis(taic_sales, resolved)
    return _sanitize_market_insight_preferences(analysis["category_summary"])


def _upsert_product_category_mappings(
    existing_df, edits_df, system_key, actor, confirmed_at
):
    existing = (
        existing_df.copy()
        if existing_df is not None
        else pd.DataFrame(columns=PRODUCT_CATEGORY_COLS)
    )
    for column in PRODUCT_CATEGORY_COLS:
        if column not in existing.columns:
            existing[column] = ""
    existing = existing[PRODUCT_CATEGORY_COLS].fillna("").astype(str)
    for column in PRODUCT_CATEGORY_COLS:
        existing[column] = existing[column].str.strip()

    edits = edits_df.copy() if edits_df is not None else pd.DataFrame()
    required = ["商品名称", "确认品类"]
    if any(column not in edits.columns for column in required):
        return existing.reset_index(drop=True)
    for column in ("商品名称", "确认品类", "系统建议品类", "备注"):
        if column not in edits.columns:
            edits[column] = ""
        edits[column] = edits[column].fillna("").astype(str).str.strip()
    edits = edits[
        edits["商品名称"].ne("")
        & edits["确认品类"].isin(PRODUCT_CATEGORIES)
    ].drop_duplicates(subset=["商品名称"], keep="last")
    if edits.empty:
        return existing.reset_index(drop=True)

    edited_names = set(edits["商品名称"])
    keep_mask = ~(
        existing["品类系统"].eq(str(system_key))
        & existing["商品名称"].isin(edited_names)
    )
    rows = edits.assign(
        品类系统=str(system_key),
        分类状态="已确认",
        最后确认人=str(actor or "").strip(),
        最后确认时间=str(confirmed_at or "").strip(),
    )[PRODUCT_CATEGORY_COLS]
    return pd.concat([existing[keep_mask], rows], ignore_index=True)[
        PRODUCT_CATEGORY_COLS
    ]


def _verify_product_category_commit(saved_df, edits_df, system_key):
    saved = saved_df.copy() if saved_df is not None else pd.DataFrame()
    edits = edits_df.copy() if edits_df is not None else pd.DataFrame()
    required_saved = {"品类系统", "商品名称", "确认品类"}
    required_edits = {"商品名称", "确认品类"}
    if not required_saved.issubset(saved.columns) or not required_edits.issubset(edits.columns):
        return False
    expected = edits[["商品名称", "确认品类"]].fillna("").astype(str)
    expected = expected[
        expected["商品名称"].str.strip().ne("")
        & expected["确认品类"].str.strip().isin(PRODUCT_CATEGORIES)
    ].drop_duplicates("商品名称", keep="last")
    if expected.empty:
        return False
    actual = saved[saved["品类系统"].astype(str).str.strip().eq(str(system_key))][
        ["商品名称", "确认品类"]
    ].fillna("").astype(str).drop_duplicates("商品名称", keep="last")
    expected_map = dict(zip(expected["商品名称"].str.strip(), expected["确认品类"].str.strip()))
    actual_map = dict(zip(actual["商品名称"].str.strip(), actual["确认品类"].str.strip()))
    return all(actual_map.get(name) == category for name, category in expected_map.items())


def _normalize_lazada_sales_import(
    raw_df,
    stock_df,
    existing_sales_df,
    entry_method="Excel导入",
):
    errors = []
    warnings = []
    empty_rows = pd.DataFrame(columns=LAZADA_COLS + ["_Excel行号"])
    if raw_df is None or raw_df.empty:
        return {"rows": empty_rows, "errors": ["文件没有可读取的 Lazada 销售数据。"], "warnings": warnings}

    rows = raw_df.copy()
    rows.columns = [str(column).strip() for column in rows.columns]
    aliases = {"订单号": "Lazada订单号", "总营业额": "商品营业额"}
    for alias, canonical in aliases.items():
        if canonical not in rows.columns and alias in rows.columns:
            rows = rows.rename(columns={alias: canonical})
    for column in LAZADA_IMPORT_COLUMNS:
        if column not in rows.columns:
            rows[column] = ""
    rows = rows[LAZADA_IMPORT_COLUMNS].copy()
    non_empty = rows.apply(
        lambda row: any(
            not pd.isna(value) and str(value).strip() != ""
            for value in row
        ),
        axis=1,
    )
    rows = rows.loc[non_empty].copy()
    rows["_Excel行号"] = rows.index.to_series().astype(int) + 2
    rows = rows.reset_index(drop=True)
    if rows.empty:
        return {"rows": empty_rows, "errors": ["文件没有可读取的 Lazada 销售数据。"], "warnings": warnings}

    for column in ("Lazada订单号", "商品名称", "颜色", "备注"):
        rows[column] = rows[column].fillna("").astype(str).str.strip()

    normalized_dates = []
    normalized_quantities = []
    normalized_prices = []
    normalized_revenues = []
    for _, row in rows.iterrows():
        excel_row = int(row["_Excel行号"])
        if not row["Lazada订单号"]:
            errors.append(f"第 {excel_row} 行缺少 Lazada 订单号。")
        if not row["商品名称"]:
            errors.append(f"第 {excel_row} 行缺少商品名称。")
        if not row["颜色"]:
            errors.append(f"第 {excel_row} 行缺少颜色。")

        parsed_date = pd.to_datetime(row["日期"], errors="coerce")
        if pd.isna(parsed_date):
            errors.append(f"第 {excel_row} 行日期无法识别。")
            normalized_dates.append("")
        else:
            normalized_dates.append(parsed_date.strftime("%Y/%m/%d"))

        quantity = pd.to_numeric(row["销售数量"], errors="coerce")
        if pd.isna(quantity) or not math.isfinite(float(quantity)):
            errors.append(f"第 {excel_row} 行销售数量不是有效数字。")
            normalized_quantities.append(0)
            quantity_value = 0
        else:
            quantity_value = float(quantity)
            if quantity_value <= 0 or not quantity_value.is_integer():
                errors.append(f"第 {excel_row} 行销售数量必须是大于 0 的整数。")
            normalized_quantities.append(
                int(quantity_value) if quantity_value.is_integer() else quantity_value
            )

        price = pd.to_numeric(row["成交单价"], errors="coerce")
        if pd.isna(price) or not math.isfinite(float(price)) or float(price) < 0:
            errors.append(f"第 {excel_row} 行成交单价必须是大于或等于 0 的数字。")
            normalized_prices.append(0.0)
            price_value = 0.0
        else:
            price_value = round(float(price), 2)
            normalized_prices.append(price_value)

        expected_revenue = round(quantity_value * price_value, 2)
        supplied_revenue = row["商品营业额"]
        if pd.isna(supplied_revenue) or str(supplied_revenue).strip() == "":
            normalized_revenues.append(expected_revenue)
        else:
            revenue = pd.to_numeric(supplied_revenue, errors="coerce")
            if pd.isna(revenue) or not math.isfinite(float(revenue)) or float(revenue) < 0:
                errors.append(f"第 {excel_row} 行商品营业额不是有效数字。")
                normalized_revenues.append(expected_revenue)
            else:
                revenue_value = round(float(revenue), 2)
                if abs(revenue_value - expected_revenue) > 0.01:
                    errors.append(
                        f"第 {excel_row} 行商品营业额与销售数量 × 成交单价不一致。"
                    )
                normalized_revenues.append(revenue_value)

    rows["日期"] = normalized_dates
    rows["销售数量"] = normalized_quantities
    rows["成交单价"] = normalized_prices
    rows["商品营业额"] = normalized_revenues
    rows["录入方式"] = str(entry_method or "Excel导入").strip()

    key_columns = ["Lazada订单号", "商品名称", "颜色"]
    duplicate_mask = rows.duplicated(subset=key_columns, keep=False)
    for _, duplicate_row in rows.loc[duplicate_mask].iterrows():
        errors.append(
            f"第 {int(duplicate_row['_Excel行号'])} 行订单/SKU 在文件中重复。"
        )

    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for column in ("商品名称", "颜色"):
        if column not in stock.columns:
            stock[column] = ""
        stock[column] = stock[column].fillna("").astype(str).str.strip()
    existing = (
        existing_sales_df.copy()
        if existing_sales_df is not None
        else pd.DataFrame(columns=LAZADA_COLS)
    )
    for column in LAZADA_COLS:
        if column not in existing.columns:
            existing[column] = ""
    existing_keys = set(
        zip(
            existing["Lazada订单号"].fillna("").astype(str).str.strip(),
            existing["商品名称"].fillna("").astype(str).str.strip(),
            existing["颜色"].fillna("").astype(str).str.strip(),
        )
    )

    for _, row in rows.iterrows():
        name = row["商品名称"]
        color = row["颜色"]
        excel_row = int(row["_Excel行号"])
        matches = stock[
            stock["商品名称"].eq(name) & stock["颜色"].eq(color)
        ]
        if matches.empty:
            errors.append(f"第 {excel_row} 行商品「{name} ({color})」在钛杯库存中不存在。")
        elif len(matches) > 1:
            errors.append(f"钛杯库存中存在重复 SKU：{name} ({color})。")
        key = (row["Lazada订单号"], name, color)
        if key in existing_keys:
            errors.append(
                f"第 {excel_row} 行订单「{row['Lazada订单号']}」的 {name} ({color}) 已经存在。"
            )

    return {
        "rows": rows[LAZADA_COLS + ["_Excel行号"]],
        "errors": list(dict.fromkeys(errors)),
        "warnings": warnings,
    }


def _apply_lazada_sales_import(normalized_rows, stock_df, lazada_sales_df):
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    lazada = (
        lazada_sales_df.copy()
        if lazada_sales_df is not None
        else pd.DataFrame(columns=LAZADA_COLS)
    )
    for column in STOCK_COLS:
        if column not in stock.columns:
            stock[column] = ""
    stock = stock[STOCK_COLS].copy()
    for column in LAZADA_COLS:
        if column not in lazada.columns:
            lazada[column] = ""
    lazada = lazada[LAZADA_COLS].copy()
    rows = normalized_rows.copy() if normalized_rows is not None else pd.DataFrame()
    if rows.empty:
        raise ValueError("没有可提交的 Lazada 销售数据。")
    for column in LAZADA_COLS:
        if column not in rows.columns:
            rows[column] = ""
    rows = rows[LAZADA_COLS].copy()

    existing_keys = set(
        zip(
            lazada["Lazada订单号"].fillna("").astype(str).str.strip(),
            lazada["商品名称"].fillna("").astype(str).str.strip(),
            lazada["颜色"].fillna("").astype(str).str.strip(),
        )
    )
    incoming_keys = []
    for _, row in rows.iterrows():
        key = (
            str(row["Lazada订单号"]).strip(),
            str(row["商品名称"]).strip(),
            str(row["颜色"]).strip(),
        )
        if key in existing_keys or key in incoming_keys:
            raise ValueError(f"Lazada 订单/SKU 重复：{key[0]} / {key[1]} ({key[2]})。")
        incoming_keys.append(key)

    stock["商品名称"] = stock["商品名称"].fillna("").astype(str).str.strip()
    stock["颜色"] = stock["颜色"].fillna("").astype(str).str.strip()
    required = rows.copy()
    required["销售数量"] = pd.to_numeric(required["销售数量"], errors="coerce").fillna(0)
    required = required.groupby(["商品名称", "颜色"], as_index=False)["销售数量"].sum()

    stock_targets = []
    for _, requirement in required.iterrows():
        name = str(requirement["商品名称"]).strip()
        color = str(requirement["颜色"]).strip()
        quantity = int(requirement["销售数量"])
        matches = stock[
            stock["商品名称"].eq(name) & stock["颜色"].eq(color)
        ].index
        if len(matches) != 1:
            raise ValueError(f"SKU 无法唯一匹配：{name} ({color})。")
        idx = matches[0]
        current_total = recalc_total_stock(stock, idx)
        if quantity <= 0:
            raise ValueError(f"销售数量必须大于 0：{name} ({color})。")
        if current_total < quantity:
            raise ValueError(
                f"{name} ({color}) 库存不足：现有 {current_total}，需要 {quantity}。"
            )
        stock_targets.append((idx, quantity))

    for idx, quantity in stock_targets:
        if not deduct_pos_stock_from_locations(stock, idx, quantity):
            raise ValueError("库存库位与总库存不一致，Lazada 销售未提交。")
        stock.at[idx, "已售出数量"] = to_int(stock.at[idx, "已售出数量"]) + quantity

    lazada = pd.concat([rows, lazada], ignore_index=True)
    return {
        "stock": stock[STOCK_COLS],
        "lazada": lazada[LAZADA_COLS],
        "summary": {
            "订单数": int(rows["Lazada订单号"].astype(str).nunique()),
            "销售件数": int(pd.to_numeric(rows["销售数量"], errors="coerce").fillna(0).sum()),
            "商品营业额": round(float(pd.to_numeric(rows["商品营业额"], errors="coerce").fillna(0).sum()), 2),
        },
    }


def _revoke_lazada_sale(lazada_sales_df, stock_df, row_index):
    lazada = lazada_sales_df.copy()
    stock = stock_df.copy()
    if row_index not in lazada.index:
        raise ValueError("未找到要撤销的 Lazada 流水。")
    row = lazada.loc[row_index]
    name = str(row["商品名称"]).strip()
    color = str(row["颜色"]).strip()
    quantity = to_int(row["销售数量"])
    matches = stock[
        stock["商品名称"].fillna("").astype(str).str.strip().eq(name)
        & stock["颜色"].fillna("").astype(str).str.strip().eq(color)
    ].index
    if len(matches) != 1:
        raise ValueError(f"SKU 无法唯一匹配：{name} ({color})。")
    idx = matches[0]
    stock.at[idx, "货柜数量"] = to_int(stock.at[idx, "货柜数量"]) + quantity
    stock.at[idx, "已售出数量"] = max(
        0, to_int(stock.at[idx, "已售出数量"]) - quantity
    )
    stock.at[idx, "总库存"] = recalc_total_stock(stock, idx)
    lazada = lazada.drop(index=row_index).reset_index(drop=True)
    return {"stock": stock[STOCK_COLS], "lazada": lazada[LAZADA_COLS], "revoked": row}


def _replace_lazada_sale(lazada_sales_df, stock_df, row_index, replacement_row):
    reversed_result = _revoke_lazada_sale(lazada_sales_df, stock_df, row_index)
    replacement = replacement_row.copy()
    if isinstance(replacement, pd.Series):
        replacement = replacement.to_frame().T
    return _apply_lazada_sales_import(
        replacement,
        reversed_result["stock"],
        reversed_result["lazada"],
    )


def _summarize_lazada_sales(lazada_sales_df):
    sales = lazada_sales_df.copy() if lazada_sales_df is not None else pd.DataFrame()
    for column in LAZADA_COLS:
        if column not in sales.columns:
            sales[column] = ""
    sales["销售数量"] = pd.to_numeric(sales["销售数量"], errors="coerce").fillna(0)
    sales["商品营业额"] = pd.to_numeric(sales["商品营业额"], errors="coerce").fillna(0.0)
    product_summary = (
        sales.groupby(["商品名称", "颜色"], as_index=False)
        .agg({"销售数量": "sum", "商品营业额": "sum"})
        .sort_values(["商品营业额", "销售数量"], ascending=[False, False])
        if not sales.empty
        else pd.DataFrame(columns=["商品名称", "颜色", "销售数量", "商品营业额"])
    )
    return {
        "订单数": int(sales["Lazada订单号"].fillna("").astype(str).replace("", pd.NA).nunique()),
        "销售件数": int(sales["销售数量"].sum()),
        "商品营业额": round(float(sales["商品营业额"].sum()), 2),
        "商品汇总": product_summary,
    }


def _build_lazada_sales_template_bytes(stock_df):
    workbook = Workbook()
    sales_sheet = workbook.active
    sales_sheet.title = "Lazada销售导入"
    sales_sheet.append(LAZADA_IMPORT_COLUMNS)
    sales_sheet.freeze_panes = "A2"
    sales_sheet.auto_filter.ref = "A1:H1"

    reference = workbook.create_sheet("SKU参考")
    reference.append(["商品名称", "颜色", "当前总库存", "系统售价"])
    stock = stock_df.copy() if stock_df is not None else pd.DataFrame()
    for column in STOCK_COLS:
        if column not in stock.columns:
            stock[column] = ""
    for _, row in stock.iterrows():
        reference.append([
            row["商品名称"], row["颜色"], row["总库存"], row["售卖价格"]
        ])
    reference.freeze_panes = "A2"

    instructions = workbook.create_sheet("填写说明")
    instruction_rows = [
        ["Taka Lazada 销售导入模板", ""],
        ["", ""],
        ["订单号", "同一订单可填写多个不同 SKU；订单号 + 商品 + 颜色不能重复。"],
        ["商品营业额", "可以留空，系统会按销售数量 × 成交单价自动计算。"],
        ["库存", "提交成功后会扣减钛杯系统的当前库存。"],
        ["范围", "Lazada 营业额独立保存，不进入高岛屋财务报表。"],
    ]
    for row in instruction_rows:
        instructions.append(row)

    header_fill = PatternFill("solid", fgColor="DDEBF7")
    for worksheet in (sales_sheet, reference):
        for cell in worksheet[1]:
            cell.font = Font(bold=True, color="1F2937")
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
    for worksheet in (sales_sheet, reference, instructions):
        for column, width in zip("ABCDEFGH", [22, 14, 24, 16, 14, 14, 16, 30]):
            worksheet.column_dimensions[column].width = width
    instructions["A1"].font = Font(size=16, bold=True, color="1F4E78")
    instructions.column_dimensions["A"].width = 20
    instructions.column_dimensions["B"].width = 78
    for row_number in range(3, 7):
        instructions.cell(row=row_number, column=1).font = Font(bold=True)
        instructions.cell(row=row_number, column=2).alignment = Alignment(wrap_text=True)

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _verify_lazada_sales_commit(expected_rows, expected_stock, actual_lazada, actual_stock):
    expected_rows = expected_rows.copy()
    actual_lazada = actual_lazada.copy()
    expected_stock = expected_stock.copy()
    actual_stock = actual_stock.copy()
    key_columns = ["Lazada订单号", "商品名称", "颜色"]
    for frame in (expected_rows, actual_lazada):
        for column in key_columns:
            if column not in frame.columns:
                return False, f"回读缺少字段：{column}。"
            frame[column] = frame[column].fillna("").astype(str).str.strip()
    for _, expected in expected_rows.iterrows():
        matches = actual_lazada.copy()
        for column in key_columns:
            matches = matches[matches[column].eq(expected[column])]
        if len(matches) != 1:
            return False, (
                f"Lazada 流水回读无法唯一匹配：{expected['Lazada订单号']} / "
                f"{expected['商品名称']} ({expected['颜色']})。"
            )
        actual = matches.iloc[0]
        for column in ("销售数量", "成交单价", "商品营业额"):
            expected_number = pd.to_numeric(expected[column], errors="coerce")
            actual_number = pd.to_numeric(actual[column], errors="coerce")
            if pd.isna(expected_number) or pd.isna(actual_number) or abs(float(expected_number) - float(actual_number)) > 0.01:
                return False, f"Lazada 流水「{column}」回读不一致。"

    touched = expected_rows[["商品名称", "颜色"]].drop_duplicates()
    stock_columns = ["展示数量", "货柜数量", "储物间数量", "已售出数量", "总库存"]
    for _, key in touched.iterrows():
        expected_match = expected_stock[
            expected_stock["商品名称"].fillna("").astype(str).str.strip().eq(key["商品名称"])
            & expected_stock["颜色"].fillna("").astype(str).str.strip().eq(key["颜色"])
        ]
        actual_match = actual_stock[
            actual_stock["商品名称"].fillna("").astype(str).str.strip().eq(key["商品名称"])
            & actual_stock["颜色"].fillna("").astype(str).str.strip().eq(key["颜色"])
        ]
        if len(expected_match) != 1 or len(actual_match) != 1:
            return False, f"库存回读无法唯一匹配：{key['商品名称']} ({key['颜色']})。"
        for column in stock_columns:
            expected_number = to_int(expected_match.iloc[0][column])
            actual_number = to_int(actual_match.iloc[0][column])
            if expected_number != actual_number:
                return False, f"{key['商品名称']} ({key['颜色']}) 的「{column}」回读不一致。"
    return True, ""

if "sheet_versions" not in st.session_state:
    st.session_state.sheet_versions = {s: 0 for s in all_sheets}


def invalidate_data_cache(sheet_name=None):
    """
    清掉 Streamlit 的全局数据缓存。
    原因：st.cache_data 是跨 session 共享的；如果用户刷新页面后 sheet_versions 归零，
    可能重新读到旧的 version=0 缓存，造成新增销售/SKU/补货看起来"消失"。
    每次写入成功后清缓存，确保刷新/重新登录也能看到 Google Sheet 最新数据。
    """
    try:
        load_raw_data.clear()
    except Exception:
        try:
            st.cache_data.clear()
        except Exception:
            pass


@st.cache_resource(show_spinner=False)
def _get_google_worksheet_cached(sheet_name):
    # 缓存 worksheet 对象，避免每次 rerun 都先请求一次 worksheet metadata。
    return sh.worksheet(sheet_name)


def get_worksheet_cached(sheet_name):
    if erp_workbook is not None:
        return erp_workbook.worksheet(sheet_name)
    return _get_google_worksheet_cached(sheet_name)


@st.cache_data(ttl=900, show_spinner=False)
def load_raw_data(sheet_name, version):
    return _read_workbook_frame(sheet_name)


def _read_workbook_frame(sheet_name):
    last_error = None
    for attempt in range(3):
        try:
            worksheet = get_worksheet_cached(sheet_name)
            records = worksheet.get_all_records()
            if not records:
                return pd.DataFrame()
            return pd.DataFrame(records)
        except WorksheetNotFound:
            # 新表允许为空；保存时会自动创建
            return pd.DataFrame()
        except APIError as e:
            last_error = e
            msg = str(e)
            if '429' in msg or 'Quota exceeded' in msg or 'Read requests per minute' in msg:
                if attempt < 2:
                    pytime.sleep(2 + attempt * 3)
                    continue
                st.error(
                    f"🔴 Google Sheets 读取额度暂时超限。系统已自动重试但仍失败。"
                    f"请等 30-60 秒再刷新，不要连续猛点刷新。Sheet: {sheet_name}. Error: {e}"
                )
                st.stop()
            st.error(f"🔴 读取 {sheet_name} 失败，请检查 Google Sheet 权限。Error: {e}")
            st.stop()
        except Exception as e:
            last_error = e
            # 重要：不要把网络/API错误伪装成空表，否则下一次保存可能覆盖掉真实数据
            st.error(f"🔴 读取 {sheet_name} 失败，请刷新重试或检查 Google Sheet 权限。Error: {e}")
            st.stop()
    st.error(f"🔴 读取 {sheet_name} 失败。Error: {last_error}")
    st.stop()


def _normalize_daily_close_frame(frame, deduplicate=True):
    normalized = (
        frame.copy()
        if frame is not None
        else pd.DataFrame(columns=DAILY_CLOSE_COLS)
    )
    for col in DAILY_CLOSE_COLS:
        if col not in normalized.columns:
            normalized[col] = ""
    normalized = normalized[DAILY_CLOSE_COLS].fillna("").astype(str)
    normalized["报告日期"] = normalized["报告日期"].map(
        lambda value: (
            pd.to_datetime(value, errors="coerce").strftime("%Y/%m/%d")
            if not pd.isna(pd.to_datetime(value, errors="coerce"))
            else ""
        )
    )
    normalized["品类系统"] = normalized["品类系统"].str.strip()
    if deduplicate and not normalized.empty:
        normalized = normalized.drop_duplicates(
            subset=["报告日期", "品类系统"],
            keep="last",
        )
    return normalized.reset_index(drop=True)


def _daily_close_row_tuples(frame):
    normalized = _normalize_daily_close_frame(frame, deduplicate=False)
    return [
        tuple(row)
        for row in normalized[DAILY_CLOSE_COLS].values.tolist()
    ]


def _read_daily_close_records_uncached(worksheet_getter, deduplicate=True):
    try:
        worksheet = worksheet_getter()
    except WorksheetNotFound:
        return (
            pd.DataFrame(columns=DAILY_CLOSE_COLS),
            None,
            True,
            "",
        )
    except Exception:
        return (
            pd.DataFrame(columns=DAILY_CLOSE_COLS),
            None,
            False,
            "关店报告暂时无法读取，请稍后重试。",
        )

    try:
        records = worksheet.get_all_records()
        frame = _normalize_daily_close_frame(
            pd.DataFrame(records),
            deduplicate=deduplicate,
        )
        return frame, worksheet, True, ""
    except Exception:
        return (
            pd.DataFrame(columns=DAILY_CLOSE_COLS),
            worksheet,
            False,
            "关店报告暂时无法读取，请稍后重试。",
        )


def _ensure_daily_close_header(worksheet):
    try:
        header = worksheet.row_values(1)
    except Exception:
        return False
    if header == DAILY_CLOSE_COLS:
        return True
    if header:
        return False
    try:
        worksheet.update(
            values=[DAILY_CLOSE_COLS],
            range_name="A1",
        )
        confirmed_header = worksheet.row_values(1)
    except Exception:
        return False
    return confirmed_header == DAILY_CLOSE_COLS


@st.cache_data(ttl=120, show_spinner=False)
def load_daily_close_records_safe():
    try:
        frame, _, read_ok, error = _read_daily_close_records_uncached(
            lambda: sh.worksheet(DAILY_CLOSE_SHEET),
            deduplicate=True,
        )
        if not read_ok:
            return pd.DataFrame(columns=DAILY_CLOSE_COLS), error
        return frame, ""
    except Exception:
        return (
            pd.DataFrame(columns=DAILY_CLOSE_COLS),
            "关店报告暂时无法读取，请稍后重试。",
        )


def save_daily_close_records_safe(frame):
    pending = _normalize_daily_close_frame(frame, deduplicate=False)
    if pending.empty:
        return False, "没有可保存的关店报告。"
    pending_rows = _daily_close_row_tuples(pending)
    if any(not row[0] or not row[1] for row in pending_rows):
        return False, "报告日期和品类系统不能为空。"

    try:
        worksheet = sh.worksheet(DAILY_CLOSE_SHEET)
    except WorksheetNotFound:
        try:
            worksheet = sh.add_worksheet(
                title=DAILY_CLOSE_SHEET,
                rows="1000",
                cols=str(max(20, len(DAILY_CLOSE_COLS) + 5)),
            )
        except Exception:
            try:
                worksheet = sh.worksheet(DAILY_CLOSE_SHEET)
            except Exception:
                return False, "关店报告暂时无法保存，请稍后重试。"
    except Exception:
        return False, "关店报告暂时无法读取，请稍后重试。"

    if not _ensure_daily_close_header(worksheet):
        return False, "关店报告表头无法确认，未保存任何业务记录。"

    latest, _, read_ok, error = _read_daily_close_records_uncached(
        lambda: worksheet,
        deduplicate=False,
    )
    if not read_ok:
        return False, error

    current_latest = {}
    for row in _daily_close_row_tuples(latest):
        key = (row[0], row[1])
        if key[0] and key[1]:
            current_latest[key] = row
    rows_to_append = []
    for row in pending_rows:
        key = (row[0], row[1])
        if current_latest.get(key) == row:
            continue
        rows_to_append.append(list(row))
        current_latest[key] = row
    if not rows_to_append:
        return True, ""

    try:
        worksheet.append_rows(
            rows_to_append,
            value_input_option="USER_ENTERED",
        )
        load_daily_close_records_safe.clear()
        return True, ""
    except Exception:
        return False, "关店报告暂时无法保存，请稍后重试。"


def load_data(sheet_name, columns):
    ver = st.session_state.sheet_versions.get(sheet_name, 0)
    df = _read_workbook_frame(sheet_name) if erp_workbook is not None else load_raw_data(sheet_name, ver)
    if df.empty:
        df = pd.DataFrame(columns=columns)
    for col in columns:
        if col not in df.columns: 
            df[col] = "" 
    return df[columns]


def _load_employee_permissions_uncached_safe():
    try:
        worksheet = sh.worksheet(EMP_SHEET)
        records = worksheet.get_all_records()
    except Exception:
        return (
            pd.DataFrame(columns=EMP_COLS),
            "员工权限暂时无法确认，请稍后重试或联系管理员。",
        )

    try:
        frame = (
            pd.DataFrame(records)
            if records
            else pd.DataFrame(columns=EMP_COLS)
        )
        for col in EMP_COLS:
            if col not in frame.columns:
                frame[col] = ""
        frame = frame[EMP_COLS].copy()
        frame["状态"] = (
            frame["状态"]
            .fillna("")
            .astype(str)
            .str.strip()
            .replace({"0": "", "nan": ""})
            .replace("", "在职")
        )
        frame[SYSTEM_PERMISSION_COL] = (
            frame[SYSTEM_PERMISSION_COL]
            .fillna("")
            .astype(str)
            .str.strip()
            .replace({"0": "", "nan": ""})
            .replace(
                "",
                CATEGORY_SYSTEMS[DEFAULT_CATEGORY_SYSTEM]["label"],
            )
        )
        frame["登录密码"] = (
            frame["登录密码"]
            .fillna("")
            .astype(str)
            .replace({"0": "", "nan": ""})
        )
        if not frame.empty:
            formatted_dates = pd.to_datetime(
                frame["入职日期"],
                errors="coerce",
            ).dt.strftime("%Y/%m/%d")
            frame["入职日期"] = formatted_dates.fillna("")
        return frame, ""
    except Exception:
        return (
            pd.DataFrame(columns=EMP_COLS),
            "员工权限暂时无法确认，请稍后重试或联系管理员。",
        )


@st.cache_data(ttl=30, show_spinner=False)
def load_employee_permissions_safe():
    return _load_employee_permissions_uncached_safe()


def _resolve_employee_close_access(
    employee_frame,
    current_user,
    session_systems,
):
    user_key = str(current_user or "").strip().casefold()
    frame = (
        employee_frame.copy()
        if employee_frame is not None
        else pd.DataFrame(columns=EMP_COLS)
    )
    if "员工姓名" not in frame.columns or not user_key:
        return [], "当前员工账号无法确认，请联系管理员。"

    matching_rows = frame[
        frame["员工姓名"]
        .fillna("")
        .astype(str)
        .str.strip()
        .str.casefold()
        .eq(user_key)
    ]
    if len(matching_rows) != 1:
        if len(matching_rows) > 1:
            return [], "检测到同名员工账号，请联系管理员处理后再使用关店报告。"
        return [], "当前员工账号无法确认，请联系管理员。"

    employee_row = matching_rows.iloc[0]
    if str(employee_row.get("状态", "")).strip() == "离职":
        return [], "当前员工账号已停用，请联系管理员。"

    safe_session_systems = [
        system_key
        for system_key in (session_systems or [])
        if system_key in CATEGORY_SYSTEMS
    ]
    permission_value = employee_row.get(SYSTEM_PERMISSION_COL, "")
    allowed = [
        system_key
        for system_key in safe_session_systems
        if employee_has_system_access(permission_value, system_key)
    ]
    if not allowed:
        return [], "当前账号没有可使用的品类权限，请联系管理员。"
    return allowed, ""


def _sheet_column_letter(column_number):
    column_number = int(column_number)
    if column_number < 1:
        raise ValueError("列号必须大于 0")
    letters = ""
    while column_number:
        column_number, remainder = divmod(column_number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _save_lazada_sales_frames(
    stock_df,
    lazada_df,
    spreadsheet=None,
    worksheet_getter=None,
    version_state=None,
    cache_invalidator=None,
    write_guard=None,
):
    if write_guard is not None:
        write_guard("Stock")
    spreadsheet = sh if spreadsheet is None else spreadsheet
    worksheet_getter = (
        get_worksheet_cached if worksheet_getter is None else worksheet_getter
    )
    version_state = (
        st.session_state.sheet_versions
        if version_state is None
        else version_state
    )
    cache_invalidator = (
        invalidate_data_cache
        if cache_invalidator is None
        else cache_invalidator
    )
    frames = [("Stock", stock_df), (LAZADA_SHEET, lazada_df)]
    batch_data = []
    worksheet_rows = []
    for sheet_name, frame in frames:
        try:
            worksheet = worksheet_getter(sheet_name)
        except WorksheetNotFound:
            worksheet = spreadsheet.add_worksheet(
                title=sheet_name,
                rows="1000",
                cols=str(max(20, len(frame.columns) + 5)),
            )
        safe_frame = frame.fillna("").astype(str)
        if sheet_name == LAZADA_SHEET and "Lazada订单号" in safe_frame.columns:
            safe_frame["Lazada订单号"] = safe_frame["Lazada订单号"].map(
                lambda value: (
                    value
                    if not value or value.startswith("'")
                    else f"'{value}"
                )
            )
        values = [safe_frame.columns.tolist()] + safe_frame.values.tolist()
        required_rows = max(1000, len(values) + 100)
        required_cols = max(20, len(safe_frame.columns) + 5)
        if worksheet.row_count < required_rows or worksheet.col_count < required_cols:
            worksheet.resize(
                rows=max(worksheet.row_count, required_rows),
                cols=max(worksheet.col_count, required_cols),
            )
        escaped_title = str(worksheet.title).replace("'", "''")
        last_column = _sheet_column_letter(len(safe_frame.columns))
        batch_data.append({
            "range": f"'{escaped_title}'!A1:{last_column}{len(values)}",
            "majorDimension": "ROWS",
            "values": values,
        })
        worksheet_rows.append((worksheet, len(values) + 1))

    spreadsheet.values_batch_update(
        {"valueInputOption": "USER_ENTERED", "data": batch_data}
    )
    for worksheet, first_unused_row in worksheet_rows:
        if worksheet.row_count >= first_unused_row:
            worksheet.batch_clear(
                [f"A{first_unused_row}:ZZ{worksheet.row_count}"]
            )
    for sheet_name, _ in frames:
        version_state[sheet_name] = version_state.get(sheet_name, 0) + 1
        cache_invalidator(sheet_name)


def _save_bulk_inventory_frames(
    stock_df,
    restock_df,
    stock_sheet,
    restock_sheet,
    spreadsheet=None,
    worksheet_getter=None,
    version_state=None,
    cache_invalidator=None,
    write_guard=None,
):
    if write_guard is not None:
        write_guard(stock_sheet)
        write_guard(restock_sheet)
    spreadsheet = sh if spreadsheet is None else spreadsheet
    worksheet_getter = (
        get_worksheet_cached if worksheet_getter is None else worksheet_getter
    )
    version_state = (
        st.session_state.sheet_versions
        if version_state is None
        else version_state
    )
    cache_invalidator = (
        invalidate_data_cache
        if cache_invalidator is None
        else cache_invalidator
    )

    frames = [(stock_sheet, stock_df), (restock_sheet, restock_df)]
    batch_data = []
    for sheet_name, frame in frames:
        try:
            worksheet = worksheet_getter(sheet_name)
        except WorksheetNotFound:
            worksheet = spreadsheet.add_worksheet(
                title=sheet_name, rows="1000", cols=str(max(20, len(frame.columns) + 5))
            )
        safe_frame = frame.fillna("").astype(str)
        values = [safe_frame.columns.tolist()] + safe_frame.values.tolist()
        required_rows = max(1000, len(values) + 100)
        required_cols = max(20, len(safe_frame.columns) + 5)
        if (
            worksheet.row_count < required_rows
            or worksheet.col_count < required_cols
        ):
            worksheet.resize(
                rows=max(worksheet.row_count, required_rows),
                cols=max(worksheet.col_count, required_cols),
            )
        escaped_title = str(worksheet.title).replace("'", "''")
        last_column = _sheet_column_letter(len(safe_frame.columns))
        batch_data.append(
            {
                "range": f"'{escaped_title}'!A1:{last_column}{len(values)}",
                "majorDimension": "ROWS",
                "values": values,
            }
        )

    spreadsheet.values_batch_update(
        {"valueInputOption": "USER_ENTERED", "data": batch_data}
    )
    for sheet_name, _ in frames:
        version_state[sheet_name] = version_state.get(sheet_name, 0) + 1
        cache_invalidator(sheet_name)


def _assert_legacy_sheet_write_allowed(sheet_name):
    if sheet_name not in set(resolve_system_sheets('titanium').values()):
        return
    try:
        rows = sh.worksheet(SYSTEM_SETTINGS_SHEET).get_all_records()
    except WorksheetNotFound:
        rows = []
    except Exception as error:
        raise RuntimeError('无法确认旧钛杯系统状态，已停止写入。') from error
    if not legacy_write_allowed(sheet_name, rows):
        raise PermissionError('旧钛杯系统已暂停运营，不能修改其库存或销售。')


def save_data(df, sheet_name):
    _assert_legacy_sheet_write_allowed(sheet_name)
    try:
        worksheet = get_worksheet_cached(sheet_name)
    except WorksheetNotFound:
        worksheet = sh.add_worksheet(title=sheet_name, rows="1000", cols="20")

    df_safe = df.fillna("").astype(str)
    data_to_upload = [df_safe.columns.values.tolist()] + df_safe.values.tolist()

    try:
        # 先扩容再写入；绝对不要先 worksheet.clear()，否则网络中断会留下空表
        if erp_workbook is not None:
            worksheet.replace(protect_staff_rows(data_to_upload) if sheet_name == EMP_SHEET else data_to_upload)
        else:
            min_rows = max(1000, len(data_to_upload) + 100)
            min_cols = max(20, len(df_safe.columns) + 5)
            if worksheet.row_count < min_rows or worksheet.col_count < min_cols:
                worksheet.resize(rows=max(worksheet.row_count, min_rows), cols=max(worksheet.col_count, min_cols))
            worksheet.update(values=data_to_upload, range_name='A1')
            next_row = len(data_to_upload) + 1
            if worksheet.row_count >= next_row:
                worksheet.batch_clear([f"A{next_row}:ZZ{worksheet.row_count}"])

        # 写入成功后必须清掉全局 cache。否则刷新页面后新 session 的 sheet_versions 会回到 0，
        # 可能命中旧的 load_raw_data(sheet_name, 0) 缓存，导致新销售/SKU/补货看起来消失。
        st.session_state.sheet_versions[sheet_name] = st.session_state.sheet_versions.get(sheet_name, 0) + 1
        invalidate_data_cache(sheet_name)
        if sheet_name == EMP_SHEET:
            try:
                load_employee_permissions_safe.clear()
            except Exception:
                pass
    except Exception as e:
        st.error(f"🔴 保存 {sheet_name} 失败，数据没有被清空。请检查网络/Google Sheet权限后重试。Error: {e}")
        st.stop()

def clean_date_col(df, col_name):
    if not df.empty and col_name in df.columns:
        formatted = pd.to_datetime(df[col_name], errors='coerce').dt.strftime('%Y/%m/%d')
        df[col_name] = formatted.fillna('')
    return df

def load_safe_sales():
    df = clean_date_col(load_data(SALES_SHEET, SALES_COLS), '日期')
    if not df.empty:
        df['订单号'] = df['订单号'].fillna('').astype(str).replace('0', '历史单').replace('', '历史单').replace('nan', '历史单')
        if '收银员' not in df.columns:
            df['收银员'] = '店长/历史'
        else:
            df['收银员'] = df['收银员'].fillna('').astype(str).replace('0', '店长/历史').replace('', '店长/历史').replace('nan', '店长/历史')
    return df


def load_sales_sheet(sheet_name):
    df = clean_date_col(load_data(sheet_name, SALES_COLS), '日期')
    if not df.empty:
        df['订单号'] = df['订单号'].fillna('').astype(str).replace('0', '历史单').replace('', '历史单').replace('nan', '历史单')
        if '收银员' not in df.columns:
            df['收银员'] = '店长/历史'
        else:
            df['收银员'] = df['收银员'].fillna('').astype(str).replace('0', '店长/历史').replace('', '店长/历史').replace('nan', '店长/历史')
    return df


def _read_close_source_sheet_safe(sheet_name, columns):
    empty = pd.DataFrame(columns=columns)
    try:
        worksheet = sh.worksheet(sheet_name)
    except WorksheetNotFound:
        return empty, ""
    except Exception:
        return empty, "关店经营数据暂时无法读取，请稍后重试。"

    try:
        records = worksheet.get_all_records()
        frame = pd.DataFrame(records) if records else empty.copy()
        for col in columns:
            if col not in frame.columns:
                frame[col] = ""
        return frame[columns].copy(), ""
    except Exception:
        return empty, "关店经营数据暂时无法读取，请稍后重试。"


def load_category_close_data_safe(system_key):
    sheets = resolve_system_sheets(system_key)
    source_specs = {
        "stock": (sheets["stock"], STOCK_COLS),
        "sales": (sheets["sales"], SALES_COLS),
        "restock": (sheets["restock"], RESTOCK_COLS),
    }
    data = {}
    source_error = ""
    for source_key, (sheet_name, columns) in source_specs.items():
        frame, error = _read_close_source_sheet_safe(sheet_name, columns)
        data[source_key] = frame
        if error:
            source_error = error

    if source_error:
        return {
            "stock": pd.DataFrame(columns=STOCK_COLS),
            "sales": pd.DataFrame(columns=SALES_COLS),
            "restock": pd.DataFrame(columns=RESTOCK_COLS),
        }, source_error

    sales = data["sales"].copy()
    if not sales.empty:
        formatted_sales_dates = pd.to_datetime(
            sales["日期"],
            errors="coerce",
        ).dt.strftime("%Y/%m/%d")
        sales["日期"] = formatted_sales_dates.fillna("")
        sales["订单号"] = (
            sales["订单号"]
            .fillna("")
            .astype(str)
            .replace({"0": "历史单", "": "历史单", "nan": "历史单"})
        )
        sales["收银员"] = (
            sales["收银员"]
            .fillna("")
            .astype(str)
            .replace(
                {
                    "0": "店长/历史",
                    "": "店长/历史",
                    "nan": "店长/历史",
                }
            )
        )
    data["sales"] = sales

    restock = data["restock"].copy()
    if not restock.empty:
        formatted_restock_dates = pd.to_datetime(
            restock["记录日期"],
            errors="coerce",
        ).dt.strftime("%Y/%m/%d")
        restock["记录日期"] = formatted_restock_dates.fillna("")
    data["restock"] = restock
    return data, ""


def load_category_close_data(system_key, force_refresh=False):
    sheets = resolve_system_sheets(system_key)
    if force_refresh:
        for key in ("stock", "sales", "restock"):
            sheet_name = sheets[key]
            st.session_state.sheet_versions[sheet_name] = (
                st.session_state.sheet_versions.get(sheet_name, 0) + 1
            )
    return {
        "stock": load_data(sheets["stock"], STOCK_COLS),
        "sales": load_sales_sheet(sheets["sales"]),
        "restock": clean_date_col(
            load_data(sheets["restock"], RESTOCK_COLS),
            "记录日期",
        ),
    }


def load_safe_emp():
    df = clean_date_col(load_data(EMP_SHEET, EMP_COLS), '入职日期') 
    if not df.empty:
        df['状态'] = df['状态'].fillna('').astype(str).replace('0', '在职').replace('', '在职').replace('nan', '在职')
        df['登录密码'] = df['登录密码'].fillna('').astype(str).replace('0', '').replace('nan', '')
        df[SYSTEM_PERMISSION_COL] = df[SYSTEM_PERMISSION_COL].fillna('').astype(str).replace('0', '').replace('nan', '')
        df[SYSTEM_PERMISSION_COL] = df[SYSTEM_PERMISSION_COL].replace('', CATEGORY_SYSTEMS[DEFAULT_CATEGORY_SYSTEM]["label"])
    return df

def JIT_fetch(sheets_to_fetch):
    # 写入/结账前需要取最新数据，但不能 load_raw_data.clear() 清空所有表缓存。
    # 这里只让本次真正需要的表失效，避免触发 Google Sheets per-minute read quota。
    for s_name in sheets_to_fetch:
        st.session_state.sheet_versions[s_name] = st.session_state.sheet_versions.get(s_name, 0) + 1
    if erp_workbook is not None:
        try:
            erp_workbook.prefetch(sheets_to_fetch, refresh=True)
        except WorkbookUnavailable as error:
            st.error(str(error))
            st.stop()

    res = {}
    if STOCK_SHEET in sheets_to_fetch: res[STOCK_SHEET] = load_data(STOCK_SHEET, STOCK_COLS)
    if SALES_SHEET in sheets_to_fetch: res[SALES_SHEET] = load_safe_sales()
    if RESTOCK_SHEET in sheets_to_fetch: res[RESTOCK_SHEET] = clean_date_col(load_data(RESTOCK_SHEET, RESTOCK_COLS), '记录日期')
    if B2B_SHEET in sheets_to_fetch: res[B2B_SHEET] = clean_date_col(clean_date_col(load_data(B2B_SHEET, B2B_COLS), '创建日期'), '约定交期')
    if FEEDBACK_SHEET in sheets_to_fetch: res[FEEDBACK_SHEET] = clean_date_col(load_data(FEEDBACK_SHEET, FEEDBACK_COLS), '反馈日期')
    if EMP_SHEET in sheets_to_fetch: res[EMP_SHEET] = load_safe_emp()
    if ATT_SHEET in sheets_to_fetch: res[ATT_SHEET] = clean_date_col(load_data(ATT_SHEET, ATT_COLS), '日期')
    if STAFF_PURCHASE_SHEET in sheets_to_fetch: res[STAFF_PURCHASE_SHEET] = clean_date_col(load_data(STAFF_PURCHASE_SHEET, STAFF_PURCHASE_COLS), '日期')
    if TRAFFIC_SHEET in sheets_to_fetch: res[TRAFFIC_SHEET] = clean_date_col(load_data(TRAFFIC_SHEET, TRAFFIC_COLS), '日期')
    if CAMP_SHEET in sheets_to_fetch: res[CAMP_SHEET] = clean_date_col(clean_date_col(load_data(CAMP_SHEET, CAMP_COLS), '开始日期'), '结束日期')
    if INVENTORY_SNAPSHOT_SHEET in sheets_to_fetch:
        res[INVENTORY_SNAPSHOT_SHEET] = clean_date_col(clean_date_col(clean_date_col(load_data(INVENTORY_SNAPSHOT_SHEET, INVENTORY_SNAPSHOT_COLS), '开始日期'), '结束日期'), '快照日期')
    if LAZADA_SHEET in sheets_to_fetch:
        res[LAZADA_SHEET] = clean_date_col(
            load_data(LAZADA_SHEET, LAZADA_COLS), '日期'
        )
    if PRODUCT_CATEGORY_SHEET in sheets_to_fetch:
        res[PRODUCT_CATEGORY_SHEET] = load_data(
            PRODUCT_CATEGORY_SHEET, PRODUCT_CATEGORY_COLS
        )
    if MARKET_INSIGHT_SHEET in sheets_to_fetch:
        res[MARKET_INSIGHT_SHEET] = load_data(
            MARKET_INSIGHT_SHEET, MARKET_INSIGHT_COLS
        )
    return res

@st.cache_data(show_spinner=False)
def convert_df_to_csv(df):
    return df.to_csv(index=False).encode('utf-8-sig')

# 登录页只需要 Employee 表。不要在登录前一次性读取所有 Sheet，否则刷新/多人打开会很容易触发 429。
df_stock = pd.DataFrame(columns=STOCK_COLS)
df_sales = pd.DataFrame(columns=SALES_COLS)
df_employee = load_safe_emp()
df_system_settings = load_data(SYSTEM_SETTINGS_SHEET, SYSTEM_SETTINGS_COLS)
LEGACY_TITANIUM_PAUSED = system_operating_state(df_system_settings, 'titanium') == '暂停'
ACTIVE_SYSTEM_PAUSED = system_operating_state(df_system_settings, ACTIVE_CATEGORY_SYSTEM) == '暂停'
df_attendance = pd.DataFrame(columns=ATT_COLS)
df_staff_purchase = pd.DataFrame(columns=STAFF_PURCHASE_COLS)
df_b2b = pd.DataFrame(columns=B2B_COLS)
df_feedback = pd.DataFrame(columns=FEEDBACK_COLS)
df_restock = pd.DataFrame(columns=RESTOCK_COLS)
df_traffic = pd.DataFrame(columns=TRAFFIC_COLS)
df_campaign = pd.DataFrame(columns=CAMP_COLS)
df_lazada_sales = pd.DataFrame(columns=LAZADA_COLS)
df_market_insights = pd.DataFrame(columns=MARKET_INSIGHT_COLS)

if "stock_reset_key" not in st.session_state: st.session_state.stock_reset_key = 0
if "sales_reset_key" not in st.session_state: st.session_state.sales_reset_key = 0
if "emp_reset_key" not in st.session_state: st.session_state.emp_reset_key = 0
if "att_reset_key" not in st.session_state: st.session_state.att_reset_key = 0 
if "staff_purchase_reset_key" not in st.session_state: st.session_state.staff_purchase_reset_key = 0
if "b2b_reset_key" not in st.session_state: st.session_state.b2b_reset_key = 0 
if "fb_reset_key" not in st.session_state: st.session_state.fb_reset_key = 0 
if "camp_reset_key" not in st.session_state: st.session_state.camp_reset_key = 0
if "lazada_reset_key" not in st.session_state: st.session_state.lazada_reset_key = 0
if "admin_page" not in st.session_state: st.session_state.admin_page = "main"

def clear_stock(): st.session_state.stock_reset_key += 1
def clear_sales(): st.session_state.sales_reset_key += 1
def clear_emp(): st.session_state.emp_reset_key += 1
def clear_att(): st.session_state.att_reset_key += 1
def clear_staff_purchase(): st.session_state.staff_purchase_reset_key += 1
def clear_b2b(): st.session_state.b2b_reset_key += 1
def clear_fb(): st.session_state.fb_reset_key += 1
def clear_campaign(): st.session_state.camp_reset_key += 1

manager_password = "" if manager_identity is not None else "taka888"

# 🚀 门禁系统角色解析
# 说明：Streamlit 的 session_state 在浏览器硬刷新/手机后台恢复时可能重置。
# 为了避免一刷新就掉回登录页，这里用 URL query params 保存一个轻量登录 token。
# token 会绑定角色、用户名和当前密码/PIN；员工改 PIN 后旧链接自动失效。
AUTH_SALT = "taka-retail-login-v2"

def _qp_get(name, default=""):
    try:
        val = st.query_params.get(name, default)
        if isinstance(val, list):
            return val[0] if val else default
        return default if val is None else str(val)
    except Exception:
        return default

def _auth_digest(role, user, secret, expiry=""):
    raw = f"{AUTH_SALT}|{role}|{user}|{secret}"
    if erp_workbook is not None:
        return expiry + "." + hmac.digest(config["session_signing_key"].encode(), f"{raw}|{expiry}".encode(), "sha256").hex()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def make_auth_token(role, user, expiry=""):
    role = str(role).strip()
    user = str(user).strip()
    if role == "admin":
        if manager_identity is not None:
            return None
        return _auth_digest("admin", "店长", manager_password, expiry)

    if role in ["employee", "supplier", "showcase", "jewel"] and not df_employee.empty:
        emp_matches = df_employee[df_employee['员工姓名'].fillna('').astype(str).str.strip() == user]
        if emp_matches.empty:
            return None
        emp_row_for_token = emp_matches.iloc[0]
        if str(emp_row_for_token.get('状态', '')).strip() == '离职':
            return None
        expected_role = _resolve_person_role(emp_row_for_token.get('职位', ''))
        if expected_role != role:
            return None
        pin_secret = str(emp_row_for_token.get('登录密码', '')).strip()
        if pin_secret == "":
            return None
        return _auth_digest(role, user, pin_secret, expiry)
    return None

def restore_login_from_url():
    role = _qp_get("role")
    user = _qp_get("user", "店长" if role == "admin" else "")
    token = _qp_get("auth")
    if not role or not token:
        return False

    if role == "admin":
        user = "店长"
    elif role not in ["employee", "supplier", "showcase", "jewel"] or not user:
        return False

    expiry = ""
    if erp_workbook is not None:
        expiry = token.partition(".")[0]
        if len(expiry) != 10 or not expiry.isascii() or not expiry.isdecimal():
            return False
        now = int(pytime.time())
        if not now <= int(expiry) <= now + 12 * 60 * 60:
            return False
    expected_token = make_auth_token(role, user, expiry)
    if expected_token and hmac.compare_digest(str(token), str(expected_token)):
        st.session_state.role = role
        st.session_state.current_user = user
        if role in ["employee", "supplier", "showcase", "jewel"] and not df_employee.empty:
            emp_matches = df_employee[df_employee['员工姓名'].fillna('').astype(str).str.strip() == user]
            if not emp_matches.empty:
                if role not in ["showcase", "jewel"] and apply_employee_system_access(emp_matches.iloc[0]):
                    st.session_state._category_restore_needs_rerun = True
        return True
    return False

def persist_login_to_url(role, user):
    expiry = str(int(pytime.time()) + 12 * 60 * 60) if erp_workbook is not None else ""
    token = make_auth_token(role, user, expiry)
    if token:
        st.query_params["role"] = role
        st.query_params["user"] = user
        st.query_params["auth"] = token

def apply_employee_system_access(emp_row):
    allowed_systems = filter_operating_systems(
        parse_allowed_systems(emp_row.get(SYSTEM_PERMISSION_COL, "")), df_system_settings
    )
    st.session_state.allowed_category_systems = allowed_systems
    if not allowed_systems:
        return False
    chosen_system = choose_employee_default_system(allowed_systems)
    return update_category_system_state(st.session_state, chosen_system or allowed_systems[0])

if "role" not in st.session_state:
    if not restore_login_from_url():
        st.session_state.role = None
        st.session_state.current_user = None

if st.session_state.pop("_category_restore_needs_rerun", False):
    st.rerun()

# 日期筛选已改为各看板独立选择，不再使用侧边栏全局档期。

# ================= 🚀 侧边栏 =================
use_quick_workspace = False
if requested_surface := st.session_state.pop("retail_surface_next", None):
    st.session_state.retail_surface = requested_surface
with st.sidebar:
    quick_sidebar = (erp_workbook is not None and hasattr(st.components, "v2")
                      and st.session_state.role in {"admin", "employee"}
                      and st.session_state.get("retail_surface", "quick") == "quick")
    if quick_sidebar:
        st.markdown('<div class="taka-side-brand"><span>T</span><strong>TAKA</strong></div>', unsafe_allow_html=True)
    else:
        st.header(t("🔐 系统门禁", "🔐 System Access"))
    
    if st.session_state.role is not None:
        if st.session_state.role == "admin": user_emoji = "👑"
        elif st.session_state.role == "supplier": user_emoji = "🏭"
        elif st.session_state.role == "showcase": user_emoji = "📊"
        elif st.session_state.role == "jewel": user_emoji = "🏢"
        else: user_emoji = "🧑‍💼"
        
        if quick_sidebar:
            st.caption(st.session_state.current_user)
        else:
            st.success(t(f"{user_emoji} 欢迎回来：{st.session_state.current_user}", f"{user_emoji} Welcome back: {st.session_state.current_user}"))
            st.caption(t(f"当前系统：{ACTIVE_SYSTEM_CONFIG['label']}{'（旧品牌）' if ACTIVE_CATEGORY_SYSTEM == 'titanium' else ''}", f"Current system: {ACTIVE_SYSTEM_CONFIG['label']}"))
        
        logout_label = t("退出账号", "Sign out") if quick_sidebar else t("🚪 退出系统 (交接班)", "🚪 Logout (Handover)")
        if st.button(logout_label, use_container_width=True):
            st.session_state.role = None
            st.session_state.current_user = None
            st.session_state.allowed_category_systems = []
            st.session_state.pop("employee_daily_close_snapshot", None)
            st.session_state.pop("employee_daily_close_flash", None)
            st.query_params.clear()
            st.rerun()
            
        is_admin = (st.session_state.role == "admin")
        if erp_workbook is not None and hasattr(st.components, "v2") and st.session_state.role in {"admin", "employee"}:
            surfaces = {"quick": t("零售工作台", "Retail workbench"),
                        "full": t("完整后台" if is_admin else "完整员工功能", "Full workspace")}
            use_quick_workspace = st.selectbox(t("工作台", "Workspace"), list(surfaces),
                                               format_func=surfaces.get, key="retail_surface") == "quick"
            if use_quick_workspace:
                language = st.selectbox("Language / 语言", ["cn", "en"],
                                        index=0 if st.session_state.lang == "cn" else 1,
                                        format_func={"cn": "中文", "en": "English"}.get, key="quick_workbench_language")
                if language != st.session_state.lang:
                    st.session_state.lang = language
                    st.rerun()
        
        if not use_quick_workspace:
            st.divider()

        if is_admin and not use_quick_workspace:
            system_keys = list(CATEGORY_SYSTEMS.keys())
            system_labels = [CATEGORY_SYSTEMS[key]["label"] + ("（旧品牌·已暂停）" if key == 'titanium' and LEGACY_TITANIUM_PAUSED else "（旧品牌）" if key == 'titanium' else "") for key in system_keys]
            current_idx = system_keys.index(ACTIVE_CATEGORY_SYSTEM) if ACTIVE_CATEGORY_SYSTEM in system_keys else 0
            selected_label = st.radio("当前系统", system_labels, index=current_idx, key="admin_category_system_selector")
            selected_key = system_keys[system_labels.index(selected_label)]
            if selected_key != st.session_state.get("current_category_system", DEFAULT_CATEGORY_SYSTEM):
                update_category_system_state(st.session_state, selected_key)
                st.rerun()
        if is_admin and not use_quick_workspace:
            if ACTIVE_CATEGORY_SYSTEM == 'titanium':
                with st.expander('旧钛杯运营状态', expanded=ACTIVE_SYSTEM_PAUSED):
                    st.info('当前已暂停，可查历史但不能写入。' if ACTIVE_SYSTEM_PAUSED else '当前仍在运营；确认暂停后将关闭旧品牌写入。')
                    confirm_state = st.checkbox('确认切换旧品牌运营状态', key='confirm_legacy_state')
                    if st.button('恢复旧品牌运营' if ACTIVE_SYSTEM_PAUSED else '暂停旧品牌运营',
                                 disabled=not confirm_state, use_container_width=True):
                        st.session_state.sheet_versions[SYSTEM_SETTINGS_SHEET] = st.session_state.sheet_versions.get(SYSTEM_SETTINGS_SHEET, 0) + 1
                        latest_settings = load_data(SYSTEM_SETTINGS_SHEET, SYSTEM_SETTINGS_COLS)
                        if (system_operating_state(latest_settings, 'titanium') == '暂停') != ACTIVE_SYSTEM_PAUSED:
                            st.error('旧品牌状态刚被其他页面修改，请刷新后再试。')
                        else:
                            latest_settings = latest_settings[latest_settings['系统键'].astype(str).str.strip().ne('titanium')].reset_index(drop=True)
                            latest_settings.loc[len(latest_settings)] = ['titanium', '运营中' if ACTIVE_SYSTEM_PAUSED else '暂停', datetime.now().strftime('%Y/%m/%d %H:%M:%S')]
                            save_data(latest_settings, SYSTEM_SETTINGS_SHEET)
                            st.rerun()
                    staff_roles = {'店长', '全职店员', '兼职店员', '实习生'}
                    migration_candidates = df_employee.loc[
                        df_employee['职位'].isin(staff_roles)
                        & df_employee['状态'].ne('离职')
                        & df_employee[SYSTEM_PERMISSION_COL].map(lambda value: 'titanium' in parse_allowed_systems(value) and 'titanium_new' not in parse_allowed_systems(value))
                    ]
                    if not migration_candidates.empty:
                        st.caption(f"可授权新钛杯的现有店员：{', '.join(migration_candidates['员工姓名'].astype(str))}")
                        confirm_grant = st.checkbox('确认给上列店员增加新钛杯权限', key='confirm_new_titanium_staff')
                        if st.button('批量增加新钛杯权限', disabled=not confirm_grant, use_container_width=True):
                            fresh_emp = JIT_fetch([EMP_SHEET])[EMP_SHEET]
                            changed_names = set()
                            for row_idx, row in fresh_emp.iterrows():
                                name = str(row.get('员工姓名', '')).strip()
                                if (name in set(migration_candidates['员工姓名'].astype(str))
                                        and str(row.get('职位', '')) in staff_roles
                                        and str(row.get('状态', '')) != '离职'
                                        and 'titanium' in parse_allowed_systems(row.get(SYSTEM_PERMISSION_COL, ''))
                                        and 'titanium_new' not in parse_allowed_systems(row.get(SYSTEM_PERMISSION_COL, ''))):
                                    fresh_emp.at[row_idx, SYSTEM_PERMISSION_COL] = grant_new_titanium_permission(row[SYSTEM_PERMISSION_COL])
                                    changed_names.add(name)
                            if changed_names:
                                save_data(fresh_emp, EMP_SHEET)
                                verified = JIT_fetch([EMP_SHEET])[EMP_SHEET]
                                verified_names = {str(row['员工姓名']).strip() for _, row in verified.iterrows()
                                                  if 'titanium_new' in parse_allowed_systems(row.get(SYSTEM_PERMISSION_COL, ''))}
                                if changed_names <= verified_names:
                                    st.success(f'已为 {len(changed_names)} 位店员增加新钛杯权限。')
                                    st.rerun()
                                else:
                                    st.error('权限回读未通过，请刷新核对后再试。')
            st.divider()
            st.header("🛠️ 核心管理")
            if st.button("📤 批量建档 / 入库", use_container_width=True, disabled=ACTIVE_SYSTEM_PAUSED):
                st.session_state.admin_page = "bulk_inventory"
                st.rerun()
            st.download_button(
                "⬇️ 下载入库模板",
                data=_build_bulk_inventory_template_bytes(),
                file_name="Taka_批量入库模板.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
                disabled=ACTIVE_SYSTEM_PAUSED,
                key="sidebar_bulk_inventory_template",
            )
            with st.expander("➕ 新增产品建档 (Add SKU)"):
                if ACTIVE_SYSTEM_PAUSED:
                    st.warning('旧品牌已暂停，建档提交已禁用。')
                try:
                    new_sku_fx_quote = _fetch_daily_cny_per_sgd()
                    new_sku_default_fx_rate = round(
                        float(new_sku_fx_quote["rate"]), 4
                    )
                    st.caption(
                        f"当前参考汇率：1 SGD = {new_sku_default_fx_rate:.4f} CNY "
                        f"（ECB {new_sku_fx_quote['date']}）。建档时可修改。"
                    )
                except Exception:
                    new_sku_default_fx_rate = 5.3000
                    st.warning(
                        "暂时无法获取 ECB 当日汇率，已填入备用汇率 5.3000。"
                        "请按实际结算汇率修改。"
                    )
                with st.form("new_sku"):
                    n_name = st.text_input("产品名称")
                    n_color = st.text_input("颜色")
                    c1, c2 = st.columns(2)
                    n_rmb_cost = c1.number_input(
                        "人民币进价 CNY",
                        min_value=0.0,
                        value=0.0,
                        format="%.2f",
                        help="填写后会优先按右侧汇率自动换算新币进价。",
                    )
                    n_fx_rate = c2.number_input(
                        "换算汇率（1 SGD = CNY）",
                        min_value=0.0001,
                        value=float(new_sku_default_fx_rate),
                        step=0.0001,
                        format="%.4f",
                        help="默认为 ECB 参考汇率，可改为银行或厂商实际结算汇率。",
                    )
                    c3, c4, c5 = st.columns(3)
                    n_cost = c3.number_input(
                        "新币进价 SGD（CNY 留空时使用）",
                        min_value=0.0,
                        value=0.0,
                        format="%.2f",
                    )
                    n_price = c4.number_input("售价", min_value=0.0, format="%.2f")
                    n_expect = c5.number_input("应收", min_value=0.0)
                    i1, i2, i3, i4 = st.columns(4)
                    n_disp = i1.number_input("展示", min_value=0.0)
                    n_shelf = i2.number_input("货柜", min_value=0.0)
                    n_stor = i3.number_input("储物", min_value=0.0)
                    n_dmg = i4.number_input("坏货", min_value=0.0)
                    st.caption(
                        "填写人民币进价时，系统会在确认建档时自动计算并锁定新币进价。"
                    )
                    if st.form_submit_button("确认建档", disabled=ACTIVE_SYSTEM_PAUSED):
                        if n_name and n_color:
                            try:
                                resolved_n_cost = (
                                    _convert_cny_to_sgd_cost(n_rmb_cost, n_fx_rate)
                                    if n_rmb_cost > 0
                                    else round(float(n_cost), 2)
                                )
                            except ValueError as new_sku_cost_error:
                                st.error(str(new_sku_cost_error))
                            else:
                                fresh = JIT_fetch([STOCK_SHEET, RESTOCK_SHEET])
                                latest_stock, latest_restock = fresh[STOCK_SHEET], fresh[RESTOCK_SHEET]
                                total = n_disp + n_shelf + n_stor
                                stored_rmb_cost = round(float(n_rmb_cost), 2) if n_rmb_cost > 0 else ""
                                new_r = pd.DataFrame([[n_name, n_color, resolved_n_cost, stored_rmb_cost, n_price, n_expect, n_disp, n_shelf, n_stor, n_dmg, 0, total]], columns=STOCK_COLS)
                                latest_stock = pd.concat([latest_stock, new_r], ignore_index=True)
                                if total > 0 or n_dmg > 0:
                                    log_date = datetime.now().strftime("%Y/%m/%d")
                                    init_note = "系统建档"
                                    if n_rmb_cost > 0:
                                        init_note += (
                                            f"；人民币进价 ¥{n_rmb_cost:.2f}"
                                            f"；建档汇率 1 SGD = {n_fx_rate:.4f} CNY"
                                        )
                                    init_log = pd.DataFrame([[log_date, "初始建档", n_name, n_color, total+n_dmg, "多库位", resolved_n_cost, init_note]], columns=RESTOCK_COLS)
                                    latest_restock = pd.concat([init_log, latest_restock], ignore_index=True)
                                with atomic_erp_write():
                                    if total > 0 or n_dmg > 0:
                                        save_data(latest_restock, RESTOCK_SHEET)
                                    save_data(latest_stock, STOCK_SHEET)
                                st.success(
                                    f"✅ 云端建档成功！锁定新币进价 S${resolved_n_cost:.2f}"
                                )
                                st.rerun()
                        else:
                            st.warning("请填写产品名称和颜色。")
            st.divider()
            if st.button("📅 档期中心 / Popup 对比", use_container_width=True, disabled=ACTIVE_SYSTEM_PAUSED):
                st.session_state.admin_page = "campaign_bi"
                st.rerun()
            if ACTIVE_CATEGORY_SYSTEM == "titanium":
                if st.button("📦 品类销售分析", use_container_width=True, disabled=ACTIVE_SYSTEM_PAUSED):
                    st.session_state.admin_page = "product_category_sales"
                    st.rerun()
                if st.button("🔒 脱敏数据 / 市场洞察", use_container_width=True, disabled=ACTIVE_SYSTEM_PAUSED):
                    st.session_state.admin_page = "market_insight"
                    st.rerun()
            if st.button("🧾 经营收支", use_container_width=True, disabled=ACTIVE_SYSTEM_PAUSED):
                st.session_state.admin_page = "expenses"
                st.rerun()
            if st.session_state.get("admin_page") in {
                "campaign_bi", "product_category_sales", "market_insight",
                "market_insight_preview", "expenses", "bulk_inventory",
            }:
                if st.button("↩️ 返回日常管理台", use_container_width=True):
                    st.session_state.admin_page = "main"
                    st.rerun()
        elif st.session_state.role == "employee":
            matching_employee = df_employee.loc[
                df_employee['员工姓名'].fillna('').astype(str).str.strip().eq(str(st.session_state.current_user).strip())
            ]
            current_permissions = (parse_allowed_systems(matching_employee.iloc[0][SYSTEM_PERMISSION_COL])
                                   if len(matching_employee) == 1 else st.session_state.get('allowed_category_systems', []))
            allowed_systems = filter_operating_systems(
                current_permissions, df_system_settings
            )
            st.session_state.allowed_category_systems = allowed_systems
            if not allowed_systems:
                st.warning('当前授权的系统已暂停，请联系管理员为你开通新系统。')
                st.stop()
            if ACTIVE_CATEGORY_SYSTEM not in allowed_systems:
                update_category_system_state(st.session_state, allowed_systems[0])
                st.rerun()
            if len(allowed_systems) > 1 and not use_quick_workspace:
                system_labels = [CATEGORY_SYSTEMS[key]["label"] for key in allowed_systems]
                current_idx = allowed_systems.index(ACTIVE_CATEGORY_SYSTEM) if ACTIVE_CATEGORY_SYSTEM in allowed_systems else 0
                selected_label = st.radio("我的系统", system_labels, index=current_idx, key="employee_category_system_selector")
                selected_key = allowed_systems[system_labels.index(selected_label)]
                if selected_key != ACTIVE_CATEGORY_SYSTEM:
                    update_category_system_state(st.session_state, selected_key)
                    st.rerun()
    
    else:
        login_type = st.radio(t("请选择您的身份", "Select Role"), [t("🧑‍💼 人员 / 🏭 合作方 / 📊 市场洞察", "🧑‍💼 Staff / 🏭 Partner / 📊 Market Insight"), t("👑 店长/管理员", "👑 Admin")], horizontal=True)
        
        if login_type == t("👑 店长/管理员", "👑 Admin"):
            if manager_identity is not None:
                st.caption(f"{t('账号', 'Account')}：{OWNER}")
            pwd_input = st.text_input(t("输入授权密码", "Enter Admin Password"), type="password")
            if st.button(t("🔓 登录后台", "🔓 Login"), use_container_width=True):
                manager_verified = (manager_identity.verify(OWNER, pwd_input) if manager_identity is not None
                                    else hmac.compare_digest(str(pwd_input), str(manager_password)))
                if manager_verified:
                    st.session_state.role = "admin"
                    st.session_state.current_user = "店长"
                    if manager_identity is not None:
                        st.query_params.clear()
                    persist_login_to_url("admin", "店长")
                    st.rerun()
                else:
                    st.error(t("❌ 密码错误！", "❌ Incorrect Password!"))
        else:
            if df_employee.empty:
                st.warning(t("⚠️ 系统内暂无人员档案。请联系店长添加。", "⚠️ No staff records found. Contact Admin."))
            else:
                active_emps = df_employee[df_employee['状态'] != '离职']['员工姓名'].tolist()
                if not active_emps:
                    st.warning(t("⚠️ 系统中无在职人员。", "⚠️ No active staff found."))
                else:
                    emp_sel = st.selectbox(t("选择您的名字", "Select your name"), active_emps)
                    emp_row = df_employee[df_employee['员工姓名'] == emp_sel].iloc[0]
                    emp_pwd = str(emp_row['登录密码']).strip()
                    assigned_role = _resolve_person_role(emp_row.get('职位', ''))
                    
                    if emp_pwd == "" and erp_workbook is not None:
                        st.info(t("请联系管理员设置初始 PIN。", "Ask the administrator for an initial PIN."))
                    elif emp_pwd == "":
                        st.info(t("🌟 系统检测到您是首次登录，请设置专属 PIN 码。", "🌟 First time login. Please set your PIN."))
                        new_pwd = st.text_input(t("设置我的登录密码", "Set PIN"), type="password")
                        if st.button(t("💾 保存并进入系统", "💾 Save & Login"), use_container_width=True):
                            if new_pwd.strip() == "":
                                st.warning(t("密码不能为空哦！", "PIN cannot be empty!"))
                            else:
                                fresh_emp = JIT_fetch([EMP_SHEET])[EMP_SHEET]
                                e_idx = fresh_emp[fresh_emp['员工姓名'].astype(str).str.strip() == str(emp_sel).strip()].index
                                if not e_idx.empty:
                                    fresh_emp.at[e_idx[0], '登录密码'] = new_pwd
                                    save_data(fresh_emp, EMP_SHEET)
                                    st.session_state.role = assigned_role
                                    st.session_state.current_user = emp_sel
                                    if assigned_role not in ["showcase", "jewel"]:
                                        apply_employee_system_access(emp_row)
                                    persist_login_to_url(assigned_role, emp_sel)
                                    st.success("✅ 密码设置成功！")
                                    st.rerun()
                                else:
                                    st.error("⚠️ 未找到人员档案，无法设置密码。")
                    else:
                        emp_pwd_input = st.text_input(t("输入您的 PIN 码", "Enter PIN"), type="password")
                        if st.button(t("🔑 打卡/登录", "🔑 Login"), use_container_width=True):
                            pin_valid = (pin_matches(emp_pwd_input, emp_pwd) if erp_workbook is not None else emp_pwd_input == emp_pwd)
                            if pin_valid:
                                st.session_state.role = assigned_role
                                st.session_state.current_user = emp_sel
                                if assigned_role not in ["showcase", "jewel"]:
                                    apply_employee_system_access(emp_row)
                                persist_login_to_url(assigned_role, emp_sel)
                                st.rerun()
                            else:
                                st.error(t("❌ 密码不匹配！", "❌ Incorrect PIN!"))

if st.session_state.role is None:
    col_t, col_l = st.columns([8, 2])
    with col_t:
        st.title(t("🏙️ Takashimaya 零售管理系统", "🏙️ Takashimaya Retail System"))
    with col_l:
        lang_choice = st.radio("🌐 Language", ["中文", "English"], index=0 if st.session_state.lang == 'cn' else 1, horizontal=True)
        if (lang_choice == "中文" and st.session_state.lang != "cn") or (lang_choice == "English" and st.session_state.lang != "en"):
            st.session_state.lang = 'cn' if lang_choice == "中文" else 'en'
            st.rerun()
    st.info(t("👈 请在左侧选择您的身份并完成登录。", "👈 Please select your role on the left menu to login."))
    st.stop()  

# 登录后按身份懒加载数据：Admin 需要全量；员工/POS 只加载必要表；供应商只加载对账相关表。
role_now = st.session_state.get("role")


def _quick_staff(records):
    entries = [str(row.get("员工姓名", "")).strip() for row in records
               if str(row.get("状态", "")).strip() != "离职"
               and _resolve_person_role(row.get("职位", "")) == "employee"
               and employee_has_system_access(row.get(SYSTEM_PERMISSION_COL, ""), ACTIVE_CATEGORY_SYSTEM)]
    return list(dict.fromkeys(name for name in entries if name))


def _quick_read(book, sheet, values=False):
    try:
        source = book.worksheet(sheet)
        return source.get_all_values() if values else source.get_all_records()
    except WorksheetNotFound:
        return []


if use_quick_workspace:
    viewer = str(st.session_state.get("current_user") or "").strip()
    scope = ACTIVE_CATEGORY_SYSTEM
    staff = df_employee.to_dict("records")
    admin_till = role_now == "admin"
    if not admin_till and (not viewer or viewer not in _quick_staff(staff)):
        st.warning("当前员工没有这个品类的收银权限。")
        st.stop()

    def authorize_quick_checkout(book, entered_cashier):
        settings = _quick_read(book, SYSTEM_SETTINGS_SHEET)
        if system_operating_state(settings, scope) == "暂停":
            raise fast_pos.PosError("这个品类已暂停运营，未保存订单。")
        staff_names = _quick_staff(_quick_read(book, EMP_SHEET))
        if admin_till and entered_cashier in ["店长", *staff_names]:
            return entered_cashier
        if not admin_till and viewer in staff_names:
            return viewer
        raise fast_pos.PosError("该员工目前没有此品类的销售权限，未保存订单。")

    till_id = hashlib.sha256(f"{role_now}|{viewer}|{scope}".encode()).hexdigest()[:24]
    quick_scopes = list(CATEGORY_SYSTEMS) if admin_till else st.session_state.get("allowed_category_systems", [])
    reply_key = f"quick_reply_{till_id}"
    orders_key = f"quick_orders_{till_id}"
    event_key = f"quick_event_{till_id}"
    try:
        products = fast_pos.catalog(_quick_read(erp_workbook, STOCK_SHEET, values=True))
        for item in products:
            item["rawColor"] = item["color"]
            item["search"] = f"{item['name']} {item['color']}"
            if st.session_state.lang == "en":
                item["name"], item["color"] = t_val(item["name"], "en"), t_val(item["color"], "en")
        sales_preview = (fast_pos.recent_sales(erp_workbook, SALES_SHEET, None if admin_till else viewer)
                         if st.session_state.get(orders_key) else None)
    except (fast_pos.PosError, WorkbookUnavailable) as error:
        st.error(str(error))
        st.stop()
    data = {
        "products": products, "orders": sales_preview, "lang": st.session_state.lang,
        "scope": scope, "system": ACTIVE_SYSTEM_CONFIG["label"], "bucket": till_id,
        "systems": [{"id": key, "label": CATEGORY_SYSTEMS[key]["label"]} for key in quick_scopes],
        "admin": admin_till, "cashier": "店长" if admin_till else viewer,
        "date": datetime.now(ZoneInfo("Asia/Singapore")).date().isoformat(),
        "cashiers": list(dict.fromkeys(["店长", *_quick_staff(staff)])) if admin_till else [],
        "paused": ACTIVE_SYSTEM_PAUSED, "reply": st.session_state.get(reply_key),
    }
    with st.container(key="new_till_shell"):
        action = fast_pos_ui.mount(data, key=f"taka_till_{till_id}")
    event_nonce = action.get("nonce") if isinstance(action, dict) else None
    if isinstance(event_nonce, str) and len(event_nonce) <= 40 and event_nonce != st.session_state.get(event_key):
        st.session_state[event_key] = event_nonce
        reply = {"nonce": event_nonce, "level": "ok"}
        kind = action.get("kind")
        if action.get("scope") != scope:
            reply.update(level="error", message="品类已切换，请核对当前品类。")
        elif kind == "full":
            st.session_state.retail_surface_next = "full"
            st.session_state.admin_page = "main"
            st.rerun()
        elif kind == "scope" and action.get("target") in quick_scopes:
            st.session_state.pop("admin_category_system_selector", None)
            st.session_state.pop("employee_category_system_selector", None)
            update_category_system_state(st.session_state, action["target"])
            st.rerun()
        elif kind == "checkout":
            order = action.get("order")
            reply["order_id"] = order.get("id") if isinstance(order, dict) else None
            try:
                receipt = fast_pos.checkout(erp_workbook, STOCK_SHEET, SALES_SHEET, scope, order,
                                            authorize_quick_checkout, [SYSTEM_SETTINGS_SHEET, EMP_SHEET])
                st.session_state.last_order_id = receipt.order_id
                st.session_state.stock_reset_key += 1
                st.session_state.sales_reset_key += 1
                reply["message"] = t(f"已保存订单 {receipt.order_id}。", f"Order saved: {receipt.order_id}.")
            except (fast_pos.PosError, WriteConflict, WorkbookUnavailable) as error:
                reply.update(level="error", message=str(error), uncertain=isinstance(error, WorkbookUnavailable))
        elif kind == "orders":
            st.session_state[orders_key] = True
            reply["message"] = ""
        elif kind == "refresh":
            reply["message"] = t("库存已刷新。", "Inventory refreshed.")
        st.session_state[reply_key] = reply
        st.rerun()
    st.stop()

if role_now == "admin":
    if erp_workbook is not None:
        erp_workbook.prefetch(all_sheets)
    df_stock = load_data(STOCK_SHEET, STOCK_COLS)
    df_sales = load_safe_sales()
    df_employee = load_safe_emp()
    df_attendance = clean_date_col(load_data(ATT_SHEET, ATT_COLS), '日期')
    df_staff_purchase = clean_date_col(load_data(STAFF_PURCHASE_SHEET, STAFF_PURCHASE_COLS), '日期')
    df_b2b = clean_date_col(clean_date_col(load_data(B2B_SHEET, B2B_COLS), '创建日期'), '约定交期')
    df_feedback = clean_date_col(load_data(FEEDBACK_SHEET, FEEDBACK_COLS), '反馈日期')
    df_restock = clean_date_col(load_data(RESTOCK_SHEET, RESTOCK_COLS), '记录日期')
    df_traffic = clean_date_col(load_data(TRAFFIC_SHEET, TRAFFIC_COLS), '日期')
    df_campaign = clean_date_col(clean_date_col(load_data(CAMP_SHEET, CAMP_COLS), '开始日期'), '结束日期')
    df_inventory_snapshot = clean_date_col(clean_date_col(clean_date_col(load_data(INVENTORY_SNAPSHOT_SHEET, INVENTORY_SNAPSHOT_COLS), '开始日期'), '结束日期'), '快照日期')
    df_market_insights = load_data(MARKET_INSIGHT_SHEET, MARKET_INSIGHT_COLS)
    if ACTIVE_CATEGORY_SYSTEM == "titanium":
        df_lazada_sales = clean_date_col(
            load_data(LAZADA_SHEET, LAZADA_COLS), '日期'
        )
elif role_now == "supplier":
    if erp_workbook is not None:
        erp_workbook.prefetch([STOCK_SHEET, SALES_SHEET, RESTOCK_SHEET, B2B_SHEET])
    df_stock = load_data(STOCK_SHEET, STOCK_COLS)
    df_sales = load_safe_sales()
    df_restock = clean_date_col(load_data(RESTOCK_SHEET, RESTOCK_COLS), '记录日期')
    df_b2b = clean_date_col(clean_date_col(load_data(B2B_SHEET, B2B_COLS), '创建日期'), '约定交期')
elif role_now == "employee":
    if erp_workbook is not None:
        erp_workbook.prefetch([STOCK_SHEET, SALES_SHEET, ATT_SHEET, TRAFFIC_SHEET, STAFF_PURCHASE_SHEET])
    df_stock = load_data(STOCK_SHEET, STOCK_COLS)
    df_sales = load_safe_sales()
    df_attendance = clean_date_col(load_data(ATT_SHEET, ATT_COLS), '日期')
    df_traffic = clean_date_col(load_data(TRAFFIC_SHEET, TRAFFIC_COLS), '日期')
elif role_now == "showcase":
    df_market_insights = load_data(MARKET_INSIGHT_SHEET, MARKET_INSIGHT_COLS)
elif role_now == "jewel":
    df_sales = load_safe_sales()
    df_traffic = clean_date_col(load_data(TRAFFIC_SHEET, TRAFFIC_COLS), '日期')
    df_campaign = clean_date_col(
        clean_date_col(load_data(CAMP_SHEET, CAMP_COLS), '开始日期'),
        '结束日期',
    )

# ================= 🚀 主界面布局 =================
is_market_insight_surface = role_now in {"showcase", "jewel"} or (
    role_now == "admin"
    and st.session_state.get("admin_page") == "market_insight_preview"
)
if not is_market_insight_surface:
    col_title, col_lang = st.columns([8, 2])
    with col_title:
        st.title(t("🏙️ Takashimaya 零售管理系统 (云端同步版)", "🏙️ Takashimaya Retail System (Cloud Sync)"))
        st.caption(t(f"当前系统：{ACTIVE_SYSTEM_CONFIG['label']}{'（旧品牌）' if ACTIVE_CATEGORY_SYSTEM == 'titanium' else ''}", f"Current system: {ACTIVE_SYSTEM_CONFIG['label']}"))
    with col_lang:
        lang_choice = st.radio("🌐 Language", ["中文", "English"], index=0 if st.session_state.lang == 'cn' else 1, horizontal=True)
        if (lang_choice == "中文" and st.session_state.lang != "cn") or (lang_choice == "English" and st.session_state.lang != "en"):
            st.session_state.lang = 'cn' if lang_choice == "中文" else 'en'
            st.rerun()
    if erp_workbook is not None and role_now in {"admin", "employee"} and hasattr(st.components, "v2"):
        if st.button(t("返回零售工作台", "Back to retail workbench"), key="back_to_till"):
            st.session_state.retail_surface_next = "quick"
            st.rerun()
    q = st.text_input(t("🔍 全局筛查 (输入单号/客户/商品，过滤所有看板)...", "🔍 Quick Search..."), placeholder=t("搜商品/单号/客户...", "Search items/orders/customers..."))
else:
    q = ""

def get_f(df, q):
    if q and not df.empty:
        mask = pd.Series(False, index=df.index)
        q_cn = t_val(q, 'cn')
        for col in df.columns:
            mask = mask | df[col].fillna('').astype(str).str.contains(q, case=False, regex=False) | df[col].fillna('').astype(str).str.contains(q_cn, case=False, regex=False)
        return df[mask]
    return df

is_admin = st.session_state.role == "admin"
is_supplier = st.session_state.role == "supplier"
is_employee = st.session_state.role == "employee"
is_showcase = st.session_state.role == "showcase"
is_jewel = st.session_state.role == "jewel"

if is_admin and ACTIVE_SYSTEM_PAUSED:
    st.warning('旧钛杯品牌已暂停运营。这里仅供查阅历史；如需重新销售，请在左侧恢复运营。')
    history_stock, history_sales, history_restock = st.tabs(['历史库存', '历史 POS 销售', '历史入库流水'])
    with history_stock:
        st.dataframe(df_stock, hide_index=True, use_container_width=True)
    with history_sales:
        st.dataframe(df_sales, hide_index=True, use_container_width=True)
    with history_restock:
        st.dataframe(df_restock, hide_index=True, use_container_width=True)
    st.stop()

def _campaign_options():
    if df_campaign.empty:
        return {}
    out = {}
    for _, row in df_campaign.iterrows():
        name = str(row.get('档期名称', '')).strip()
        try:
            start = pd.to_datetime(row.get('开始日期'), errors='coerce').date()
            end = pd.to_datetime(row.get('结束日期'), errors='coerce').date()
        except Exception:
            continue
        if name and pd.notna(start) and pd.notna(end):
            if start > end:
                start, end = end, start
            out[f"{name} ({start} 至 {end})"] = (name, start, end)
    return out

def _campaign_range_for_selection(campaigns, selection):
    if not campaigns or selection not in campaigns:
        return None
    period = campaigns.get(selection)
    if not isinstance(period, (list, tuple)) or len(period) < 3:
        return None
    start = pd.to_datetime(period[1], errors="coerce")
    end = pd.to_datetime(period[2], errors="coerce")
    if pd.isna(start) or pd.isna(end):
        return None
    start, end = start.date(), end.date()
    return (end, start) if start > end else (start, end)

def _sync_category_sales_campaign_range(campaigns):
    selection = st.session_state.get("category_sales_campaign_shortcut")
    selected_range = _campaign_range_for_selection(campaigns, selection)
    if selected_range is not None:
        st.session_state["category_sales_date_range"] = selected_range

def _period_inventory_key(period_name, start_date, end_date):
    return f"{period_name}|{pd.to_datetime(start_date).date()}|{pd.to_datetime(end_date).date()}"

def _render_bi_table(df, key_prefix):
    if df.empty:
        st.info("这个范围内没有可分析的 SKU 数据。")
        return
    view = get_f(df, q).copy()
    if view.empty:
        st.info("没有符合全局搜索条件的 SKU。")
        return
    view['售罄率%'] = (pd.to_numeric(view['售罄率'], errors='coerce').fillna(0) * 100).round(1)
    view['毛利率%'] = (pd.to_numeric(view['毛利率'], errors='coerce').fillna(0) * 100).round(1)
    show_cols = [
        'SKU', '系统分类', '库存预警', '辅助标签', '期初库存', '本期入库', '本期可售量', '本期POS售出',
        '售罄率%', '日均销量', '当前库存', '库存年龄天数', '销售额',
        '单件毛利', '毛利率%', '毛利贡献', '动销分', '利润分', '换货参考数量'
    ]
    st.dataframe(
        view[show_cols].style.format({
            '售罄率%': '{:.1f}%',
            '毛利率%': '{:.1f}%',
            '日均销量': '{:.2f}',
            '销售额': '${:.2f}',
            '单件毛利': '${:.2f}',
            '毛利贡献': '${:.2f}',
            '动销分': '{:.1f}',
            '利润分': '{:.1f}',
        }),
        use_container_width=True,
        hide_index=True,
    )
    st.download_button(
        "⬇️ 导出当前 BI 明细 CSV",
        data=convert_df_to_csv(view),
        file_name=f"Takashimaya_Popup_BI_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
        mime="text/csv",
        key=f"download_bi_{key_prefix}",
    )

def _pick_period(label, key_prefix):
    campaigns = _campaign_options()
    mode = st.radio(
        label,
        ["选择已保存档期", "临时日期范围"],
        horizontal=True,
        key=f"{key_prefix}_mode",
    )
    if mode == "选择已保存档期" and campaigns:
        selected = st.selectbox("选择档期", list(campaigns.keys()), key=f"{key_prefix}_campaign")
        return campaigns[selected]
    if mode == "选择已保存档期" and not campaigns:
        st.warning("还没有保存档期，先用临时日期范围。")
    start, end = date_range_picker("📅 临时分析日期区间", "📅 BI Date Range", key=f"{key_prefix}_range")
    return ("临时日期范围", start, end)

def render_campaign_bi_center():
    st.title("📅 档期中心 / Popup 对比")
    st.caption("用于复盘每次 popup 的 SKU 动销、利润贡献、库存风险和两档期变化。动销评分只计算正常 POS 零售订单，不包含 B2B、员工内购和换货。")

    with st.expander("➕ 新增保存档期", expanded=df_campaign.empty):
        with st.form("add_campaign_form"):
            c1, c2, c3 = st.columns([2, 1, 1])
            camp_name = c1.text_input("档期名称", placeholder="例如：2026 高岛屋第一期 Popup")
            camp_start = c2.date_input("开始日期", value=datetime.now().date(), key="new_campaign_start")
            camp_end = c3.date_input("结束日期", value=datetime.now().date(), key="new_campaign_end")
            if st.form_submit_button("💾 保存档期", type="primary", use_container_width=True):
                if not camp_name.strip():
                    st.warning("档期名称不能为空。")
                else:
                    fresh_camp = JIT_fetch([CAMP_SHEET])[CAMP_SHEET]
                    new_row = pd.DataFrame([[camp_name.strip(), camp_start.strftime("%Y/%m/%d"), camp_end.strftime("%Y/%m/%d")]], columns=CAMP_COLS)
                    fresh_camp = pd.concat([fresh_camp, new_row], ignore_index=True)
                    save_data(fresh_camp[CAMP_COLS], CAMP_SHEET)
                    st.session_state.camp_reset_key += 1
                    st.success("✅ 档期已保存。")
                    st.rerun()

    if not df_campaign.empty:
        with st.expander("📋 已保存档期", expanded=False):
            camp_view = df_campaign.copy()
            camp_view.insert(0, "选择", False)
            edited_camp = st.data_editor(
                camp_view,
                column_config={"选择": st.column_config.CheckboxColumn("选择", default=False)},
                disabled=[c for c in camp_view.columns if c != "选择"],
                use_container_width=True,
                hide_index=True,
                key=f"campaign_editor_{st.session_state.camp_reset_key}",
            )
            selected_camp = edited_camp[edited_camp["选择"] == True]
            if not selected_camp.empty:
                dc1, dc2, _ = st.columns([1.6, 1.4, 4])
                with dc1:
                    if st.button("🗑️ 删除选中档期", type="primary", key="delete_campaign"):
                        fresh_camp = JIT_fetch([CAMP_SHEET])[CAMP_SHEET]
                        for _, row in selected_camp.iterrows():
                            fresh_camp = fresh_camp[~(
                                (fresh_camp['档期名称'].astype(str).str.strip() == str(row['档期名称']).strip()) &
                                (fresh_camp['开始日期'].astype(str).str.strip() == str(row['开始日期']).strip()) &
                                (fresh_camp['结束日期'].astype(str).str.strip() == str(row['结束日期']).strip())
                            )]
                        save_data(fresh_camp[CAMP_COLS], CAMP_SHEET)
                        st.session_state.camp_reset_key += 1
                        st.rerun()
                with dc2:
                    st.button("🔄 取消选中", key="cancel_campaign_selection", on_click=clear_campaign)

    mode_tab1, mode_tab2, mode_tab3, mode_tab4 = st.tabs(["📊 单档期复盘", "📈 档期看板", "⚖️ 双档期对比", "💎 档期财务对比"])

    with mode_tab1:
        period_name, start_date, end_date = _pick_period("选择单档期分析方式", "single_bi")
        bi_df = compute_period_sku_bi(df_stock, df_sales, df_restock, start_date, end_date)
        st.markdown(f"### {period_name}：{start_date} 至 {end_date}")
        if not bi_df.empty:
            total_sold = pd.to_numeric(bi_df['本期POS售出'], errors='coerce').fillna(0).sum()
            total_revenue = pd.to_numeric(bi_df['销售额'], errors='coerce').fillna(0).sum()
            total_profit = pd.to_numeric(bi_df['毛利贡献'], errors='coerce').fillna(0).sum()
            avg_sell_through = pd.to_numeric(bi_df['售罄率'], errors='coerce').fillna(0).mean() * 100
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("本期 POS 售出", f"{int(total_sold)} 件")
            m2.metric("本期销售额", f"${total_revenue:.2f}")
            m3.metric("毛利贡献", f"${total_profit:.2f}")
            m4.metric("SKU 平均售罄率", f"{avg_sell_through:.1f}%")

            category_order = ["潜力款", "畅销款", "常规款", "滞销款", "无库存/未参与"]
            category_counts = bi_df['系统分类'].value_counts().reindex(category_order).fillna(0).astype(int)
            st.bar_chart(category_counts, use_container_width=True)

            category_tabs = st.tabs(["全部"] + category_order)
            with category_tabs[0]:
                _render_bi_table(bi_df.sort_values(['动销分', '利润分'], ascending=False), "all")
            for tab, cat in zip(category_tabs[1:], category_order):
                with tab:
                    cat_df = bi_df[bi_df['系统分类'] == cat].sort_values(['动销分', '利润分'], ascending=False)
                    _render_bi_table(cat_df, cat)
        else:
            st.info("当前档期没有可分析数据。")

    with mode_tab2:
        campaigns = _campaign_options()
        if campaigns:
            labels = list(campaigns.keys())
            selected_label = st.selectbox("选择档期看板", labels, index=0, key="dashboard_period")
            period = campaigns[selected_label]
            dashboard = compute_period_dashboard(df_stock, df_sales, df_attendance, df_traffic, period[1], period[2])
            summary = dashboard["summary"]
            daily = dashboard["daily"]

            st.markdown(f"### {period[0]}：{period[1]} 至 {period[2]}")
            dashboard_view_mode = st.radio(
                "看板视图",
                ["展示视图", "内部视图"],
                horizontal=True,
                key="period_dashboard_view_mode",
                help="展示视图适合给厂商/合作方看，会隐藏成本、毛利、抽成、回款和净利润。"
            )
            is_vendor_view = dashboard_view_mode == "展示视图"
            if is_vendor_view:
                st.info("展示视图仅显示对外安全的客流、销售和转化数据；成本、毛利、抽成、回款和净利润已隐藏。")
            else:
                st.info("内部视图把「毛利」和「净利润」tab 的核心数据按已保存档期汇总。")

            d1, d2, d3 = st.columns(3)
            d1.metric("有效客流", f"{summary['有效客流']} 人")
            d2.metric("交易单数", f"{summary['交易单数']} 单")
            d3.metric("购买转化率", f"{summary['购买转化率%']:.1f}%")

            st.divider()
            d4, d5, d6 = st.columns(3)
            d4.metric("总营业额", f"${summary['总营业额']:,.2f}")
            d5.metric("平均客单价 ACV", f"${summary['平均客单价']:,.2f}")
            d6.metric("连带率 UPT", f"{summary['连带率']:.2f} 件/单")

            st.divider()
            if is_vendor_view:
                d7, d8 = st.columns(2)
                d7.metric("总售出件数", f"{summary['总售出件数']} 件")
                d8.metric("日均营收", f"${summary['日均营收']:,.2f}")
            else:
                d7, d8, d9, d10 = st.columns(4)
                d7.metric("具体毛利", f"${summary['具体毛利']:,.2f}")
                d8.metric("总售出件数", f"{summary['总售出件数']} 件")
                d9.metric("平均毛利率", f"{summary['平均毛利率%']:.1f}%")
                d10.metric("日均营收", f"${summary['日均营收']:,.2f}")

            if not is_vendor_view:
                st.divider()
                d11, d12, d13 = st.columns(3)
                d11.metric("顾客销售GST (9%)", f"${summary['代扣GST(9%)']:,.2f}")
                d12.metric("商场抽成 (36%)", f"${summary['商场抽成(36%)']:,.2f}")
                d13.metric(
                    "抽成后金额（未扣抽成GST）",
                    f"${summary['抽成后金额(未扣抽成GST)']:,.2f}",
                )

                d14, d15, d16 = st.columns(3)
                d14.metric(
                    "高岛屋抽成GST (9%)",
                    f"${summary['高岛屋抽成GST(9%)']:,.2f}",
                )
                d15.metric("预计银行到账", f"${summary['预计银行到账']:,.2f}")
                d16.metric(
                    "现金口径净利润",
                    f"${summary['真实净利润']:,.2f}",
                    delta=f"净利率 {summary['含税净利率%']:.1f}%",
                )

                st.divider()
                d17, d18 = st.columns(2)
                d17.metric("商品进价成本", f"${summary['总进价成本']:,.2f}")
                d18.metric("打卡人工成本", f"${summary['人工成本']:,.2f}")

            if not daily.empty:
                if is_vendor_view:
                    vendor_safe_daily_cols = ["总营业额", "销售数量"]
                    chart_df = daily.set_index("日期")[vendor_safe_daily_cols].sort_index()
                    st.markdown("### 每日营收 / 售出件数走势")
                    daily_display = daily[["日期"] + vendor_safe_daily_cols].copy()
                    format_dict = {
                        "总营业额": "${:.2f}",
                        "销售数量": "{:.0f}",
                    }
                else:
                    chart_df = daily.set_index("日期")[["总营业额", "具体毛利", "真实净利润"]].sort_index()
                    st.markdown("### 每日营收 / 毛利 / 净利润走势")
                    daily_display = daily.copy()
                    format_dict = {
                        "总营业额": "${:.2f}",
                        "具体毛利": "${:.2f}",
                        "真实净利润": "${:.2f}",
                        "销售数量": "{:.0f}",
                    }
                chart_df.index = chart_df.index.map(_format_chart_date_label)
                st.bar_chart(chart_df, use_container_width=True)
                st.markdown("### 每日明细")
                st.dataframe(
                    daily_display.style.format(format_dict),
                    use_container_width=True,
                    hide_index=True,
                )
            else:
                st.info("这个档期暂无销售流水，无法生成每日走势。")
        else:
            st.info("请先保存至少 1 个档期，再使用档期看板。")

    with mode_tab3:
        campaigns = _campaign_options()
        compare_mode_options = []
        if len(campaigns) >= 2:
            compare_mode_options.append("选择已保存档期")
        compare_mode_options.append("临时日期范围")
        compare_mode = st.radio(
            "选择对比来源",
            compare_mode_options,
            horizontal=True,
            key="period_compare_mode",
        )
        if compare_mode == "选择已保存档期":
            c1, c2 = st.columns(2)
            labels = list(campaigns.keys())
            label_a = c1.selectbox("档期 A", labels, index=0, key="compare_period_a")
            label_b = c2.selectbox("档期 B", labels, index=1 if len(labels) > 1 else 0, key="compare_period_b")
            period_a = campaigns[label_a]
            period_b = campaigns[label_b]
        else:
            st.caption("临时日期范围适合还没保存成档期的 popup 片段，折线图同样会按「档期第N天」对齐。")
            today = datetime.now().date()
            default_a_start = today - timedelta(days=13)
            default_a_end = today - timedelta(days=7)
            default_b_start = today - timedelta(days=6)
            default_b_end = today
            ca1, ca2, cb1, cb2 = st.columns(4)
            custom_a_start = ca1.date_input("A 开始日期", value=default_a_start, key="period_compare_custom_a_start")
            custom_a_end = ca2.date_input("A 结束日期", value=default_a_end, key="period_compare_custom_a_end")
            custom_b_start = cb1.date_input("B 开始日期", value=default_b_start, key="period_compare_custom_b_start")
            custom_b_end = cb2.date_input("B 结束日期", value=default_b_end, key="period_compare_custom_b_end")
            if custom_a_start > custom_a_end:
                custom_a_start, custom_a_end = custom_a_end, custom_a_start
            if custom_b_start > custom_b_end:
                custom_b_start, custom_b_end = custom_b_end, custom_b_start
            period_a = (f"临时A {custom_a_start} 至 {custom_a_end}", custom_a_start, custom_a_end)
            period_b = (f"临时B {custom_b_start} 至 {custom_b_end}", custom_b_start, custom_b_end)

        if period_a and period_b:
            compared = compare_periods(df_stock, df_sales, df_restock, period_a, period_b)
            if not compared.empty:
                compared = get_f(compared, q).copy()
                compared['A_售罄率%'] = (pd.to_numeric(compared['A_售罄率'], errors='coerce').fillna(0) * 100).round(1)
                compared['B_售罄率%'] = (pd.to_numeric(compared['B_售罄率'], errors='coerce').fillna(0) * 100).round(1)
                compared['售罄率变化%'] = (pd.to_numeric(compared['售罄率变化'], errors='coerce').fillna(0) * 100).round(1)
                show_cols = [
                    'SKU', 'A_本期POS售出', 'B_本期POS售出', '售出变化',
                    'A_售罄率%', 'B_售罄率%', '售罄率变化%',
                    'A_销售额', 'B_销售额', '销售额变化',
                    'A_毛利贡献', 'B_毛利贡献', '毛利贡献变化', '分类变化'
                ]
                c_top1, c_top2, c_top3 = st.columns(3)
                c_top1.metric("售出变化合计", f"{int(pd.to_numeric(compared['售出变化'], errors='coerce').fillna(0).sum())} 件")
                c_top2.metric("销售额变化合计", f"${pd.to_numeric(compared['销售额变化'], errors='coerce').fillna(0).sum():.2f}")
                c_top3.metric("毛利变化合计", f"${pd.to_numeric(compared['毛利贡献变化'], errors='coerce').fillna(0).sum():.2f}")

                st.markdown("### 档期时间轴可视化")
                st.caption("折线图按「档期第N天」对齐；日期不同也可以直接比较两期的起势、后劲和累计表现。")
                timeline = build_period_timeline_comparison(df_stock, df_sales, df_attendance, df_traffic, period_a, period_b)
                metric_map = {
                    "销售额": "总营业额",
                    "售出件数": "销售数量",
                    "毛利贡献": "具体毛利",
                }
                vc1, vc2 = st.columns([1.2, 1])
                visual_metric_label = vc1.radio(
                    "选择走势指标",
                    list(metric_map.keys()),
                    horizontal=True,
                    key="period_compare_visual_metric",
                )
                visual_mode = vc2.radio(
                    "选择走势口径",
                    ["累计走势", "每日走势"],
                    horizontal=True,
                    key="period_compare_visual_mode",
                )
                metric_col = metric_map[visual_metric_label]
                y_col = f"累计{metric_col}" if visual_mode == "累计走势" else metric_col
                if not timeline.empty:
                    line_fig = px.line(
                        timeline,
                        x="档期第N天",
                        y=y_col,
                        color="档期",
                        markers=True,
                        hover_data={"日期": True, "档期第N天": True, y_col: ":.2f"},
                        title=f"{visual_metric_label} {visual_mode}",
                    )
                    line_fig.update_layout(
                        height=360,
                        margin=dict(l=10, r=10, t=50, b=10),
                        legend_title_text="档期",
                        xaxis_title="档期第N天",
                        yaxis_title=visual_metric_label,
                    )
                    st.plotly_chart(line_fig, use_container_width=True)

                st.markdown("### SKU变化 Top 10")
                sku_metric = st.radio(
                    "选择 SKU 变化指标",
                    ["销售额变化", "售出变化", "毛利贡献变化", "售罄率变化%"],
                    horizontal=True,
                    key="period_compare_sku_change_metric",
                )
                sku_change_df = compared[["SKU", sku_metric]].copy()
                sku_change_df[sku_metric] = pd.to_numeric(sku_change_df[sku_metric], errors="coerce").fillna(0)
                sku_change_df["变化绝对值"] = sku_change_df[sku_metric].abs()
                sku_change_df = sku_change_df[sku_change_df["变化绝对值"] > 0].sort_values("变化绝对值", ascending=False).head(10)
                if not sku_change_df.empty:
                    sku_change_df = sku_change_df.sort_values(sku_metric, ascending=True)
                    bar_fig = px.bar(
                        sku_change_df,
                        x=sku_metric,
                        y="SKU",
                        orientation="h",
                        color=sku_metric,
                        color_continuous_scale=["#d64545", "#f2f2f2", "#238b45"],
                        title=f"{sku_metric} Top 10",
                    )
                    bar_fig.update_layout(
                        height=360,
                        margin=dict(l=10, r=10, t=50, b=10),
                        coloraxis_showscale=False,
                        xaxis_title=sku_metric,
                        yaxis_title="",
                    )
                    st.plotly_chart(bar_fig, use_container_width=True)
                else:
                    st.info("两个档期的 SKU 指标暂无明显变化。")

                st.dataframe(
                    compared[show_cols].style.format({
                        'A_售罄率%': '{:.1f}%',
                        'B_售罄率%': '{:.1f}%',
                        '售罄率变化%': '{:+.1f}%',
                        'A_销售额': '${:.2f}',
                        'B_销售额': '${:.2f}',
                        '销售额变化': '${:+.2f}',
                        'A_毛利贡献': '${:.2f}',
                        'B_毛利贡献': '${:.2f}',
                        '毛利贡献变化': '${:+.2f}',
                    }),
                    use_container_width=True,
                    hide_index=True,
                )
                st.download_button(
                    "⬇️ 导出双档期对比 CSV",
                    data=convert_df_to_csv(compared),
                    file_name=f"Takashimaya_Popup_Compare_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                    mime="text/csv",
                    key="download_bi_compare",
                )
            else:
                st.info("两个档期没有可比较的 SKU 数据。")

    with mode_tab4:
        campaigns = _campaign_options()
        if len(campaigns) >= 2:
            st.info(
                "现金口径沿用「净利润」tab：先从含税营业额剥离顾客销售 GST，"
                "再扣按免税净额计算的 36% 商场抽成及该抽成的 9% GST，"
                "得到预计银行到账；现金口径净利润再扣商品成本和打卡人工成本。"
            )
            c1, c2 = st.columns(2)
            labels = list(campaigns.keys())
            label_a = c1.selectbox("财务档期 A", labels, index=0, key="finance_period_a")
            label_b = c2.selectbox("财务档期 B", labels, index=1 if len(labels) > 1 else 0, key="finance_period_b")
            period_a = campaigns[label_a]
            period_b = campaigns[label_b]
            summary_a = compute_period_financials(df_stock, df_sales, df_attendance, period_a[1], period_a[2])
            summary_b = compute_period_financials(df_stock, df_sales, df_attendance, period_b[1], period_b[2])
            finance_compare = compare_financial_periods(df_stock, df_sales, df_attendance, period_a, period_b)

            def _fmt_money(v):
                return f"${float(v):,.2f}"

            def _fmt_delta(metric):
                row = finance_compare[finance_compare["指标"] == metric]
                if row.empty:
                    return "0.0%"
                change = float(row.iloc[0]["变化率%"])
                sign = "+" if change > 0 else ""
                return f"{sign}{change:.1f}% vs A"

            st.markdown(f"### {period_a[0]} vs {period_b[0]}")
            st.caption(f"档期 A：{period_a[1]} 至 {period_a[2]}｜档期 B：{period_b[1]} 至 {period_b[2]}")

            top1, top2, top3, top4 = st.columns(4)
            top1.metric("B 总营业额", _fmt_money(summary_b["总营业额"]), delta=_fmt_delta("总营业额"))
            top2.metric("B 预计银行到账", _fmt_money(summary_b["预计银行到账"]), delta=_fmt_delta("预计银行到账"))
            top3.metric("B 现金口径净利润", _fmt_money(summary_b["真实净利润"]), delta=_fmt_delta("真实净利润"))
            top4.metric("B 含税净利率", f"{summary_b['含税净利率%']:.1f}%", delta=_fmt_delta("含税净利率%"))

            st.divider()
            compare_view = finance_compare.copy()
            compare_view["指标"] = compare_view["指标"].replace({
                "代扣GST(9%)": "顾客销售GST (9%)",
                "商场抽成(36%)": "商场抽成 (36%)",
                "抽成后金额(未扣抽成GST)": "抽成后金额（未扣抽成GST）",
                "高岛屋抽成GST(9%)": "高岛屋抽成GST (9%)",
                "真实净利润": "现金口径净利润",
            })
            compare_view["A值显示"] = compare_view.apply(lambda r: f"{r['A值']:.1f}%" if r["指标"] == "含税净利率%" else f"${r['A值']:,.2f}", axis=1)
            compare_view["B值显示"] = compare_view.apply(lambda r: f"{r['B值']:.1f}%" if r["指标"] == "含税净利率%" else f"${r['B值']:,.2f}", axis=1)
            compare_view["变化显示"] = compare_view.apply(lambda r: f"{r['变化']:+.1f} pct" if r["指标"] == "含税净利率%" else f"${r['变化']:+,.2f}", axis=1)
            compare_view["变化率显示"] = compare_view["变化率%"].apply(lambda x: f"{x:+.1f}%")
            st.dataframe(
                compare_view[["指标", "A值显示", "B值显示", "变化显示", "变化率显示"]].rename(columns={
                    "A值显示": "档期A",
                    "B值显示": "档期B",
                    "变化显示": "B-A变化",
                    "变化率显示": "B相对A变化率",
                }),
                use_container_width=True,
                hide_index=True,
            )

            chart_df = pd.DataFrame([
                {"档期": "A", "总营业额": summary_a["总营业额"], "现金口径净利润": summary_a["真实净利润"], "预计银行到账": summary_a["预计银行到账"]},
                {"档期": "B", "总营业额": summary_b["总营业额"], "现金口径净利润": summary_b["真实净利润"], "预计银行到账": summary_b["预计银行到账"]},
            ]).set_index("档期")
            st.bar_chart(chart_df, use_container_width=True)

            st.download_button(
                "⬇️ 导出档期财务对比 CSV",
                data=convert_df_to_csv(finance_compare),
                file_name=f"Takashimaya_Finance_Compare_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                mime="text/csv",
                key="download_finance_compare",
            )
        else:
            st.info("请先至少保存 2 个档期，再使用档期财务对比。")

def render_product_category_sales_center():
    st.title("📦 品类销售分析")
    st.caption("全部品牌 → 品牌 → 品类 → 商品 → 颜色。只统计正常正数销售。")

    today = datetime.now().date()
    campaigns = _campaign_options()
    campaign_labels = ["手动日期"] + list(campaigns.keys())
    control1, control2, control3 = st.columns([2, 1.35, 1])
    with control2:
        selected_campaign = st.selectbox(
            "快捷选择档期",
            campaign_labels,
            key="category_sales_campaign_shortcut",
            on_change=_sync_category_sales_campaign_range,
            args=(campaigns,),
        )
    campaign_range = _campaign_range_for_selection(campaigns, selected_campaign)
    default_start, default_end = (
        campaign_range
        if campaign_range is not None
        else (today - timedelta(days=29), today)
    )
    with control1:
        start_date, end_date = date_range_picker(
            "📅 分析日期区间",
            "📅 Analysis Date Range",
            key="category_sales_date_range",
            default_start=default_start,
            default_end=default_end,
        )
    with control3:
        channel = st.radio(
            "销售渠道",
            ["高岛屋 POS", "Lazada", "全渠道"],
            horizontal=True,
            key="category_sales_channel",
        )

    mapping_df = load_data(PRODUCT_CATEGORY_SHEET, PRODUCT_CATEGORY_COLS)
    product_frames = []
    for frame in (df_stock, df_sales, df_lazada_sales):
        if frame is not None and "商品名称" in frame.columns:
            product_frames.append(frame[["商品名称"]])
    products = (
        pd.concat(product_frames, ignore_index=True)
        if product_frames
        else pd.DataFrame(columns=["商品名称"])
    )
    resolved = _resolve_product_categories(
        products, mapping_df, ACTIVE_CATEGORY_SYSTEM
    )
    normalized_sales = _normalize_category_sales_channels(
        df_sales, df_lazada_sales, channel, ACTIVE_CATEGORY_SYSTEM
    )
    if not normalized_sales.empty:
        sale_dates = pd.to_datetime(normalized_sales["日期"], errors="coerce").dt.date
        normalized_sales = normalized_sales[
            sale_dates.between(start_date, end_date)
        ].copy()

    overall_analysis = _build_category_sales_analysis(normalized_sales, resolved)
    brand_summary = overall_analysis["brand_summary"]

    st.markdown("### 品牌销售结构")
    if brand_summary.empty:
        st.info("当前日期和渠道下暂无销售数据。")
        available_brands = PRODUCT_BRANDS
    else:
        brand_chart1, brand_chart2 = st.columns(2)
        with brand_chart1:
            brand_revenue_fig = px.pie(
                brand_summary,
                names="品牌",
                values="商品营业额",
                hole=0.45,
                title="品牌商品营业额占比",
            )
            brand_revenue_fig.update_traces(
                textposition="inside", textinfo="percent+label"
            )
            brand_revenue_fig.update_layout(
                height=390, margin=dict(l=10, r=10, t=50, b=10)
            )
            st.plotly_chart(brand_revenue_fig, use_container_width=True)
        with brand_chart2:
            brand_qty_fig = px.pie(
                brand_summary,
                names="品牌",
                values="销售件数",
                hole=0.45,
                title="品牌销售件数占比",
            )
            brand_qty_fig.update_traces(
                textposition="inside", textinfo="percent+label"
            )
            brand_qty_fig.update_layout(
                height=390, margin=dict(l=10, r=10, t=50, b=10)
            )
            st.plotly_chart(brand_qty_fig, use_container_width=True)
        st.dataframe(
            brand_summary.style.format({
                "销售件数": "{:.0f}",
                "商品营业额": "${:,.2f}",
                "销量占比%": "{:.1f}%",
                "营收占比%": "{:.1f}%",
                "平均成交价": "${:,.2f}",
            }),
            use_container_width=True,
            hide_index=True,
        )
        available_brands = brand_summary["品牌"].tolist()

    chosen_brand = st.selectbox(
        "选择品牌",
        available_brands,
        key="category_sales_drill_brand",
    )
    brand_lookup = resolved.set_index("商品名称")["品牌"].to_dict()
    brand_sales = normalized_sales[
        normalized_sales["商品名称"].map(brand_lookup).fillna(
            normalized_sales["商品名称"].map(_suggest_product_brand)
        ).eq(chosen_brand)
    ].copy()
    brand_analysis = _build_category_sales_analysis(brand_sales, resolved)

    available_categories = brand_analysis["category_summary"].get(
        "品类", pd.Series(dtype=str)
    ).tolist()
    selected_categories = st.multiselect(
        "品类筛选",
        PRODUCT_CATEGORIES,
        default=available_categories,
        key="category_sales_categories",
    )
    if selected_categories:
        category_lookup = resolved.set_index("商品名称")["品类"].to_dict()
        selected_sales = brand_sales[
            brand_sales["商品名称"].map(category_lookup).fillna("其他/待分类").isin(selected_categories)
        ]
    else:
        selected_sales = brand_sales.iloc[0:0].copy()
    analysis = _build_category_sales_analysis(selected_sales, resolved)
    summary = analysis["summary"]

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("商品营业额", f"${summary['商品营业额']:,.2f}")
    m2.metric("销售件数", f"{summary['销售件数']:,.0f} 件")
    m3.metric("有销售品类", f"{summary['有销售品类数']} 类")
    m4.metric("平均成交价", f"${summary['平均成交价']:,.2f}")

    category_summary = analysis["category_summary"]
    if category_summary.empty:
        st.info("当前日期、渠道和品类筛选下暂无销售数据。")
    else:
        st.markdown("### 品类销售结构")
        chart1, chart2 = st.columns(2)
        with chart1:
            revenue_fig = px.pie(
                category_summary,
                names="品类",
                values="商品营业额",
                hole=0.45,
                title="商品营业额占比",
            )
            revenue_fig.update_traces(textposition="inside", textinfo="percent+label")
            revenue_fig.update_layout(height=390, margin=dict(l=10, r=10, t=50, b=10))
            st.plotly_chart(revenue_fig, use_container_width=True)
        with chart2:
            qty_fig = px.pie(
                category_summary,
                names="品类",
                values="销售件数",
                hole=0.45,
                title="销售件数占比",
            )
            qty_fig.update_traces(textposition="inside", textinfo="percent+label")
            qty_fig.update_layout(height=390, margin=dict(l=10, r=10, t=50, b=10))
            st.plotly_chart(qty_fig, use_container_width=True)
        st.dataframe(
            category_summary.style.format({
                "销售件数": "{:.0f}",
                "商品营业额": "${:,.2f}",
                "销量占比%": "{:.1f}%",
                "营收占比%": "{:.1f}%",
                "平均成交价": "${:,.2f}",
            }),
            use_container_width=True,
            hide_index=True,
        )

        st.markdown("### 品类下钻")
        chosen_category = st.selectbox(
            "选择品类",
            category_summary["品类"].tolist(),
            key="category_sales_drill_category",
        )
        product_summary = analysis["product_summary"]
        category_products = product_summary[
            product_summary["品类"].eq(chosen_category)
        ].copy()
        trend = analysis["category_daily"]
        trend = trend[trend["品类"].eq(chosen_category)].copy()
        detail1, detail2 = st.columns([1.3, 1])
        with detail1:
            if not trend.empty:
                trend_chart = trend.sort_values("日期").copy()
                trend_chart["图表日期"] = trend_chart["日期"].map(_format_chart_date_label)
                category_trend_fig = px.line(
                    trend_chart,
                    x="图表日期",
                    y="商品营业额",
                    markers=True,
                    hover_data={"日期": True, "图表日期": False},
                    title=f"{chosen_category}：每日商品营业额",
                )
                category_trend_fig.update_layout(height=340, margin=dict(l=10, r=10, t=50, b=10))
                st.plotly_chart(category_trend_fig, use_container_width=True)
        with detail2:
            product_fig = px.bar(
                category_products.head(12).sort_values("商品营业额"),
                x="商品营业额", y="商品名称", orientation="h",
                title="商品营业额 Top 商品",
            )
            product_fig.update_layout(height=340, margin=dict(l=10, r=10, t=50, b=10), yaxis_title="")
            st.plotly_chart(product_fig, use_container_width=True)

        category_channel_rows = analysis["channel_summary"]
        category_channel_rows = category_channel_rows[
            category_channel_rows["品类"].eq(chosen_category)
        ].groupby("渠道", as_index=False).agg(
            销售件数=("销售件数", "sum"),
            商品营业额=("商品营业额", "sum"),
        )
        if not category_channel_rows.empty:
            st.markdown("品类渠道贡献")
            st.dataframe(
                category_channel_rows.style.format({
                    "销售件数": "{:.0f}", "商品营业额": "${:,.2f}",
                }),
                use_container_width=True, hide_index=True,
            )

        chosen_product = st.selectbox(
            "选择商品",
            category_products["商品名称"].tolist(),
            key="category_sales_drill_product",
        )
        color_rows = analysis["color_summary"]
        color_rows = color_rows[
            color_rows["品类"].eq(chosen_category)
            & color_rows["商品名称"].eq(chosen_product)
        ]
        channel_rows = analysis["channel_summary"]
        channel_rows = channel_rows[
            channel_rows["品类"].eq(chosen_category)
            & channel_rows["商品名称"].eq(chosen_product)
        ]
        product_trend = analysis["product_daily"]
        product_trend = product_trend[
            product_trend["品类"].eq(chosen_category)
            & product_trend["商品名称"].eq(chosen_product)
        ]
        if not product_trend.empty:
            product_trend_chart = product_trend.sort_values("日期").copy()
            product_trend_chart["图表日期"] = product_trend_chart["日期"].map(_format_chart_date_label)
            product_trend_fig = px.line(
                product_trend_chart,
                x="图表日期",
                y=["商品营业额", "销售件数"],
                markers=True,
                hover_data={"日期": True, "图表日期": False},
                title=f"{chosen_product}：每日销售走势",
            )
            product_trend_fig.update_layout(
                height=330, margin=dict(l=10, r=10, t=50, b=10), legend_title_text="指标"
            )
            st.plotly_chart(product_trend_fig, use_container_width=True)
        drill1, drill2 = st.columns(2)
        with drill1:
            st.markdown("颜色表现")
            st.dataframe(
                color_rows[["颜色", "销售件数", "商品营业额", "销量占比%", "营收占比%"]].style.format({
                    "销售件数": "{:.0f}", "商品营业额": "${:,.2f}",
                    "销量占比%": "{:.1f}%", "营收占比%": "{:.1f}%",
                }),
                use_container_width=True, hide_index=True,
            )
        with drill2:
            st.markdown("渠道贡献")
            st.dataframe(
                channel_rows[["渠道", "销售件数", "商品营业额"]].style.format({
                    "销售件数": "{:.0f}", "商品营业额": "${:,.2f}",
                }),
                use_container_width=True, hide_index=True,
            )
        product_detail = analysis["detail"]
        product_detail = product_detail[
            product_detail["商品名称"].eq(chosen_product)
        ]
        with st.expander("查看销售明细", expanded=False):
            st.dataframe(product_detail, use_container_width=True, hide_index=True)
            st.download_button(
                "⬇️ 导出当前商品明细 CSV",
                data=convert_df_to_csv(product_detail),
                file_name=f"Category_Sales_{chosen_product}_{start_date}_{end_date}.csv",
                mime="text/csv",
                key="download_category_product_detail",
            )

    with st.expander("⚙️ 智能分类管理", expanded=False):
        st.caption("系统会按商品名称建议功能品类。人工确认后，以后优先使用你保存的分类。")
        editor = resolved.copy()
        editor["备注"] = ""
        if not mapping_df.empty:
            mapping_notes = _normalize_product_category_map(mapping_df)
            mapping_notes = mapping_notes[
                mapping_notes["品类系统"].eq(ACTIVE_CATEGORY_SYSTEM)
            ].set_index("商品名称")["备注"].to_dict()
            editor["备注"] = editor["商品名称"].map(mapping_notes).fillna("")
        editor["确认品类"] = editor["确认品类"].where(
            editor["确认品类"].ne(""), editor["系统建议品类"]
        )
        editor.insert(0, "保存", False)
        edited = st.data_editor(
            editor[["保存", "商品名称", "系统建议品类", "确认品类", "分类状态", "备注"]],
            column_config={
                "保存": st.column_config.CheckboxColumn("保存", default=False),
                "确认品类": st.column_config.SelectboxColumn("确认品类", options=PRODUCT_CATEGORIES, required=True),
            },
            disabled=["商品名称", "系统建议品类", "分类状态"],
            use_container_width=True,
            hide_index=True,
            key="product_category_mapping_editor",
        )
        if st.button("💾 保存选中商品的分类", type="primary"):
            chosen = edited[edited["保存"].eq(True)].copy()
            if chosen.empty:
                st.warning("请先勾选需要保存的商品。")
            else:
                latest = JIT_fetch([PRODUCT_CATEGORY_SHEET])[PRODUCT_CATEGORY_SHEET]
                merged = _upsert_product_category_mappings(
                    latest,
                    chosen[["商品名称", "确认品类", "系统建议品类", "备注"]],
                    ACTIVE_CATEGORY_SYSTEM,
                    st.session_state.current_user,
                    datetime.now().strftime("%Y/%m/%d %H:%M:%S"),
                )
                save_data(merged, PRODUCT_CATEGORY_SHEET)
                saved = JIT_fetch([PRODUCT_CATEGORY_SHEET])[PRODUCT_CATEGORY_SHEET]
                if _verify_product_category_commit(saved, chosen, ACTIVE_CATEGORY_SYSTEM):
                    st.success("分类已保存并核验成功。")
                    st.rerun()
                else:
                    st.error("分类写入后核验未通过，请不要重复修改，先刷新页面确认。")


def _render_market_insight_snapshot_view(
    snapshot_df, key_prefix, preferred_fingerprint=None
):
    snapshots = _normalize_market_insight_snapshots(snapshot_df)
    snapshots = snapshots[snapshots["发布状态"].eq("已发布")].copy()
    if snapshots.empty:
        st.info("目前没有已发布的市场洞察。")
        return

    period_rows = snapshots.sort_values(
        ["发布时间", "公开档期名称"]
    ).drop_duplicates("来源档期指纹", keep="last")
    period_ids = period_rows["来源档期指纹"].tolist()
    period_names = period_rows.set_index("来源档期指纹")["公开档期名称"].to_dict()
    default_index = (
        period_ids.index(preferred_fingerprint)
        if preferred_fingerprint in period_ids
        else len(period_ids) - 1
    )
    selected_id = st.selectbox(
        "选择市场观察档期",
        period_ids,
        index=max(0, default_index),
        format_func=lambda value: period_names.get(value, "市场观察"),
        key=f"{key_prefix}_period",
    )
    current = snapshots[snapshots["来源档期指纹"].eq(selected_id)].copy()
    current = current.sort_values("排名")

    st.subheader(period_names.get(selected_id, "市场观察"))
    chart_col, rank_col = st.columns([1.35, 1])
    with chart_col:
        figure = px.pie(
            current,
            names="品类",
            values="偏好占比%",
            hole=0.42,
            title="功能品类偏好结构",
        )
        figure.update_traces(
            textposition="inside",
            textinfo="percent+label",
            hovertemplate="%{label}<br>偏好占比 %{value}%<extra></extra>",
        )
        figure.update_layout(height=430, margin=dict(l=10, r=10, t=55, b=10))
        st.plotly_chart(figure, use_container_width=True)
    with rank_col:
        st.markdown("#### 品类偏好排名")
        st.dataframe(
            current[["排名", "品类", "偏好等级", "偏好占比%"]].style.format({
                "偏好占比%": "{}%",
            }),
            use_container_width=True,
            hide_index=True,
        )

    if snapshots["来源档期指纹"].nunique() >= 2:
        st.markdown("### 已发布档期偏好变化")
        trend = snapshots[[
            "来源档期指纹", "公开档期名称", "品类", "偏好占比%", "排名", "发布时间"
        ]].copy()
        trend = trend.sort_values(["发布时间", "公开档期名称", "排名"])
        trend_figure = px.line(
            trend,
            x="公开档期名称",
            y="偏好占比%",
            color="品类",
            markers=True,
            labels={"公开档期名称": "市场观察档期", "偏好占比%": "偏好占比 (%)"},
        )
        trend_figure.update_layout(
            height=390,
            margin=dict(l=10, r=10, t=30, b=10),
            legend_title_text="功能品类",
        )
        st.plotly_chart(trend_figure, use_container_width=True)


def render_market_insight_showcase(
    snapshot_df, admin_preview=False, preferred_fingerprint=None
):
    st.markdown(
        """
        <style>
        [data-testid="stSidebar"] {display: none;}
        [data-testid="stSidebarCollapsedControl"] {display: none;}
        </style>
        """,
        unsafe_allow_html=True,
    )
    action_col, spacer = st.columns([1, 5])
    with action_col:
        if admin_preview:
            if st.button("返回脱敏数据管理", use_container_width=True):
                st.session_state.admin_page = "market_insight"
                st.rerun()
        elif st.button("退出展示", use_container_width=True):
            st.session_state.role = None
            st.session_state.current_user = None
            st.query_params.clear()
            st.rerun()
    st.title("新加坡市场品类洞察")
    st.caption("基于本地运营观察形成的功能品类偏好结论")
    st.info("市场洞察，仅供合作沟通")
    _render_market_insight_snapshot_view(
        snapshot_df,
        "admin_market_insight_preview" if admin_preview else "market_insight_showcase",
        preferred_fingerprint=preferred_fingerprint,
    )


def render_market_insight_admin():
    st.title("🔒 脱敏数据管理")
    st.caption("从太可已保存档期生成市场品类洞察；发布内容不包含实际件数、金额或商品明细。")
    flash = st.session_state.pop("market_insight_flash", "")
    if flash:
        st.success(flash)

    campaigns = _campaign_options()
    published = _normalize_market_insight_snapshots(df_market_insights)
    if not campaigns:
        st.info("请先在档期中心保存档期。")
    else:
        selected_label = st.selectbox(
            "选择内部档期",
            list(campaigns.keys()),
            key="market_insight_source_campaign",
        )
        period_name, start_date, end_date = campaigns[selected_label]
        fingerprint = _market_insight_period_fingerprint(
            period_name, start_date, end_date
        )
        existing_period = published[
            published["来源档期指纹"].eq(fingerprint)
        ]
        default_public_name = (
            existing_period["公开档期名称"].iloc[0]
            if not existing_period.empty
            else f"市场观察档期 {published['来源档期指纹'].nunique() + 1}"
        )
        public_name = st.text_input(
            "对外显示名称",
            value=default_public_name,
            key=f"market_insight_public_name_{fingerprint}",
        ).strip()

        product_frames = []
        for frame in (df_stock, df_sales):
            if frame is not None and "商品名称" in frame.columns:
                product_frames.append(frame[["商品名称"]])
        products = (
            pd.concat(product_frames, ignore_index=True)
            if product_frames
            else pd.DataFrame(columns=["商品名称"])
        )
        category_map = load_data(PRODUCT_CATEGORY_SHEET, PRODUCT_CATEGORY_COLS)
        resolved = _resolve_product_categories(products, category_map, "titanium")
        safe_preferences = _build_taic_market_insight_preferences(
            df_sales, resolved, start_date, end_date
        )

        st.markdown("### 发布前预览")
        if safe_preferences.empty:
            st.warning("这个档期没有可生成洞察的太可正向 POS 销售。")
        else:
            preview_col, preview_table_col = st.columns([1.25, 1])
            with preview_col:
                preview_figure = px.pie(
                    safe_preferences,
                    names="品类",
                    values="偏好占比%",
                    hole=0.42,
                    title="对外功能品类偏好",
                )
                preview_figure.update_traces(
                    textposition="inside", textinfo="percent+label"
                )
                preview_figure.update_layout(
                    height=390, margin=dict(l=10, r=10, t=55, b=10)
                )
                st.plotly_chart(preview_figure, use_container_width=True)
            with preview_table_col:
                st.dataframe(
                    safe_preferences.style.format({"偏好占比%": "{}%"}),
                    use_container_width=True,
                    hide_index=True,
                )

            if st.button("发布脱敏快照", type="primary", use_container_width=True):
                if not public_name:
                    st.warning("请填写对外显示名称。")
                elif published[
                    published["公开档期名称"].eq(public_name)
                    & published["来源档期指纹"].ne(fingerprint)
                ].shape[0] > 0:
                    st.warning("这个对外名称已用于其他档期，请更换名称。")
                else:
                    latest = JIT_fetch([MARKET_INSIGHT_SHEET])[MARKET_INSIGHT_SHEET]
                    updated = _upsert_market_insight_snapshot(
                        latest,
                        safe_preferences,
                        fingerprint,
                        public_name,
                        st.session_state.current_user,
                        datetime.now().strftime("%Y/%m/%d %H:%M:%S"),
                    )
                    save_data(updated, MARKET_INSIGHT_SHEET)
                    saved = _normalize_market_insight_snapshots(
                        JIT_fetch([MARKET_INSIGHT_SHEET])[MARKET_INSIGHT_SHEET]
                    )
                    saved_period = saved[saved["来源档期指纹"].eq(fingerprint)]
                    if (
                        len(saved_period) == len(safe_preferences)
                        and int(saved_period["偏好占比%"].sum()) == 100
                        and saved_period["公开档期名称"].eq(public_name).all()
                    ):
                        st.session_state.market_insight_flash = "脱敏市场洞察已发布并核验。"
                        st.rerun()
                    else:
                        st.error("发布后的回读核验未通过，请先刷新确认，不要重复发布。")

    published = _normalize_market_insight_snapshots(df_market_insights)
    published = published[published["发布状态"].eq("已发布")].copy()
    if not published.empty:
        st.divider()
        st.markdown("### 已发布内容")
        published_periods = published.drop_duplicates(
            "来源档期指纹", keep="last"
        )
        published_ids = published_periods["来源档期指纹"].tolist()
        published_names = published_periods.set_index("来源档期指纹")[
            "公开档期名称"
        ].to_dict()
        selected_published = st.selectbox(
            "管理已发布档期",
            published_ids,
            format_func=lambda value: published_names.get(value, "市场观察"),
            key="market_insight_published_period",
        )
        manage_col1, manage_col2 = st.columns(2)
        with manage_col1:
            if st.button("全屏预览", use_container_width=True):
                st.session_state.market_insight_preview_id = selected_published
                st.session_state.admin_page = "market_insight_preview"
                st.rerun()
        with manage_col2:
            if st.button("取消发布", use_container_width=True):
                latest = _normalize_market_insight_snapshots(
                    JIT_fetch([MARKET_INSIGHT_SHEET])[MARKET_INSIGHT_SHEET]
                )
                updated = latest[
                    latest["来源档期指纹"].ne(selected_published)
                ].copy()
                save_data(updated, MARKET_INSIGHT_SHEET)
                saved = _normalize_market_insight_snapshots(
                    JIT_fetch([MARKET_INSIGHT_SHEET])[MARKET_INSIGHT_SHEET]
                )
                if saved["来源档期指纹"].ne(selected_published).all():
                    st.session_state.market_insight_flash = "已取消发布。"
                    st.rerun()
                else:
                    st.error("取消发布后的回读核验未通过，请刷新确认。")


def render_admin_expenses():
    st.caption("记录额外运营开支。这里的金额独立于现有净利润核算；已计入商品进价或打卡工资的费用请勿重复录入。")
    saved_expense = st.session_state.pop("expense_flash", None)
    if saved_expense:
        st.success(saved_expense)
    records = _normalize_expense_rows(load_data(EXPENSE_SHEET, EXPENSE_COLS))
    categories = list(dict.fromkeys(
        EXPENSE_DEFAULT_CATEGORIES
        + [str(value).strip() for value in records["类别"] if str(value).strip()]
    ))
    titanium_income = load_data("Sales", SALES_COLS)
    silk_income = load_data("Silk_Sales", SALES_COLS)
    new_titanium_income = load_data("NewTi_Sales", SALES_COLS)
    ceramic_income = load_data("Ceramic_Sales", SALES_COLS)
    lazada_income = load_data(LAZADA_SHEET, LAZADA_COLS)

    with st.expander("＋ 新增支出", expanded=records.empty):
        expense_currency = st.radio("币种", ["SGD", "CNY"], horizontal=True, key="expense_create_currency")
        expense_category = st.selectbox("支出类别", categories + ["自定义类别"], key="expense_create_category")
        default_expense_rate = 0.0
        if expense_currency == "CNY":
            try:
                fx_quote = _fetch_daily_cny_per_sgd()
                default_expense_rate = round(float(fx_quote["rate"]), 4)
                st.caption(f"参考汇率：1 SGD = {default_expense_rate:.4f} CNY（ECB {fx_quote['date']}）；可按实际付款汇率修改。")
            except Exception:
                st.caption("暂无法取得参考汇率，请填写实际付款汇率。")
        form_version = st.session_state.get("expense_form_version", 0)
        with st.form(f"expense_create_form_{form_version}", clear_on_submit=False):
            expense_date = st.date_input("支出日期", value=datetime.now().date(), key=f"expense_date_{form_version}")
            create_scopes = [scope for scope in EXPENSE_SCOPES
                             if scope != '钛杯系统' or not LEGACY_TITANIUM_PAUSED]
            expense_scope = st.selectbox("归属系统", create_scopes, key=f"expense_scope_{form_version}")
            custom_category = (
                st.text_input("新类别名称", key=f"expense_custom_category_{form_version}")
                if expense_category == "自定义类别" else ""
            )
            expense_item = st.text_input("支出项目", key=f"expense_item_{form_version}")
            expense_amount = st.number_input(
                f"金额（{expense_currency}）", min_value=0.0, step=1.0, format="%.2f",
                key=f"expense_amount_{form_version}",
            )
            expense_rate = (
                st.number_input(
                    "换算汇率（1 SGD = CNY）", min_value=0.0,
                    value=default_expense_rate, step=0.01, format="%.4f",
                    key=f"expense_rate_{form_version}",
                )
                if expense_currency == "CNY" else 1
            )
            expense_note = st.text_input("备注（选填）", key=f"expense_note_{form_version}")
            create_expense = st.form_submit_button("保存支出", type="primary")
        if create_expense:
            category_name = custom_category.strip() if expense_category == "自定义类别" else expense_category
            if not category_name or not expense_item.strip() or expense_amount <= 0:
                st.error("请填写类别、项目和大于 0 的金额。")
            else:
                try:
                    sgd_amount = _expense_sgd_amount(expense_amount, expense_currency, expense_rate)
                except ValueError as error:
                    st.error(str(error))
                else:
                    now = datetime.now()
                    row = [
                        f"EXP-{now:%Y%m%d%H%M%S%f}", expense_date.strftime("%Y/%m/%d"),
                        expense_scope, category_name, expense_item.strip(), round(expense_amount, 2),
                        expense_currency, 1 if expense_currency == "SGD" else round(expense_rate, 4),
                        sgd_amount, expense_note.strip(), "有效",
                        st.session_state.get("current_user", "店长"), now.strftime("%Y/%m/%d %H:%M:%S"),
                    ]
                    append_rows_data(EXPENSE_SHEET, [row], EXPENSE_COLS, value_input_option="RAW")
                    try:
                        saved_rows = get_worksheet_cached(EXPENSE_SHEET).get_all_values()
                    except Exception as error:
                        st.warning(f"提交后暂无法核实后台记录，请勿重复提交，刷新后再检查：{error}")
                    else:
                        matches = [values for values in saved_rows[1:] if values and values[0] == row[0]]
                        if len(matches) != 1:
                            st.warning("提交后暂未在后台唯一找到这笔记录，请勿重复提交，刷新后再检查。")
                        else:
                            st.session_state["expense_flash"] = (
                                f"已保存：{expense_date:%Y/%m/%d} · {category_name} · {expense_item.strip()}"
                                f" · {expense_currency} {expense_amount:,.2f}（SGD {sgd_amount:,.2f}）"
                            )
                            st.session_state["expense_form_version"] = form_version + 1
                            st.session_state.pop("expense_filter_dates_v3", None)
                            st.session_state["expense_filter_scope"] = "全部"
                            st.session_state["expense_show_voided"] = False
                            st.rerun()

    if records.empty:
        st.info("还没有支出记录。")

    latest_deleted = _latest_expense_deletion_batch(records)
    if not latest_deleted.empty:
        with st.expander(f"撤销最近一次删除（{len(latest_deleted)} 笔）"):
            st.dataframe(
                latest_deleted[["日期", "类别", "项目", "原币金额", "币种", "新币金额"]],
                hide_index=True, use_container_width=True,
            )
            if st.button("恢复上方记录", key="expense_restore_latest"):
                restored = latest_deleted.copy()
                restored["状态"] = "有效"
                try:
                    updates = _expense_editor_updates(
                        latest_deleted, restored, datetime.now().strftime("%Y/%m/%d %H:%M:%S.%f"),
                    )
                    _write_expense_updates(get_worksheet_cached(EXPENSE_SHEET), updates, latest_deleted)
                except Exception as error:
                    st.error(f"恢复失败：{error}")
                else:
                    st.session_state.sheet_versions[EXPENSE_SHEET] = st.session_state.sheet_versions.get(EXPENSE_SHEET, 0) + 1
                    invalidate_data_cache(EXPENSE_SHEET)
                    st.success(f"已恢复 {len(updates)} 笔记录。")
                    st.rerun()

    today = datetime.now().date()
    date_columns = [records["日期"]]
    for sales_frame in (titanium_income, silk_income, new_titanium_income, ceramic_income, lazada_income):
        if "日期" in sales_frame.columns and not sales_frame.empty:
            date_columns.append(pd.to_datetime(sales_frame["日期"], errors="coerce", format="mixed"))
    dated = pd.concat(date_columns, ignore_index=True).dropna()
    earliest = dated.min().date() if not dated.empty else today
    latest = max(today, dated.max().date()) if not dated.empty else today
    filter_cols = st.columns([2, 1, 1])
    selected_dates = filter_cols[0].date_input(
        "日期范围", value=(earliest, latest), key="expense_filter_dates_v3",
    )
    selected_scope = filter_cols[1].selectbox("系统", ["全部"] + EXPENSE_SCOPES, key="expense_filter_scope")
    show_voided = filter_cols[2].checkbox("显示已作废", value=False, key="expense_show_voided")
    scoped = records.copy()
    if not isinstance(selected_dates, (tuple, list)) or len(selected_dates) != 2:
        st.info("请选择完整日期范围。")
        return
    start_date, end_date = selected_dates
    scoped = scoped.loc[scoped["日期"].dt.date.between(start_date, end_date)]
    if selected_scope != "全部":
        scoped = scoped.loc[scoped["归属系统"].eq(selected_scope)]
    active = scoped.loc[scoped["状态"].eq("有效")].copy()
    details = scoped if show_voided else active

    summary = _expense_category_summary(active)
    total = float(active["新币金额"].sum())
    income = _expense_income_summary(
        titanium_income, silk_income, lazada_income, start_date, end_date, selected_scope,
        new_titanium_sales=new_titanium_income, ceramic_sales=ceramic_income,
    )
    st.subheader("经营收支")
    if selected_scope == "共同支出":
        st.metric("已录共同支出", f"${total:,.2f}")
        st.caption("共同支出尚未分摊到单个系统，不与单个系统收入直接相减。")
    else:
        total_col, expense_col, difference_col = st.columns(3)
        total_col.metric("总销售额", f"${income['总销售额']:,.2f}")
        expense_col.metric("已录运营支出", f"${total:,.2f}")
        difference_col.metric("销售额减已录支出", f"${income['总销售额'] - total:,.2f}")
        titanium_col, silk_col, lazada_col = st.columns(3)
        titanium_col.metric("钛杯 POS", f"${income['钛杯POS']:,.2f}")
        silk_col.metric("丝绸 POS", f"${income['丝绸POS']:,.2f}")
        lazada_col.metric("Lazada", f"${income['Lazada']:,.2f}")
        new_col, ceramic_col = st.columns(2)
        new_col.metric("新钛杯 POS", f"${income['新钛杯POS']:,.2f}")
        ceramic_col.metric("景德镇瓷器 POS", f"${income['瓷器POS']:,.2f}")
        st.caption(
            "POS 为含税成交额，Lazada 为商品营业额；B2B 未计入。"
            "差额只减去这里已录的运营支出，未扣商品成本、工资、GST、商场抽成或平台费用，不是实际到账或净利润。"
        )
        if selected_scope in EXPENSE_SCOPES[:-1]:
            st.caption("共同支出尚未分摊到单个系统；单系统视图中的支出与差额不包含共同支出。")
        first_expense_date = records["日期"].dropna().min()
        if pd.notna(first_expense_date) and start_date < first_expense_date.date() and income["总销售额"] != 0:
            st.info(f"支出记录从 {first_expense_date:%Y-%m-%d} 才开始，之前的开支尚未完整录入，历史差额仅供参考。")

    if not summary.empty:
        st.subheader("各类支出")
        category_order = (
            summary.groupby("类别")["新币金额"].sum().sort_values().index.tolist()
        )
        fig = px.bar(
            summary, x="新币金额", y="类别", color="归属系统", orientation="h",
            category_orders={"类别": category_order, "归属系统": EXPENSE_SCOPES},
            color_discrete_map={"钛杯系统": "#1864ab", "丝绸系统": "#b95d47", "钛杯新品牌": "#168c82", "景德镇瓷器": "#9c6c20", "共同支出": "#4e906e"},
            labels={"新币金额": "SGD", "类别": "", "归属系统": "归属"},
        )
        fig.update_layout(
            barmode="stack", height=max(300, min(850, 100 + len(category_order) * 58)),
            margin=dict(l=8, r=20, t=14, b=35), legend=dict(orientation="h", y=1.12, x=0),
        )
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
    else:
        st.info("这个范围内还没有有效支出。")

    st.subheader("分类明细")
    category_totals = active.groupby("类别")["新币金额"].sum()
    category_names = sorted(
        details["类别"].dropna().astype(str).unique(),
        key=lambda name: (-float(category_totals.get(name, 0)), name),
    )
    for category_name in category_names:
        group = details.loc[details["类别"].eq(category_name)].sort_values("日期", ascending=False)
        if group.empty:
            continue
        group_total = float(category_totals.get(category_name, 0))
        with st.expander(f"{category_name}　${group_total:,.2f}　·　{len(group)} 笔"):
            source_rows = group[EXPENSE_COLS].reset_index(drop=True)
            editor_columns = ["日期", "归属系统", "类别", "项目", "原币金额", "币种", "换算汇率", "新币金额", "备注", "状态"]
            editor_table = source_rows[editor_columns].copy()
            editor_table["日期"] = editor_table["日期"].dt.date
            editor_table["换算汇率"] = editor_table["换算汇率"].where(editor_table["币种"].eq("CNY"))
            editor_table.insert(0, "删除", False)
            editor_state = "|".join(
                source_rows["记录ID"].astype(str) + ":" + source_rows["更新时间"].astype(str)
            )
            editor_key = ("expense_inline_" + hashlib.sha256(category_name.encode("utf-8")).hexdigest()[:12]
                          + "_" + hashlib.sha256(editor_state.encode("utf-8")).hexdigest()[:12]
                          + f"_{st.session_state.sheet_versions.get(EXPENSE_SHEET, 0)}")
            edited_table = st.data_editor(
                editor_table, key=editor_key, hide_index=True, use_container_width=True,
                num_rows="fixed", disabled=["新币金额", "状态"],
                column_config={
                    "删除": st.column_config.CheckboxColumn("删除", help="勾选后点击下方删除按钮；记录会保留为已作废，可恢复。"),
                    "日期": st.column_config.DateColumn("日期", format="YYYY/MM/DD", required=True),
                    "归属系统": st.column_config.SelectboxColumn("归属系统", options=EXPENSE_SCOPES, required=True),
                    "类别": st.column_config.TextColumn("类别", required=True),
                    "项目": st.column_config.TextColumn("项目", required=True),
                    "原币金额": st.column_config.NumberColumn("原币金额", min_value=0.01, step=0.01, format="%.2f", required=True),
                    "币种": st.column_config.SelectboxColumn("币种", options=["SGD", "CNY"], required=True, help="切换币种后请核对原币金额；人民币还需填写汇率。"),
                    "换算汇率": st.column_config.NumberColumn("CNY/SGD 汇率", min_value=1.0001, step=0.01, format="%.4f", help="仅人民币支出填写；1 SGD 可兑换多少 CNY。"),
                    "新币金额": st.column_config.NumberColumn("新币金额", format="%.2f"),
                    "状态": st.column_config.SelectboxColumn("状态", options=["有效", "已作废"], required=True),
                },
            )
            save_col, delete_col = st.columns([1, 1])
            save_clicked = save_col.button("保存本类修改", key=f"expense_save_{editor_key}")
            delete_clicked = delete_col.button(
                "删除勾选", key=f"expense_delete_{editor_key}",
                help="从汇总和明细中移除勾选记录；后台保留作废记录，可通过“显示已作废”恢复。",
            )
            if save_clicked or delete_clicked:
                edited_rows = source_rows.copy()
                if delete_clicked:
                    try:
                        delete_ids = _selected_expense_delete_ids(source_rows, edited_table["删除"].tolist())
                    except ValueError as error:
                        st.error(str(error))
                        continue
                    if not delete_ids:
                        st.warning("请先勾选要删除的记录。")
                        continue
                    edited_rows.loc[edited_rows["记录ID"].isin(delete_ids), "状态"] = "已作废"
                else:
                    for column in editor_columns:
                        if column == "状态":
                            continue
                        if column == "换算汇率":
                            edited_rows[column] = [
                                1 if currency == "SGD" else rate
                                for currency, rate in zip(edited_table["币种"], edited_table["换算汇率"])
                            ]
                        else:
                            edited_rows[column] = edited_table[column].tolist()
                try:
                    updates = _expense_editor_updates(
                        source_rows, edited_rows, datetime.now().strftime("%Y/%m/%d %H:%M:%S.%f"),
                    )
                except ValueError as error:
                    st.error(str(error))
                    continue
                if not updates:
                    st.info("没有待保存的修改。")
                    continue
                if delete_clicked and (len(updates) != 1 or updates[0]["记录ID"] != delete_ids[0]):
                    st.error("删除范围与勾选记录不一致，操作已取消。")
                    continue
                try:
                    _write_expense_updates(get_worksheet_cached(EXPENSE_SHEET), updates, source_rows)
                except Exception as error:
                    st.error(f"修改未保存：{error}")
                    continue
                st.session_state.sheet_versions[EXPENSE_SHEET] = st.session_state.sheet_versions.get(EXPENSE_SHEET, 0) + 1
                invalidate_data_cache(EXPENSE_SHEET)
                st.success(f"已更新 {len(updates)} 笔记录。")
                st.rerun()


def render_admin_total_earnings():
    st.caption("独立汇总：各系统 POS 净利、旧钛杯 Lazada 商品毛贡献、其他收入，减去共用人工、待分配人工及额外运营支出。B2B 暂不计入。")
    today = datetime.now().date()
    selected_dates = st.date_input(
        "收益日期范围", value=(today.replace(day=1), today), key="total_earnings_dates",
    )
    if not isinstance(selected_dates, (tuple, list)) or len(selected_dates) != 2:
        st.info("请选择完整日期范围。")
        return
    start_date, end_date = selected_dates

    titanium_stock = load_data("Stock", STOCK_COLS)
    titanium_sales = load_data("Sales", SALES_COLS)
    silk_stock = load_data("Silk_Stock", STOCK_COLS)
    silk_sales = load_data("Silk_Sales", SALES_COLS)
    new_titanium_stock = load_data("NewTi_Stock", STOCK_COLS)
    new_titanium_sales = load_data("NewTi_Sales", SALES_COLS)
    ceramic_stock = load_data("Ceramic_Stock", STOCK_COLS)
    ceramic_sales = load_data("Ceramic_Sales", SALES_COLS)
    attendance = load_data(ATT_SHEET, ATT_COLS)
    lazada_sales = load_data(LAZADA_SHEET, LAZADA_COLS)
    expenses = _normalize_expense_rows(load_data(EXPENSE_SHEET, EXPENSE_COLS))
    income_rows = load_data(OTHER_INCOME_SHEET, OTHER_INCOME_COLS)

    with st.expander("＋ 登记其他收入"):
        currency = st.radio("收入币种", ["SGD", "CNY"], horizontal=True, key="other_income_currency")
        reference_rate = 0.0
        if currency == "CNY":
            try:
                reference_rate = round(float(_fetch_daily_cny_per_sgd()["rate"]), 4)
            except Exception:
                st.caption("无法取得参考汇率，请填写实际入账汇率。")
        with st.form("other_income_create"):
            col1, col2 = st.columns(2)
            income_date = col1.date_input("收入日期", value=today)
            income_scopes = ["钛杯系统", "丝绸系统", "钛杯新品牌", "景德镇瓷器", "共同收入"]
            if LEGACY_TITANIUM_PAUSED:
                income_scopes.remove('钛杯系统')
            income_scope = col2.selectbox("归属", income_scopes)
            category = st.text_input("收入类别", placeholder="例如：活动补贴")
            item = st.text_input("收入项目")
            amount = st.number_input(f"收入金额（{currency}）", min_value=0.0, format="%.2f")
            rate = (st.number_input("实际汇率（1 SGD = CNY）", min_value=0.0,
                                    value=reference_rate, format="%.4f") if currency == "CNY" else 1.0)
            note = st.text_input("备注（选填）")
            save_income = st.form_submit_button("保存收入", type="primary")
        if save_income:
            if not category.strip() or not item.strip() or amount <= 0:
                st.error("请填写收入类别、项目和大于 0 的金额。")
            else:
                try:
                    sgd_amount = _expense_sgd_amount(amount, currency, rate)
                except ValueError as error:
                    st.error(str(error))
                else:
                    now = datetime.now()
                    row = [
                        f"INC-{now:%Y%m%d%H%M%S%f}", income_date.strftime("%Y/%m/%d"),
                        income_scope, category.strip(), item.strip(), round(amount, 2), currency,
                        1 if currency == "SGD" else round(rate, 4), sgd_amount, note.strip(),
                        "有效", st.session_state.get("current_user", "店长"),
                        now.strftime("%Y/%m/%d %H:%M:%S"),
                    ]
                    append_rows_data(OTHER_INCOME_SHEET, [row], OTHER_INCOME_COLS, value_input_option="RAW")
                    try:
                        saved = get_worksheet_cached(OTHER_INCOME_SHEET).get_all_values()
                    except Exception as error:
                        st.warning(f"已提交但暂无法核对后台，请勿重复提交：{error}")
                    else:
                        if sum(1 for values in saved[1:] if values and values[0] == row[0]) != 1:
                            st.warning("已提交但回读未找到唯一记录，请勿重复提交。")
                        else:
                            st.success("其他收入已保存。")
                            st.rerun()

    wages = _attendance_cost_breakdown(attendance, start_date, end_date)
    titanium_att = attendance.loc[attendance[ATT_SCOPE_COL].eq("钛杯系统")]
    silk_att = attendance.loc[attendance[ATT_SCOPE_COL].eq("丝绸系统")]
    new_titanium_att = attendance.loc[attendance[ATT_SCOPE_COL].eq("钛杯新品牌")]
    ceramic_att = attendance.loc[attendance[ATT_SCOPE_COL].eq("景德镇瓷器")]
    titanium_daily = _period_daily_financials(
        _dashboard_sales_with_cost(titanium_stock, titanium_sales, start_date, end_date),
        titanium_att, start_date, end_date,
    )
    silk_daily = _period_daily_financials(
        _dashboard_sales_with_cost(silk_stock, silk_sales, start_date, end_date),
        silk_att, start_date, end_date,
    )
    new_titanium_daily = _period_daily_financials(
        _dashboard_sales_with_cost(new_titanium_stock, new_titanium_sales, start_date, end_date),
        new_titanium_att, start_date, end_date,
    )
    ceramic_daily = _period_daily_financials(
        _dashboard_sales_with_cost(ceramic_stock, ceramic_sales, start_date, end_date),
        ceramic_att, start_date, end_date,
    )
    lazada = _lazada_contribution(titanium_stock, lazada_sales, start_date, end_date)
    other_income = _other_income_summary(income_rows, start_date, end_date)
    dated_expenses = expenses.loc[
        expenses["日期"].dt.date.between(start_date, end_date) & expenses["状态"].eq("有效")
    ]
    expense_total = round(float(dated_expenses["新币金额"].sum()), 2)
    result = _calculate_total_earnings(
        titanium_daily, silk_daily, wages, lazada, other_income, expense_total,
        new_titanium_daily=new_titanium_daily, ceramic_daily=ceramic_daily,
    )

    st.subheader("总收益（估算）")
    left, right, third = st.columns(3)
    left.metric("旧钛杯 POS 净利", f"${result['钛杯净利']:,.2f}")
    right.metric("丝绸 POS 净利", f"${result['丝绸净利']:,.2f}")
    third.metric("总收益", f"${result['总收益']:,.2f}")
    new_col, ceramic_col = st.columns(2)
    new_col.metric("新钛杯 POS 净利", f"${result['新钛杯净利']:,.2f}")
    ceramic_col.metric("景德镇瓷器 POS 净利", f"${result['瓷器净利']:,.2f}")
    detail = pd.DataFrame([
        ("旧钛杯 POS 净利", result["钛杯净利"]),
        ("丝绸 POS 净利", result["丝绸净利"]),
        ("新钛杯 POS 净利", result["新钛杯净利"]),
        ("景德镇瓷器 POS 净利", result["瓷器净利"]),
        ("Lazada 商品营业额", lazada["营业额"]),
        ("Lazada 商品进价", -lazada["商品成本"]),
        ("其他收入", other_income),
        ("共用人工", -result["共用人工"]),
        ("待分配人工", -result["待分配人工"]),
        ("额外运营支出", -expense_total),
    ], columns=["项目", "金额 (SGD)"])
    st.dataframe(detail, hide_index=True, use_container_width=True,
                 column_config={"金额 (SGD)": st.column_config.NumberColumn(format="$%.2f")})
    if result["待分配人工"]:
        st.warning("旧考勤尚未分配系统：已在总收益中扣除一次，但没有计入单系统净利。可到考勤页逐条更正。")
    if lazada["缺成本件数"]:
        st.warning(f"Lazada 有 {lazada['缺成本件数']:g} 件商品缺少进价，当前贡献额可能偏高。")
    st.caption("Lazada 仅扣当前 SKU 进价；平台佣金、物流、GST 等尚未自动扣除，发生时请登记为额外运营支出。历史 SKU 进价变更也会影响本页估算。")

    active_income = income_rows.copy()
    if not active_income.empty:
        dates = pd.to_datetime(active_income["日期"], errors="coerce", format="mixed").dt.date
        active_income = active_income.loc[
            dates.between(start_date, end_date) & active_income["状态"].astype(str).isin(["", "有效"])
        ]
    st.subheader("其他收入明细")
    if active_income.empty:
        st.info("该日期范围内暂无其他收入记录。")
    else:
        st.dataframe(active_income[["日期", "归属系统", "类别", "项目", "原币金额", "币种", "新币金额", "备注"]],
                     hide_index=True, use_container_width=True)
        options = {
            f"{row['日期']} · {row['类别']} · {row['项目']} · SGD {row['新币金额']} · {row['记录ID']}": row['记录ID']
            for _, row in active_income.iterrows()
        }
        selected_label = st.selectbox("选择需要作废的收入", list(options), key="void_income_choice")
        if st.button("作废所选收入", key="void_income_button"):
            worksheet = get_worksheet_cached(OTHER_INCOME_SHEET)
            sheet_rows = worksheet.get_all_values()
            selected_id = options[selected_label]
            matches = [index for index, row in enumerate(sheet_rows[1:], start=2)
                       if row and row[0] == selected_id]
            if len(matches) != 1 or sheet_rows[0][:len(OTHER_INCOME_COLS)] != OTHER_INCOME_COLS:
                st.error("后台记录无法唯一匹配，未作废。")
            else:
                worksheet.update(values=[["作废"]], range_name=f"K{matches[0]}")
                verified = worksheet.row_values(matches[0])
                if len(verified) <= 10 or verified[0] != selected_id or verified[10] != "作废":
                    st.error("作废后的回读未通过，请刷新核对，不要重复操作。")
                else:
                    st.session_state.sheet_versions[OTHER_INCOME_SHEET] = st.session_state.sheet_versions.get(OTHER_INCOME_SHEET, 0) + 1
                    invalidate_data_cache(OTHER_INCOME_SHEET)
                    st.success("这笔收入已作废。")
                    st.rerun()


def render_admin_finances():
    st.title("经营收支")
    expense_tab, earnings_tab = st.tabs(["支出明细", "总收益"])
    with expense_tab:
        render_admin_expenses()
    with earnings_tab:
        render_admin_total_earnings()


def render_jewel_operations_dashboard():
    st.title("Jewel 档期运营看板")
    st.caption("只读运营数据。请选择一个已保存档期查看客流、交易与营业表现。")

    campaigns = _campaign_options()
    if not campaigns:
        st.info("管理员尚未创建可查看的档期。")
        return

    selected_label = st.selectbox(
        "选择档期",
        list(campaigns.keys()),
        index=0,
        key="jewel_campaign_period",
    )
    period = campaigns[selected_label]
    result = compute_period_operations_dashboard(
        df_sales,
        df_traffic,
        period[1],
        period[2],
    )
    summary = result["summary"]
    daily = result["daily"]

    st.markdown(f"### {period[0]}：{period[1]} 至 {period[2]}")
    r1c1, r1c2, r1c3 = st.columns(3)
    r1c1.metric("有效客流", f"{summary['有效客流']} 人")
    r1c2.metric("交易单数", f"{summary['交易单数']} 单")
    r1c3.metric("购买转化率", f"{summary['购买转化率%']:.1f}%")

    st.divider()
    r2c1, r2c2, r2c3 = st.columns(3)
    r2c1.metric("总营业额", f"${summary['总营业额']:,.2f}")
    r2c2.metric("平均客单价 ACV", f"${summary['平均客单价']:,.2f}")
    r2c3.metric("连带率 UPT", f"{summary['连带率']:.2f} 件/单")

    st.divider()
    r3c1, r3c2 = st.columns(2)
    r3c1.metric("总售出件数", f"{summary['总售出件数']} 件")
    r3c2.metric("日均营收", f"${summary['日均营收']:,.2f}")

    st.divider()
    if daily.empty:
        st.info("这个档期暂无营业流水，无法生成每日走势。")
        return

    st.markdown("### 每日营业额与售出件数趋势")
    chart_data = daily.set_index("日期")[["总营业额", "销售数量"]]
    chart_data.index = chart_data.index.map(_format_chart_date_label)
    st.line_chart(chart_data, use_container_width=True)
    st.markdown("### 每日汇总")
    st.dataframe(
        daily.style.format({
            "总营业额": "${:.2f}",
            "销售数量": "{:.0f}",
        }),
        use_container_width=True,
        hide_index=True,
    )


if is_jewel:
    render_jewel_operations_dashboard()
    st.stop()


if is_showcase:
    render_market_insight_showcase(df_market_insights)
    st.stop()

def render_bulk_inventory_import():
    st.markdown("### 📤 批量建档与入库")
    st.info(
        f"本次文件只会写入当前的 **{ACTIVE_SYSTEM_CONFIG['label']}{'（旧品牌）' if ACTIVE_CATEGORY_SYSTEM == 'titanium' else ''}**。"
        "上传后先预览，点击确认前不会修改后台。"
    )
    bulk_flash = st.session_state.pop("bulk_inventory_import_flash", None)
    if bulk_flash:
        if bulk_flash.get("verified"):
            st.success(bulk_flash.get("message", "批量入库完成。"))
        else:
            st.warning(bulk_flash.get("message", "批量写入后回读核对未完成。"))

    bulk_top1, bulk_top2 = st.columns(2)
    bulk_default_date = bulk_top1.date_input(
        "默认入库日期",
        value=datetime.now().date(),
        key="bulk_inventory_default_date",
        help="模板中的入库日期留空时，采用这里的日期。",
    )
    bulk_batch_name = bulk_top2.text_input(
        "批次名称（选填）",
        placeholder="例如：早班到货、晚间补货、厂商第二箱",
        key="bulk_inventory_batch_name",
    )
    st.download_button(
        "⬇️ 下载标准模板",
        data=_build_bulk_inventory_template_bytes(),
        file_name="Taka_批量入库模板.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
        key="download_bulk_inventory_template",
    )
    bulk_upload = st.file_uploader(
        "上传入库文件",
        type=["xlsx", "csv"],
        key="bulk_inventory_file",
        help="请使用标准模板；完全空白行会自动忽略。",
    )

    if bulk_upload is not None:
        bulk_file_bytes = bulk_upload.getvalue()
        bulk_file_fingerprint = hashlib.sha256(bulk_file_bytes).hexdigest()[:12]
        try:
            if bulk_upload.name.lower().endswith(".csv"):
                bulk_raw = pd.read_csv(BytesIO(bulk_file_bytes), dtype=object)
            else:
                bulk_raw = pd.read_excel(
                    BytesIO(bulk_file_bytes),
                    sheet_name=0,
                    dtype=object,
                )
        except Exception as bulk_read_error:
            bulk_raw = None
            st.error(f"文件无法读取，请检查格式或重新下载模板。错误：{bulk_read_error}")

        if bulk_raw is not None:
            bulk_normalized = _normalize_bulk_inventory_import(
                bulk_raw,
                bulk_default_date,
            )
            bulk_rows = bulk_normalized["rows"]
            bulk_errors = list(bulk_normalized["errors"])
            bulk_warnings = list(bulk_normalized["warnings"])
            bulk_preview = _build_bulk_inventory_preview(
                bulk_rows,
                df_stock,
            )
            duplicate_backend = bulk_preview[
                bulk_preview["状态"].eq("后台重复 SKU")
            ]
            for _, duplicate_row in duplicate_backend.iterrows():
                bulk_errors.append(
                    f"后台存在重复 SKU：{duplicate_row['商品名称']} "
                    f"({duplicate_row['颜色']})，请先整理档案。"
                )

            history_notes = (
                df_restock.get("备注", pd.Series(dtype="object"))
                .fillna("")
                .astype(str)
            )
            fingerprint_marker = f"[文件指纹:{bulk_file_fingerprint}]"
            bulk_seen_before = history_notes.str.contains(
                fingerprint_marker,
                regex=False,
            ).any()
            if bulk_seen_before:
                st.warning(
                    "这份文件的内容以前导入过。若它确实代表另一批新到货，"
                    "可以在下方二次确认后继续。"
                )

            total_inbound = (
                int(bulk_preview["本批入库"].sum())
                if not bulk_preview.empty
                else 0
            )
            new_count = int(bulk_preview["状态"].eq("新增 SKU").sum())
            restock_count = int(
                bulk_preview["状态"].eq("已有 SKU 补货").sum()
            )
            price_update_count = int(
                bulk_preview["价格将更新"].fillna(False).sum()
            ) if not bulk_preview.empty else 0
            bm1, bm2, bm3, bm4 = st.columns(4)
            bm1.metric("有效 SKU", len(bulk_preview))
            bm2.metric("新增 / 补货", f"{new_count} / {restock_count}")
            bm3.metric("本批入库", f"{total_inbound} 件")
            bm4.metric("价格资料更新", f"{price_update_count} 个 SKU")

            for message in bulk_errors:
                st.error(message)
            for message in bulk_warnings:
                st.warning(message)

            if not bulk_preview.empty:
                display_preview = bulk_preview.drop(
                    columns=["_Excel行号"], errors="ignore"
                ).copy()
                st.dataframe(
                    display_preview,
                    use_container_width=True,
                    hide_index=True,
                )

            confirm_repeated_file = True
            if bulk_seen_before:
                confirm_repeated_file = st.checkbox(
                    "确认这是新的到货批次，不是重复点击",
                    value=False,
                    key=f"confirm_repeated_bulk_{bulk_file_fingerprint}",
                )

            bulk_submit_disabled = bool(bulk_errors) or not confirm_repeated_file
            if st.button(
                "✅ 确认批量入库",
                type="primary",
                use_container_width=True,
                disabled=bulk_submit_disabled,
                key="confirm_bulk_inventory_import",
            ):
                fresh_bulk = JIT_fetch([STOCK_SHEET, RESTOCK_SHEET])
                latest_bulk_stock = fresh_bulk[STOCK_SHEET]
                latest_bulk_restock = fresh_bulk[RESTOCK_SHEET]
                final_normalized = _normalize_bulk_inventory_import(
                    bulk_raw,
                    bulk_default_date,
                )
                final_rows = final_normalized["rows"]
                final_preview = _build_bulk_inventory_preview(
                    final_rows,
                    latest_bulk_stock,
                )
                final_errors = list(final_normalized["errors"])
                if final_preview["状态"].eq("后台重复 SKU").any():
                    final_errors.append("最新后台存在重复 SKU，已停止导入。")

                latest_notes = (
                    latest_bulk_restock.get(
                        "备注", pd.Series(dtype="object")
                    )
                    .fillna("")
                    .astype(str)
                )
                latest_seen_before = latest_notes.str.contains(
                    fingerprint_marker,
                    regex=False,
                ).any()
                if latest_seen_before and not bulk_seen_before:
                    final_errors.append(
                        "这份文件在预览后已被另一笔操作导入。请刷新页面，"
                        "确认它确实是新批次后再提交。"
                    )
                elif latest_seen_before and not confirm_repeated_file:
                    final_errors.append("检测到相同文件，请先确认它是新的到货批次。")

                if final_errors:
                    for message in final_errors:
                        st.error(message)
                else:
                    upload_now = datetime.now()
                    batch_seed = (
                        f"{upload_now.isoformat()}|{bulk_file_fingerprint}|"
                        f"{st.session_state.get('current_user', '店长')}"
                    )
                    batch_suffix = hashlib.sha1(
                        batch_seed.encode("utf-8")
                    ).hexdigest()[:4].upper()
                    bulk_batch_id = (
                        f"IN-{upload_now.strftime('%Y%m%d-%H%M%S')}-"
                        f"{batch_suffix}"
                    )
                    applied_bulk = _apply_bulk_inventory_import(
                        final_rows,
                        latest_bulk_stock,
                        latest_bulk_restock,
                        batch_id=bulk_batch_id,
                        upload_timestamp=upload_now.strftime("%Y-%m-%d %H:%M:%S"),
                        batch_name=bulk_batch_name,
                        file_fingerprint=bulk_file_fingerprint,
                    )
                    try:
                        with atomic_erp_write():
                            _save_bulk_inventory_frames(
                                applied_bulk["stock"], applied_bulk["restock"], STOCK_SHEET,
                                RESTOCK_SHEET, write_guard=_assert_legacy_sheet_write_allowed,
                            )
                    except Exception as bulk_save_error:
                        st.error(
                            "批量入库未能提交，后台没有返回成功。"
                            f"请检查网络后重试。错误：{bulk_save_error}"
                        )
                    else:
                        readback_bulk = JIT_fetch(
                            [STOCK_SHEET, RESTOCK_SHEET]
                        )
                        bulk_verified, verify_message = (
                            _verify_bulk_inventory_commit(
                                applied_bulk["stock"],
                                readback_bulk[STOCK_SHEET],
                                readback_bulk[RESTOCK_SHEET],
                                final_rows,
                                bulk_batch_id,
                                applied_bulk["summary"]["流水数"],
                            )
                        )
                        if bulk_verified:
                            flash_message = (
                                f"批量入库完成：批次 {bulk_batch_id}，"
                                f"新增 {applied_bulk['summary']['新增SKU数']} 个 SKU，"
                                f"补货 {applied_bulk['summary']['补货SKU数']} 个 SKU，"
                                f"共入库 {applied_bulk['summary']['本批入库件数']} 件。"
                            )
                        else:
                            flash_message = (
                                f"批次 {bulk_batch_id} 已提交，但自动回读核对未完成："
                                f"{verify_message} 请先查看底单流水，不要立即重复上传。"
                            )
                        st.session_state["bulk_inventory_import_flash"] = {
                            "verified": bulk_verified,
                            "message": flash_message,
                        }
                        st.rerun()



if is_admin and st.session_state.get("admin_page") == "market_insight_preview":
    render_market_insight_showcase(
        df_market_insights,
        admin_preview=True,
        preferred_fingerprint=st.session_state.get("market_insight_preview_id"),
    )
    st.stop()

if is_admin and st.session_state.get("admin_page") == "market_insight":
    render_market_insight_admin()
    st.stop()


if is_admin and st.session_state.get("admin_page") == "campaign_bi":
    render_campaign_bi_center()
    st.stop()

if is_admin and st.session_state.get("admin_page") == "product_category_sales":
    render_product_category_sales_center()
    st.stop()

if is_admin and st.session_state.get("admin_page") == "expenses":
    render_admin_finances()
    st.stop()

if is_admin and st.session_state.get("admin_page") == "bulk_inventory":
    render_bulk_inventory_import()
    st.stop()

if is_admin:
    admin_tab_labels = [t("📊 库存", "📊 Inventory"), t("💰 销售", "💰 Sales"), t("📈 毛利", "📈 Margin"), t("👥 考勤", "👥 Staff"), t("💎 净利润", "💎 Net Profit"), t("🤝 B2B订单", "🤝 B2B"), t("🗣️ 客户反馈", "🗣️ Feedback"), t("🧠 战略(BI)", "🧠 BI")]
    if ACTIVE_CATEGORY_SYSTEM == "titanium":
        admin_tab_labels.append(t("🛍 Lazada", "🛍 Lazada"))
    admin_tabs = st.tabs(admin_tab_labels)
    t1, t2, t3, t4, t5, t6, t7, t8 = admin_tabs[:8]
    t9 = admin_tabs[8] if ACTIVE_CATEGORY_SYSTEM == "titanium" else None
elif is_supplier:
    t1, t2, t3, t4 = st.tabs([t("📊 实时库存快照", "📊 Inventory Snapshot"), t("💰 销售报表对账", "💰 Sales Report"), t("📦 进货对账 (ERP流水)", "📦 Inbound Records"), t("🤝 B2B订单对账", "🤝 B2B Orders")])
else:
    t1, t2, t3 = st.tabs([t("📊 实时库存查询", "📊 Inventory Snapshot"), t("🛒 智能POS收银台", "🛒 Smart POS"), t("⏰ 考勤打卡", "⏰ Timeclock")])

# ================= 🚀 公共核心组件函数化 (防丢利器) =================

def _sku_detail_data(name, color, stock_df, sales_df, restock_df,
                     staff_purchase_df=None, lazada_df=None):
    def matching(frame):
        rows = frame.copy() if frame is not None else pd.DataFrame()
        for column in ('商品名称', '颜色'):
            if column not in rows.columns:
                rows[column] = ''
        return rows.loc[
            rows['商品名称'].fillna('').astype(str).str.strip().eq(str(name).strip())
            & rows['颜色'].fillna('').astype(str).str.strip().eq(str(color).strip())
        ].copy()

    stock = matching(stock_df)
    sales = matching(sales_df)
    restock = matching(restock_df)
    for column in ('日期', '订单号', '收银员', '销售数量', '成交单价', '总营业额'):
        if column not in sales.columns:
            sales[column] = ''
    for column in ('记录日期', '操作类型', '变动数量', '库位详情', '备注'):
        if column not in restock.columns:
            restock[column] = ''
    sales['销售数量'] = pd.to_numeric(sales['销售数量'], errors='coerce').fillna(0)
    sales['成交单价'] = pd.to_numeric(sales['成交单价'], errors='coerce').fillna(0)
    sales['总营业额'] = pd.to_numeric(sales['总营业额'], errors='coerce').fillna(0)
    sales['_date'] = pd.to_datetime(sales['日期'], errors='coerce', format='mixed')
    sales = sales.sort_values('_date', ascending=False, kind='stable').drop(columns='_date')
    restock['变动数量'] = pd.to_numeric(restock['变动数量'], errors='coerce').fillna(0)
    restock['_date'] = pd.to_datetime(restock['记录日期'], errors='coerce', format='mixed')
    inbound = restock.loc[restock['操作类型'].astype(str).str.strip().isin(['初始建档', '入库', 'Initial Setup', 'Inbound'])]
    last_inbound = (inbound['_date'].max().strftime('%Y/%m/%d')
                    if not inbound.empty and pd.notna(inbound['_date'].max()) else None)
    restock_events = pd.DataFrame({
        '日期': restock['记录日期'], '类型': restock['操作类型'],
        '数量变化': restock['变动数量'], '单据': '',
        '库位/说明': restock['库位详情'].fillna('').astype(str) + ' ' + restock['备注'].fillna('').astype(str),
    })
    sales_events = pd.DataFrame({
        '日期': sales['日期'],
        '类型': sales['订单号'].fillna('').astype(str).str.startswith('EXC-').map({True: '换货流水', False: 'POS 销售'}),
        '数量变化': -sales['销售数量'], '单据': sales['订单号'],
        '库位/说明': sales['收银员'],
    })
    purchases = matching(staff_purchase_df)
    for column in ('日期', '内购单号', '员工姓名', '购买数量', '是否扣库存'):
        if column not in purchases.columns:
            purchases[column] = ''
    purchases = purchases.loc[purchases['是否扣库存'].astype(str).str.strip().eq('是')]
    purchase_events = pd.DataFrame({
        '日期': purchases['日期'], '类型': '员工内购',
        '数量变化': -pd.to_numeric(purchases['购买数量'], errors='coerce').fillna(0),
        '单据': purchases['内购单号'], '库位/说明': purchases['员工姓名'],
    })
    lazada = matching(lazada_df)
    for column in ('日期', 'Lazada订单号', '销售数量'):
        if column not in lazada.columns:
            lazada[column] = ''
    lazada_events = pd.DataFrame({
        '日期': lazada['日期'], '类型': 'Lazada 销售',
        '数量变化': -pd.to_numeric(lazada['销售数量'], errors='coerce').fillna(0),
        '单据': lazada['Lazada订单号'], '库位/说明': '',
    })
    events = pd.concat([restock_events, sales_events, purchase_events, lazada_events], ignore_index=True)
    events['_date'] = pd.to_datetime(events['日期'], errors='coerce', format='mixed')
    events = events.sort_values('_date', ascending=False, kind='stable').drop(columns='_date').reset_index(drop=True)
    return {'stock': stock, 'sales': sales, 'events': events,
            'last_inbound': last_inbound, 'has_inbound_history': not inbound.empty}


def render_sku_detail_content(name, color):
    detail = _sku_detail_data(
        name, color, df_stock, df_sales, df_restock, df_staff_purchase,
        df_lazada_sales if ACTIVE_CATEGORY_SYSTEM == 'titanium' else None,
    )
    st.subheader(f'{name} ({color})')
    st.caption(f"当前系统：{ACTIVE_SYSTEM_CONFIG['label']}")
    stock_rows = detail['stock']
    if not stock_rows.empty:
        current = stock_rows.iloc[0]
        cols = st.columns(4)
        for col, field, label in zip(cols, ['总库存', '展示数量', '货柜数量', '储物间数量'],
                                     ['当前总库存', '展示', '货柜', '储物间']):
            col.metric(label, f"{to_int(current.get(field, 0))} 件")
    st.caption(f"最近入库：{detail['last_inbound'] or '无可核实入库日期'}")
    if not detail['has_inbound_history']:
        st.warning('现有流水中找不到该 SKU 的入库/建档记录；不能据此推算历史期初库存。')
    sales_tab, timeline_tab = st.tabs(['逐笔销售', '库存时间线'])
    with sales_tab:
        sales = detail['sales']
        if sales.empty:
            st.info('暂无销售记录。')
        else:
            dated = pd.to_datetime(sales['日期'], errors='coerce', format='mixed').dropna()
            if dated.empty:
                filtered = sales
            else:
                bounds = st.date_input('销售日期范围', value=(dated.min().date(), dated.max().date()),
                                       key=f"sku_sales_dates_{ACTIVE_CATEGORY_SYSTEM}_{hashlib.sha256((name + color).encode()).hexdigest()[:10]}")
                filtered = sales
                if isinstance(bounds, (tuple, list)) and len(bounds) == 2:
                    dates = pd.to_datetime(sales['日期'], errors='coerce', format='mixed').dt.date
                    filtered = sales.loc[dates.between(bounds[0], bounds[1])]
            st.dataframe(filtered[['日期', '订单号', '收银员', '销售数量', '成交单价', '总营业额']],
                         hide_index=True, use_container_width=True)
    with timeline_tab:
        if detail['events'].empty:
            st.info('暂无可查的库存变化流水。')
        else:
            st.caption('旧流水可能只有日期；同一天多笔记录的先后顺序未必可核实。入库记录数量可能包含坏货，不能直接视为可售库存。')
            st.dataframe(detail['events'], hide_index=True, use_container_width=True)


@st.dialog('SKU 详情')
def show_sku_detail(name, color):
    render_sku_detail_content(name, color)

def render_inventory_snapshot(role_prefix):
    st.subheader(t("📊 实时库存快照", "📊 Real-time Inventory Snapshot"))

    if role_prefix == 'supplier':
        st.info(t("此页面只显示当前实时库存，不含价格、成本或期间售出统计。", "This page only shows live inventory, without prices, costs, or period-sales metrics."))
        t1_start, t1_end = None, None
    else:
        t1_start, t1_end = date_range_picker("📅 期间售出日期区间", "📅 Period Sales Date Range", key=f"inventory_range_today_{role_prefix}")
        st.info(f"📅 这个日期只影响「期间售出」列：**{t1_start}** 至 **{t1_end}**。库存数量仍为当前实时库存。")
        
    f_stock = get_f(df_stock, q)
    if not f_stock.empty:
        v_df = f_stock.copy()
        
        period_sales = pd.DataFrame()
        if role_prefix != 'supplier' and not df_sales.empty:
            df_s_t1 = df_sales.copy()
            df_s_t1['日期_dt'] = pd.to_datetime(df_s_t1['日期'], errors='coerce')
            f_s_t1 = df_s_t1[(df_s_t1['日期_dt'] >= pd.Timestamp(t1_start)) & (df_s_t1['日期_dt'] <= pd.Timestamp(t1_end))]
            if not f_s_t1.empty:
                f_s_t1['销售数量'] = pd.to_numeric(f_s_t1['销售数量'], errors='coerce').fillna(0)
                period_sales = f_s_t1.groupby(['商品名称', '颜色'])['销售数量'].sum().reset_index()
                period_sales.rename(columns={'销售数量': '期间售出'}, inplace=True)
        
        if not period_sales.empty:
            v_df = v_df.merge(period_sales, on=['商品名称', '颜色'], how='left')
        else:
            v_df['期间售出'] = 0
            
        v_df['期间售出'] = v_df['期间售出'].fillna(0).astype(int)
        
        int_cols = ['应收到数量', '已售出数量', '总库存', '展示数量', '货柜数量', '储物间数量', '坏货数量', '期间售出']
        for col in int_cols: 
            if col in v_df.columns:
                v_df[col] = pd.to_numeric(v_df[col], errors='coerce').fillna(0).astype(int)
                
        v_df['进价成本'] = pd.to_numeric(v_df['进价成本'], errors='coerce').fillna(0.0)
        v_df['售卖价格'] = pd.to_numeric(v_df['售卖价格'], errors='coerce').fillna(0.0)
        
        def calc_margin(row):
            price = row['售卖价格']
            cost = row['进价成本']
            if price > 0:
                return f"{((price - cost) / price * 100):.1f}%"
            return "0.0%"
            
        v_df['单品毛利率'] = v_df.apply(calc_margin, axis=1)
        v_df['__sku_original_name'] = v_df['商品名称'].astype(str)
        v_df['__sku_original_color'] = v_df['颜色'].astype(str)
        
        v_df['商品名称'] = translate_series(v_df['商品名称'])
        v_df['颜色'] = translate_series(v_df['颜色'])
        
        if role_prefix in ['supplier', 'employee']:
            supplier_inventory_cols = ['商品名称', '颜色', '已售出数量', '总库存', '展示数量', '货柜数量', '储物间数量', '坏货数量']
            display_cols = supplier_inventory_cols if role_prefix == 'supplier' else ['商品名称', '颜色', '期间售出', '总库存', '展示数量', '货柜数量', '储物间数量', '售卖价格']
            df_disp = v_df[display_cols].copy()
            if st.session_state.lang == 'en': df_disp.rename(columns=col_map, inplace=True)
            if role_prefix == 'supplier':
                st.dataframe(df_disp, use_container_width=True, hide_index=True)
            else:
                p_col = 'Price' if st.session_state.lang == 'en' else '售卖价格'
                st.dataframe(df_disp.style.format({p_col: '${:.2f}'}), use_container_width=True, hide_index=True)
            
        elif role_prefix == 'admin':
            display_cols = ['商品名称', '颜色', '期间售出', '总库存', '展示数量', '货柜数量', '储物间数量', '坏货数量', '已售出数量', '售卖价格', '进价成本', '人民币进价', '单品毛利率']
            df_disp = v_df[display_cols + ['__sku_original_name', '__sku_original_color']].copy()
            if st.session_state.lang == 'en': df_disp.rename(columns=col_map, inplace=True)
            
            p_col = 'Price' if st.session_state.lang == 'en' else '售卖价格'
            c_col = 'Cost' if st.session_state.lang == 'en' else '进价成本'
            rmb_col = 'Purchase Cost CNY' if st.session_state.lang == 'en' else '人民币进价'
            stk_col = 'Total Stock' if st.session_state.lang == 'en' else '总库存'
            name_col = 'Product' if st.session_state.lang == 'en' else '商品名称'
            color_col = 'Variant' if st.session_state.lang == 'en' else '颜色'
            low_stock_cols = {name_col, color_col, stk_col}
            warning_style = 'background-color: #ffe6e6; color: #cc0000; font-weight: bold;'
            
            def highlight_low_stock(row):
                try:
                    if int(row[stk_col]) <= 2:
                        return [warning_style + (' text-decoration: underline;' if col == name_col else '')
                                if col in low_stock_cols else '' for col in row.index]
                except: pass
                return ['color: #0b65c2; text-decoration: underline;' if col == name_col else ''
                        for col in row.index]

            def format_rmb_cost(value):
                number = pd.to_numeric(value, errors='coerce')
                return '' if pd.isna(number) or float(number) <= 0 else f'¥{float(number):.2f}'
                
            styled_df = df_disp.style.format({c_col: '${:.2f}', p_col: '${:.2f}', rmb_col: format_rmb_cost}).apply(highlight_low_stock, axis=1)
            stock_event = st.dataframe(
                styled_df,
                column_config={
                    name_col: st.column_config.TextColumn(name_col, help='点击商品名查看详情；点击其他数据可修改档案'),
                    '__sku_original_name': None, '__sku_original_color': None,
                },
                column_order=[col for col in df_disp.columns if not col.startswith('__')],
                use_container_width=True, hide_index=True, 
                on_select='rerun', selection_mode='single-cell',
                key=f"stock_detail_table_{st.session_state.stock_reset_key}"
            )

            selected_stock = pd.DataFrame()
            if stock_event.selection.cells:
                row_pos, clicked_col = stock_event.selection.cells[0]
                if 0 <= row_pos < len(df_disp):
                    clicked_row = df_disp.iloc[row_pos]
                    if clicked_col == name_col:
                        st.session_state.stock_reset_key += 1
                        show_sku_detail(str(clicked_row['__sku_original_name']), str(clicked_row['__sku_original_color']))
                    else:
                        selected_stock = df_disp.iloc[[row_pos]]
            
            if len(selected_stock) == 1:
                real_orig_name = str(selected_stock.iloc[0]['__sku_original_name'])
                real_orig_color = str(selected_stock.iloc[0]['__sku_original_color'])
                st.markdown("### ⚙️ SKU 档案修改机")
                
                raw_cost = str(selected_stock.iloc[0][c_col]).replace('$', '').replace(',', '')
                raw_rmb_cost = str(selected_stock.iloc[0][rmb_col]).replace('¥', '').replace(',', '')
                raw_price = str(selected_stock.iloc[0][p_col]).replace('$', '').replace(',', '')
                orig_cost = to_float(raw_cost)
                orig_rmb_cost = to_float(raw_rmb_cost)
                orig_price = to_float(raw_price)
                if orig_rmb_cost > 0 and orig_cost > 0:
                    edit_default_fx_rate = round(orig_rmb_cost / orig_cost, 4)
                else:
                    try:
                        edit_default_fx_rate = round(
                            float(_fetch_daily_cny_per_sgd()["rate"]), 4
                        )
                    except Exception:
                        edit_default_fx_rate = 5.3000

                with st.form("edit_base_info"):
                    ec1, ec2 = st.columns([1.5, 1.5])
                    e_name = ec1.text_input("Product Name (CN)", value=real_orig_name)
                    e_color = ec2.text_input("Variant/Color (CN)", value=real_orig_color)
                    ec3, ec4, ec5 = st.columns(3)
                    e_rmb_cost = ec3.number_input(
                        "RMB Cost (CNY)",
                        min_value=0.0,
                        value=orig_rmb_cost,
                        format="%.2f",
                    )
                    e_cost = ec4.number_input(
                        "Cost ($)", min_value=0.0, value=orig_cost, format="%.2f"
                    )
                    e_price = ec5.number_input(
                        "Price ($)", min_value=0.0, value=orig_price, format="%.2f"
                    )
                    ec6, ec7 = st.columns([1.5, 1.5])
                    e_fx_rate = ec6.number_input(
                        "换算汇率（1 SGD = CNY）",
                        min_value=0.0001,
                        value=float(edit_default_fx_rate),
                        step=0.0001,
                        format="%.4f",
                    )
                    recalculate_e_cost = ec7.checkbox(
                        "按人民币进价重新换算新币成本",
                        value=False,
                        help="默认不勾选，避免只修改售价时意外改动原有新币成本。",
                    )
                    st.caption(
                        "Cost ($) 为 0 且填写了人民币进价时，保存会自动换算。"
                        "已有新币成本时，只有勾选重新换算才会更新。"
                    )
                    
                    if st.form_submit_button("💾 Save Changes", type="primary"):
                        if recalculate_e_cost and e_rmb_cost <= 0:
                            st.error("重新换算前请先填写人民币进价。")
                        else:
                            resolved_e_cost = _resolve_sku_edit_cost(
                                e_cost,
                                e_rmb_cost,
                                e_fx_rate,
                                recalculate_e_cost,
                            )
                            stored_e_rmb_cost = (
                                round(float(e_rmb_cost), 2) if e_rmb_cost > 0 else ""
                            )
                            fresh = JIT_fetch([STOCK_SHEET, SALES_SHEET, B2B_SHEET, RESTOCK_SHEET])
                            latest_stock = fresh[STOCK_SHEET]
                            latest_sales = fresh[SALES_SHEET]
                            latest_b2b = fresh[B2B_SHEET]
                            latest_restock = fresh[RESTOCK_SHEET]
                            
                            m_idx = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(real_orig_name).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(real_orig_color).strip())].index
                            if not m_idx.empty:
                                idx = m_idx[0]
                                latest_stock.loc[idx, ['商品名称', '颜色', '进价成本', '人民币进价', '售卖价格']] = [e_name, e_color, resolved_e_cost, stored_e_rmb_cost, e_price]
                                
                                with atomic_erp_write():
                                    if e_name != real_orig_name or e_color != real_orig_color:
                                        if not latest_sales.empty:
                                            latest_sales.loc[(latest_sales['商品名称'].astype(str).str.strip() == str(real_orig_name).strip()) & (latest_sales['颜色'].astype(str).str.strip() == str(real_orig_color).strip()), ['商品名称', '颜色']] = [e_name, e_color]
                                            save_data(latest_sales, SALES_SHEET)
                                        if not latest_restock.empty:
                                            latest_restock.loc[(latest_restock['商品名称'].astype(str).str.strip() == str(real_orig_name).strip()) & (latest_restock['颜色'].astype(str).str.strip() == str(real_orig_color).strip()), ['商品名称', '颜色']] = [e_name, e_color]
                                            save_data(latest_restock, RESTOCK_SHEET)
                                        if not latest_b2b.empty:
                                            latest_b2b.loc[(latest_b2b['商品名称'].astype(str).str.strip() == str(real_orig_name).strip()) & (latest_b2b['颜色'].astype(str).str.strip() == str(real_orig_color).strip()), ['商品名称', '颜色']] = [e_name, e_color]
                                            save_data(latest_b2b, B2B_SHEET)
                                    save_data(latest_stock, STOCK_SHEET)
                                st.session_state.stock_reset_key += 1
                                st.success(f"✅ Product updated!")
                                st.rerun()
                            else:
                                st.error(f"⚠️ 在云端找不到商品档案，可能含有隐藏空格或已被删除。")

                if not selected_stock.empty:
                    col_btn1, col_btn2, _ = st.columns([1.5, 1.5, 4])
                    with col_btn1:
                        if st.button("🗑️ 危险：彻底删档选中 (Delete)", type="primary", key="del_stock"):
                            fresh_stock = JIT_fetch([STOCK_SHEET])[STOCK_SHEET]
                            for _, row in selected_stock.iterrows():
                                d_n = row['Product' if st.session_state.lang == 'en' else '商品名称']
                                d_c = row['Variant' if st.session_state.lang == 'en' else '颜色']
                                fresh_stock = fresh_stock[~((fresh_stock['商品名称'].astype(str).str.strip() == t_val(d_n, 'cn').strip()) & (fresh_stock['颜色'].astype(str).str.strip() == t_val(d_c, 'cn').strip()))]
                            save_data(fresh_stock, STOCK_SHEET) 
                            st.session_state.stock_reset_key += 1 
                            st.rerun()
                    with col_btn2: 
                        st.button("🔄 取消选中", key="btn_cancel_stock", on_click=clear_stock)


def render_pos_engine(role_prefix):
    st.subheader(t("🛒 智能 POS 收银台 (多件合并结账)", "🛒 Smart POS Cashier"))
    
    pos_col1, pos_col2 = st.columns([1.2, 1.5])
    
    f_opts = get_f(df_stock, "").copy() 
    if not f_opts.empty:
        f_opts['disp_name'] = translate_series(f_opts['商品名称']).fillna('').astype(str)
        f_opts['disp_color'] = translate_series(f_opts['颜色']).fillna('').astype(str)
        f_opts['label'] = f_opts['disp_name'] + " (" + f_opts['disp_color'] + ")" 
        
        with pos_col1:
            with st.container(border=True):
                st.markdown(t("#### 1️⃣ 扫码/点单区", "#### 1️⃣ Scan / Order"))
                
                search_kw = st.text_input(t("🔍 键盘输入搜商品 (自动过滤下拉菜单)", "🔍 Type to search item"), key=f"pos_search_{role_prefix}")
                filtered_opts = f_opts[f_opts['label'].str.contains(search_kw, case=False, na=False)] if search_kw else f_opts
                
                if not filtered_opts.empty:
                    s_l = st.selectbox(t("选择商品", "Select Item"), filtered_opts['label'], key=f"pos_item_{role_prefix}")
                    selected_row = filtered_opts[filtered_opts['label'] == s_l].iloc[0]
                    base_price = to_float(selected_row['售卖价格'])
                    
                    c_q, c_d = st.columns(2)
                    s_q = c_q.number_input(t("销售数量", "Qty"), min_value=1, value=1, step=1, key=f"pos_qty_{role_prefix}")
                    d_opts = {"无折扣 (原价)": 1.0, "95折": 0.95, "9折": 0.90, "85折": 0.85, "8折": 0.80, "75折": 0.75, "7折": 0.70, "5折 (半价)": 0.50} if st.session_state.lang == 'cn' else {"No Discount": 1.0, "5% Off": 0.95, "10% Off": 0.90, "15% Off": 0.85, "20% Off": 0.80, "25% Off": 0.75, "30% Off": 0.70, "50% Off": 0.50}
                    s_discount = c_d.selectbox(t("快捷折扣", "Discount"), list(d_opts.keys()), key=f"pos_disc_{role_prefix}")
                    
                    auto_calc_price = round(base_price * d_opts[s_discount], 2)
                    price_key = f"pos_final_p_{role_prefix}"
                    price_sig_key = f"pos_final_price_sig_{role_prefix}"
                    price_sig = f"{s_l}|{s_discount}|{base_price:.4f}"
                    
                    # Streamlit 的 number_input 有 key 后，会优先保留旧的 session_state。
                    # 所以必须在商品/折扣变化时，主动把成交价刷新成新的折后价；
                    # 但如果商品和折扣没变，允许店员手动改价，不会被反复覆盖。
                    if st.session_state.get(price_sig_key) != price_sig:
                        st.session_state[price_key] = float(auto_calc_price)
                        st.session_state[price_sig_key] = price_sig
                    
                    s_p = st.number_input(
                        t("此单品最终成交价 ($)", "Final Price per item ($)"),
                        format="%.2f",
                        key=price_key,
                        help=t("会根据所选商品和折扣自动刷新，也可以手动改价。", "Auto-updates by selected item/discount, but can be manually overridden.")
                    )
                    st.caption(t(f"系统折后价：${auto_calc_price:.2f}，如需特殊价格可直接手动修改上方金额。", f"Auto discounted price: ${auto_calc_price:.2f}. You can manually override the amount above."))
                    
                    if st.button(t("➕ 加入当前购物车", "➕ Add to Cart"), use_container_width=True, key=f"btn_add_cart_{role_prefix}"):
                        if "pos_cart" not in st.session_state:
                            st.session_state.pos_cart = []
                        st.session_state.pos_cart.append({
                            "real_name": str(selected_row['商品名称']),
                            "real_color": str(selected_row['颜色']),
                            "disp_name": str(selected_row['disp_name']),
                            "disp_color": str(selected_row['disp_color']),
                            "数量": s_q,
                            "单价": s_p,
                            "小计": s_q * s_p
                        })
                        st.rerun()
                else:
                    st.warning(t("未找到符合条件的商品。", "No item found."))

        with pos_col2:
            with st.container(border=True):
                st.markdown(t("#### 2️⃣ 当前购物车", "#### 2️⃣ Current Cart"))
                if not st.session_state.get("pos_cart"):
                    st.info(t("🛒 购物车空空如也。", "🛒 Cart is empty."))
                else:
                    cart_df = pd.DataFrame(st.session_state.pos_cart)
                    df_disp = cart_df[['disp_name', 'disp_color', '数量', '单价', '小计']].copy()
                    df_disp.columns = ['商品名称', '颜色', '数量', '单价', '小计']
                    if st.session_state.lang == 'en': df_disp.rename(columns=col_map, inplace=True)
                    u_col = 'Unit Price' if st.session_state.lang == 'en' else '单价'
                    s_col = 'Subtotal' if st.session_state.lang == 'en' else '小计'
                    st.dataframe(df_disp.style.format({u_col: '${:.2f}', s_col: '${:.2f}'}), use_container_width=True, hide_index=True)
                    
                    cart_total_qty = cart_df['数量'].sum()
                    cart_total_amt = cart_df['小计'].sum()
                    
                    st.markdown(f"**{t('🛍️ 本单共计:', '🛍️ Total Qty:')}** `{cart_total_qty}` &nbsp;&nbsp;|&nbsp;&nbsp; **{t('💰 合计应收:', '💰 Total Pay:')}** ` ${cart_total_amt:.2f}`")
                    
                    if role_prefix == "admin":
                        co_col1, co_col_staff, co_col2 = st.columns([1.1, 1.4, 1])
                        s_d = co_col1.date_input(t("交易日期 (可补录)", "Transaction Date"), value=datetime.now(), key=f"pos_date_{role_prefix}")

                        cashier_options = ["店长"]
                        if not df_employee.empty:
                            active_staff_df = df_employee[df_employee['状态'].fillna('').astype(str).str.strip() != '离职'].copy()
                            if '职位' in active_staff_df.columns:
                                active_staff_df = active_staff_df[active_staff_df['职位'].fillna('').astype(str).str.strip() != '合作厂商']
                            if SYSTEM_PERMISSION_COL in active_staff_df.columns:
                                active_staff_df = active_staff_df[
                                    active_staff_df[SYSTEM_PERMISSION_COL].apply(lambda v: employee_has_system_access(v, ACTIVE_CATEGORY_SYSTEM))
                                ]
                            staff_names = active_staff_df['员工姓名'].fillna('').astype(str).str.strip().tolist()
                            cashier_options += [name for name in staff_names if name and name not in cashier_options]

                        curr_user = co_col_staff.selectbox(
                            t("实际销售员工", "Actual salesperson"),
                            cashier_options,
                            key=f"pos_cashier_{role_prefix}",
                            help=t("管理员代录销售时，这里选择真正完成销售的员工。", "When admin records a sale, choose the employee who actually made the sale."),
                        )
                    else:
                        co_col1, co_col2 = st.columns([2, 1])
                        s_d = co_col1.date_input(t("交易日期 (可补录)", "Transaction Date"), value=datetime.now(), key=f"pos_date_{role_prefix}")
                        curr_user = st.session_state.get("current_user", "Unknown")
                    
                    if co_col2.button(t("🗑️ 清空购物车", "🗑️ Clear Cart"), use_container_width=True, key=f"btn_clear_cart_{role_prefix}"):
                        st.session_state.pos_cart = []
                        st.rerun()
                        
                    if st.button(t("💳 确认结账 (生成流水)", "💳 Checkout"), type="primary", use_container_width=True, key=f"btn_checkout_{role_prefix}"):
                        fresh = JIT_fetch([STOCK_SHEET, SALES_SHEET] if erp_workbook is not None else [STOCK_SHEET])
                        latest_stock = fresh[STOCK_SHEET]
                        
                        order_id = "ORD-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                        order_date = s_d.strftime("%Y/%m/%d")
                        if erp_workbook is not None:
                            cart_key = hashlib.sha256(json.dumps(
                                [ACTIVE_CATEGORY_SYSTEM, curr_user, order_date, st.session_state.pos_cart],
                                ensure_ascii=False, sort_keys=True, default=str,
                            ).encode()).hexdigest()
                            pending = st.session_state.get("erp_pending_order", {})
                            if pending.get("cart_key") == cart_key:
                                order_id = pending["id"]
                            st.session_state.erp_pending_order = {"cart_key": cart_key, "id": order_id}
                            if fresh[SALES_SHEET]["订单号"].astype(str).eq(order_id).any():
                                st.session_state.last_order_id = order_id
                                st.session_state.pos_cart = []
                                st.session_state.pop("erp_pending_order", None)
                                st.rerun()
                        
                        new_rows = []
                        stock_errors = []
                        cart_required = {}

                        # 先按 SKU 汇总购物车数量，避免同一个商品分两行加入时绕过库存检查。
                        for item in st.session_state.pos_cart:
                            key = (str(item['real_name']).strip(), str(item['real_color']).strip())
                            cart_required[key] = cart_required.get(key, 0) + int(item['数量'])

                        # POS 现在看【总库存】是否足够；总库存按 展示+货柜+储物 实时重算，避免 Google Sheet 里的旧值误导。
                        for (real_n, real_c), need_qty in cart_required.items():
                            idx_p = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == real_n) & (latest_stock['颜色'].astype(str).str.strip() == real_c)].index
                            if idx_p.empty:
                                stock_errors.append(f"找不到商品：{real_n} ({real_c})")
                                continue
                            i_p = idx_p[0]
                            current_total = recalc_total_stock(latest_stock, i_p)
                            latest_stock.at[i_p, '总库存'] = current_total
                            if current_total < need_qty:
                                stock_errors.append(f"{real_n} ({real_c}) 总库存不足：现有 {current_total}，需要 {need_qty}")

                        if stock_errors:
                            st.error("⚠️ 无法结账：\n" + "\n".join(stock_errors))
                            st.stop()

                        for item in st.session_state.pos_cart:
                            real_n = str(item['real_name']).strip()
                            real_c = str(item['real_color']).strip()
                            sell_qty = int(item['数量'])
                            new_rows.append([order_id, order_date, curr_user, real_n, real_c, sell_qty, item['单价'], item['小计']])
                            idx_p = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == real_n) & (latest_stock['颜色'].astype(str).str.strip() == real_c)].index
                            i_p = idx_p[0]
                            ok = deduct_pos_stock_from_locations(latest_stock, i_p, sell_qty)
                            if not ok:
                                st.error(f"⚠️ 出库失败：{real_n} ({real_c}) 库位库存和总库存不一致，请刷新后重试。")
                                st.stop()
                            latest_stock.at[i_p, '已售出数量'] = to_int(latest_stock.at[i_p, '已售出数量']) + sell_qty
                        
                        with atomic_erp_write():
                            save_data(latest_stock, STOCK_SHEET)
                            append_rows_data(SALES_SHEET, new_rows, SALES_COLS)
                        
                        # 让结账后的销售流水表立即换 key 并刷新；否则 data_editor 可能保留旧 widget 状态，
                        # 同时新流水 append 在 Sheet 底部，用户会误以为没有更新。
                        st.session_state.sales_reset_key += 1
                        st.session_state.stock_reset_key += 1
                        st.session_state.last_order_id = order_id
                        st.session_state.pop("erp_pending_order", None)
                        
                        st.session_state.pos_cart = []
                        st.success(t(f"🎉 结账成功！流水号 {order_id}", f"🎉 Checkout Success! ID: {order_id}"))
                        st.rerun()
                        
    else:
        st.info(t("请先在库存中添加商品。", "Please add items to stock first."))

    st.divider()
    
    with st.expander(t("🚶‍♂️ 录入/修正每日有效客流", "🚶‍♂️ Daily Traffic Log"), expanded=False):
        with st.form(f"traffic_form_{role_prefix}"):
            tc1, tc2 = st.columns(2)
            tr_date = tc1.date_input(t("📅 客流日期", "📅 Date"), value=datetime.now())
            tr_num = tc2.number_input(t("👁️ 有效咨询/看货人数", "👁️ Traffic Count"), min_value=0, step=1, value=0)
            
            if st.form_submit_button(t("💾 保存今日客流数据", "💾 Save Traffic Data"), type="primary", use_container_width=True):
                fresh_traffic = JIT_fetch([TRAFFIC_SHEET])[TRAFFIC_SHEET]
                tr_date_str = tr_date.strftime("%Y/%m/%d")
                
                idx = fresh_traffic[fresh_traffic['日期'].astype(str).str.strip() == tr_date_str].index
                if not idx.empty:
                    fresh_traffic.at[idx[0], '有效客流'] = tr_num
                else:
                    new_row = pd.DataFrame([[tr_date_str, tr_num]], columns=TRAFFIC_COLS)
                    fresh_traffic = pd.concat([new_row, fresh_traffic], ignore_index=True)
                
                save_data(fresh_traffic, TRAFFIC_SHEET)
                st.success("✅ Saved!")
                st.rerun()

    with st.expander(t("🔄 客户换货处理 (Exchange)", "🔄 Item Exchange"), expanded=False):
        if not f_opts.empty:
            xc1, xc2 = st.columns(2)
            with xc1:
                st.markdown(t("### 🔙 退回的商品 (入库)", "### 🔙 Return Item"))
                ex_ret_l = st.selectbox("1. Return Item", f_opts['label'], key=f"ex_ret_sku_{role_prefix}")
                ret_row = f_opts[f_opts['label'] == ex_ret_l].iloc[0]
                ret_base_p = to_float(ret_row['售卖价格'])
                ret_p = st.number_input("2. Return Value ($)", value=ret_base_p, format="%.2f", key=f"ret_val_{role_prefix}")
                ret_dmg = st.checkbox(t("⚠️ 退回商品有瑕疵 (记入坏货)", "⚠️ Item Damaged"), value=False, key=f"dmg_{role_prefix}")

            with xc2:
                st.markdown(t("### 🆕 换购的商品 (出库)", "### 🆕 New Item"))
                ex_new_l = st.selectbox("1. New Item", f_opts['label'], key=f"ex_new_sku_{role_prefix}")
                new_row = f_opts[f_opts['label'] == ex_new_l].iloc[0]
                new_base_p = to_float(new_row['售卖价格'])
                new_p = st.number_input("2. New Item Price ($)", value=new_base_p, format="%.2f", key=f"new_val_{role_prefix}")

            st.markdown("---")
            
            c_date, c_diff = st.columns(2)
            with c_date:
                ex_date_input = st.date_input("📅 Date", value=datetime.now(), key=f"ex_date_input_{role_prefix}")
            
            with c_diff:
                diff = new_p - ret_p
                if diff > 0:
                    st.warning(t(f"💰 需补差价：${diff:.2f}", f"💰 Customer Pays: ${diff:.2f}"))
                elif diff < 0:
                    st.success(t(f"💸 需退差价：${abs(diff):.2f}", f"💸 Refund Customer: ${abs(diff):.2f}"))
                else:
                    st.info(t("🤝 等价交换", "🤝 Even Exchange"))

            if st.button(t("🔄 确认执行换货", "🔄 Confirm Exchange"), type="primary", use_container_width=True, key=f"btn_exchange_{role_prefix}"):
                fresh = JIT_fetch([STOCK_SHEET, SALES_SHEET])
                latest_stock = fresh[STOCK_SHEET]
                latest_sales = fresh[SALES_SHEET]
                
                ex_date = ex_date_input.strftime("%Y/%m/%d")
                ex_order_id = "EXC-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") 
                curr_user = st.session_state.get("current_user", "Unknown")
                
                r_name = t_val(ret_row['disp_name'], 'cn')
                r_col = t_val(ret_row['disp_color'], 'cn')
                n_name = t_val(new_row['disp_name'], 'cn')
                n_col = t_val(new_row['disp_color'], 'cn')
                
                idx_ret_list = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(r_name).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(r_col).strip())].index
                idx_new_list = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(n_name).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(n_col).strip())].index
                if idx_ret_list.empty or idx_new_list.empty:
                    st.error("⚠️ 换货失败：退回或换购商品在最新库存表中不存在，请刷新后重试。")
                    st.stop()
                idx_ret = idx_ret_list[0]
                idx_new = idx_new_list[0]
                if to_int(latest_stock.at[idx_new, '货柜数量']) < 1:
                    st.error(f"⚠️ 换货失败：{n_name} ({n_col}) 货柜库存不足。")
                    st.stop()
                s_ret = pd.DataFrame([[ex_order_id, ex_date, curr_user, latest_stock.at[idx_ret,'商品名称'], latest_stock.at[idx_ret,'颜色'], -1, ret_p, -1 * ret_p]], columns=SALES_COLS)
                s_new = pd.DataFrame([[ex_order_id, ex_date, curr_user, latest_stock.at[idx_new,'商品名称'], latest_stock.at[idx_new,'颜色'], 1, new_p, 1 * new_p]], columns=SALES_COLS)
                
                latest_sales = pd.concat([s_new, s_ret, latest_sales], ignore_index=True)
                
                if ret_dmg:
                    latest_stock.at[idx_ret, '坏货数量'] = to_int(latest_stock.at[idx_ret, '坏货数量']) + 1
                else:
                    latest_stock.at[idx_ret, '货柜数量'] = to_int(latest_stock.at[idx_ret, '货柜数量']) + 1
                    latest_stock.at[idx_ret, '总库存'] = recalc_total_stock(latest_stock, idx_ret)
                latest_stock.at[idx_ret, '已售出数量'] = to_int(latest_stock.at[idx_ret, '已售出数量']) - 1
                
                latest_stock.at[idx_new, '货柜数量'] = to_int(latest_stock.at[idx_new, '货柜数量']) - 1
                latest_stock.at[idx_new, '已售出数量'] = to_int(latest_stock.at[idx_new, '已售出数量']) + 1
                latest_stock.at[idx_new, '总库存'] = recalc_total_stock(latest_stock, idx_new)
                
                with atomic_erp_write():
                    save_data(latest_sales, SALES_SHEET)
                    save_data(latest_stock, STOCK_SHEET)
                st.success("✅ Exchange Success!")
                st.rerun()


def render_lazada_workspace():
    st.subheader("🛍 Lazada 销售管理")
    st.info(
        "Lazada 与钛杯系统共用实时库存；每笔销售会扣减库存并增加累计已售。"
        "Lazada 营业额不会计入高岛屋销售、毛利、净利润、档期或员工提成。"
    )

    flash = st.session_state.pop("lazada_flash", None)
    if flash:
        if flash.get("verified"):
            st.success(flash.get("message", "Lazada 数据已保存。"))
        else:
            st.warning(flash.get("message", "数据已提交，但回读核对未完成。"))

    def _sku_options(stock_frame):
        options = stock_frame.copy()
        for column in STOCK_COLS:
            if column not in options.columns:
                options[column] = ""
        options["商品名称"] = options["商品名称"].fillna("").astype(str).str.strip()
        options["颜色"] = options["颜色"].fillna("").astype(str).str.strip()
        options = options[(options["商品名称"] != "") & (options["颜色"] != "")].copy()
        options["_label"] = options.apply(
            lambda row: (
                f"{row['商品名称']} ({row['颜色']})｜库存 {recalc_total_stock(options, row.name)}"
            ),
            axis=1,
        )
        return options

    def _read_upload(uploaded_file):
        payload = uploaded_file.getvalue()
        if uploaded_file.name.lower().endswith(".csv"):
            return pd.read_csv(BytesIO(payload), dtype=object)
        return pd.read_excel(BytesIO(payload), sheet_name=0, dtype=object)

    def _save_submission(normalized_rows, success_message):
        fresh = JIT_fetch(["Stock", LAZADA_SHEET])
        latest_stock = fresh["Stock"]
        latest_lazada = fresh[LAZADA_SHEET]
        refreshed = _normalize_lazada_sales_import(
            normalized_rows[LAZADA_IMPORT_COLUMNS],
            latest_stock,
            latest_lazada,
            entry_method=str(normalized_rows.iloc[0]["录入方式"]),
        )
        if refreshed["errors"]:
            raise ValueError("；".join(refreshed["errors"]))
        result = _apply_lazada_sales_import(
            refreshed["rows"], latest_stock, latest_lazada
        )
        with atomic_erp_write():
            _save_lazada_sales_frames(result["stock"], result["lazada"], write_guard=_assert_legacy_sheet_write_allowed)
        readback = JIT_fetch(["Stock", LAZADA_SHEET])
        verified, message = _verify_lazada_sales_commit(
            refreshed["rows"],
            result["stock"],
            readback[LAZADA_SHEET],
            readback["Stock"],
        )
        st.session_state.lazada_flash = {
            "verified": verified,
            "message": success_message if verified else (
                "数据已经提交，但自动回读核对未通过："
                f"{message} 请先刷新核对，不要重复提交。"
            ),
        }

    manual_tab, import_tab, report_tab = st.tabs(
        ["✍️ 手动录入", "📤 Excel 导入", "📊 销售报表与修正"]
    )

    with manual_tab:
        st.caption("先把商品加入待提交清单；确认后整单一次写入。")
        options = _sku_options(df_stock)
        if options.empty:
            st.warning("钛杯系统暂无可销售 SKU。")
        else:
            c1, c2 = st.columns(2)
            order_number = c1.text_input(
                "Lazada 订单号",
                key=f"lazada_order_{st.session_state.lazada_reset_key}",
            ).strip()
            sale_date = c2.date_input(
                "销售日期",
                value=datetime.now().date(),
                key=f"lazada_date_{st.session_state.lazada_reset_key}",
            )
            selected_label = st.selectbox(
                "选择商品",
                options["_label"].tolist(),
                key=f"lazada_sku_{st.session_state.lazada_reset_key}",
            )
            selected = options[options["_label"].eq(selected_label)].iloc[0]
            c3, c4 = st.columns(2)
            quantity = c3.number_input(
                "销售数量",
                min_value=1,
                step=1,
                value=1,
                key=f"lazada_qty_{st.session_state.lazada_reset_key}",
            )
            unit_price = c4.number_input(
                "成交单价 ($)",
                min_value=0.0,
                value=max(0.0, to_float(selected["售卖价格"])),
                step=1.0,
                format="%.2f",
                key=f"lazada_price_{st.session_state.lazada_reset_key}",
            )
            note = st.text_input(
                "备注（选填）",
                key=f"lazada_note_{st.session_state.lazada_reset_key}",
            )
            if st.button("＋ 加入待提交清单", key="lazada_add_to_cart"):
                if not order_number:
                    st.warning("请先填写 Lazada 订单号。")
                else:
                    cart = list(st.session_state.get("lazada_cart", []))
                    item_key = (
                        order_number,
                        str(selected["商品名称"]).strip(),
                        str(selected["颜色"]).strip(),
                    )
                    if any(
                        (
                            str(item["Lazada订单号"]).strip(),
                            str(item["商品名称"]).strip(),
                            str(item["颜色"]).strip(),
                        ) == item_key
                        for item in cart
                    ):
                        st.warning("该订单中的这个 SKU 已在待提交清单里。")
                    else:
                        cart.append({
                            "Lazada订单号": order_number,
                            "日期": sale_date.strftime("%Y/%m/%d"),
                            "商品名称": str(selected["商品名称"]).strip(),
                            "颜色": str(selected["颜色"]).strip(),
                            "销售数量": int(quantity),
                            "成交单价": round(float(unit_price), 2),
                            "商品营业额": round(int(quantity) * float(unit_price), 2),
                            "录入方式": "手动录入",
                            "备注": note.strip(),
                        })
                        st.session_state.lazada_cart = cart
                        st.rerun()

        cart = list(st.session_state.get("lazada_cart", []))
        if cart:
            cart_frame = pd.DataFrame(cart, columns=LAZADA_COLS)
            st.dataframe(cart_frame, use_container_width=True, hide_index=True)
            total_units = int(pd.to_numeric(cart_frame["销售数量"], errors="coerce").fillna(0).sum())
            total_revenue = float(pd.to_numeric(cart_frame["商品营业额"], errors="coerce").fillna(0).sum())
            m1, m2 = st.columns(2)
            m1.metric("待提交件数", f"{total_units} 件")
            m2.metric("待提交商品营业额", f"${total_revenue:,.2f}")
            b1, b2 = st.columns(2)
            if b1.button("清空待提交清单", use_container_width=True, key="lazada_clear_cart"):
                st.session_state.lazada_cart = []
                st.rerun()
            if b2.button(
                "确认提交 Lazada 销售",
                type="primary",
                use_container_width=True,
                key="lazada_submit_cart",
            ):
                try:
                    _save_submission(
                        cart_frame,
                        f"Lazada 销售已保存：{total_units} 件，商品营业额 ${total_revenue:,.2f}。",
                    )
                    st.session_state.lazada_cart = []
                    st.session_state.lazada_reset_key += 1
                    st.rerun()
                except Exception as error:
                    st.error(f"提交失败，库存和流水未完成更新：{error}")

    with import_tab:
        st.caption("下载模板填写后上传；系统会先检查重复订单、SKU 和实时库存。")
        st.download_button(
            "⬇️ 下载 Lazada 销售模板",
            data=_build_lazada_sales_template_bytes(df_stock),
            file_name="Taka_Lazada销售导入模板.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
            key="download_lazada_template",
        )
        upload = st.file_uploader(
            "上传 Lazada 销售文件",
            type=["xlsx", "csv"],
            key=f"lazada_import_{st.session_state.lazada_reset_key}",
        )
        if upload is not None:
            try:
                raw = _read_upload(upload)
                normalized = _normalize_lazada_sales_import(
                    raw, df_stock, df_lazada_sales, entry_method="Excel导入"
                )
            except Exception as error:
                normalized = None
                st.error(f"文件无法读取：{error}")
            if normalized is not None:
                for error in normalized["errors"]:
                    st.error(error)
                for warning in normalized["warnings"]:
                    st.warning(warning)
                if not normalized["rows"].empty:
                    st.dataframe(
                        normalized["rows"].drop(columns=["_Excel行号"], errors="ignore"),
                        use_container_width=True,
                        hide_index=True,
                    )
                confirmed = st.checkbox(
                    "我已核对以上订单、数量和金额",
                    key=f"lazada_import_confirm_{st.session_state.lazada_reset_key}",
                    disabled=bool(normalized["errors"]),
                )
                if st.button(
                    "确认导入并扣减库存",
                    type="primary",
                    use_container_width=True,
                    disabled=bool(normalized["errors"]) or not confirmed,
                    key="lazada_import_submit",
                ):
                    try:
                        rows = normalized["rows"]
                        qty = int(pd.to_numeric(rows["销售数量"], errors="coerce").fillna(0).sum())
                        revenue = float(pd.to_numeric(rows["商品营业额"], errors="coerce").fillna(0).sum())
                        _save_submission(
                            rows,
                            f"Lazada 文件已导入：{qty} 件，商品营业额 ${revenue:,.2f}。",
                        )
                        st.session_state.lazada_reset_key += 1
                        st.rerun()
                    except Exception as error:
                        st.error(f"导入失败，库存和流水未完成更新：{error}")

    with report_tab:
        report_start, report_end = date_range_picker(
            "选择 Lazada 销售日期区间",
            "Lazada Sales Date Range",
            key="lazada_report_range",
        )
        report = filter_by_date_range(
            df_lazada_sales, "日期", report_start, report_end
        )
        summary = _summarize_lazada_sales(report)
        r1, r2, r3 = st.columns(3)
        r1.metric("商品营业额", f"${summary['商品营业额']:,.2f}")
        r2.metric("订单数", f"{summary['订单数']} 单")
        r3.metric("销售件数", f"{summary['销售件数']} 件")
        if report.empty:
            st.info("该日期范围内暂无 Lazada 销售记录。")
        else:
            st.markdown("#### 商品汇总")
            product_summary = summary["商品汇总"].copy()
            st.dataframe(
                product_summary.style.format({"商品营业额": "${:,.2f}"}),
                use_container_width=True,
                hide_index=True,
            )
            st.markdown("#### 销售流水")
            detailed = report.reset_index().rename(columns={"index": "_原索引"})
            st.dataframe(
                detailed[LAZADA_COLS].style.format({
                    "成交单价": "${:,.2f}",
                    "商品营业额": "${:,.2f}",
                }),
                use_container_width=True,
                hide_index=True,
            )
            record_labels = detailed.apply(
                lambda row: (
                    f"{row['日期']}｜{row['Lazada订单号']}｜"
                    f"{row['商品名称']} ({row['颜色']})｜{to_int(row['销售数量'])} 件"
                ),
                axis=1,
            ).tolist()
            selected_record_label = st.selectbox(
                "选择需要修正的流水",
                record_labels,
                key=f"lazada_record_select_{st.session_state.lazada_reset_key}",
            )
            selected_position = record_labels.index(selected_record_label)
            selected_record = detailed.iloc[selected_position]
            edit_tab, revoke_tab = st.tabs(["修改记录", "撤销记录"])
            with edit_tab:
                sku_options = _sku_options(df_stock)
                available_labels = sku_options["_label"].tolist()
                current_index = next(
                    (
                        index
                        for index, label in enumerate(available_labels)
                        if label.startswith(
                            f"{selected_record['商品名称']} ({selected_record['颜色']})｜"
                        )
                    ),
                    0,
                )
                with st.form(f"lazada_edit_form_{st.session_state.lazada_reset_key}"):
                    e1, e2 = st.columns(2)
                    edit_order = e1.text_input(
                        "Lazada 订单号", value=str(selected_record["Lazada订单号"])
                    )
                    edit_date = e2.date_input(
                        "销售日期", value=pd.to_datetime(selected_record["日期"]).date()
                    )
                    edit_sku_label = st.selectbox(
                        "商品", available_labels, index=current_index
                    )
                    e3, e4 = st.columns(2)
                    edit_qty = e3.number_input(
                        "销售数量", min_value=1, step=1, value=to_int(selected_record["销售数量"])
                    )
                    edit_price = e4.number_input(
                        "成交单价 ($)", min_value=0.0, value=to_float(selected_record["成交单价"]), format="%.2f"
                    )
                    edit_note = st.text_input("备注", value=str(selected_record["备注"] or ""))
                    edit_submitted = st.form_submit_button(
                        "保存修改", type="primary", use_container_width=True
                    )
                if edit_submitted:
                    try:
                        fresh = JIT_fetch(["Stock", LAZADA_SHEET])
                        latest_stock = fresh["Stock"]
                        latest_lazada = fresh[LAZADA_SHEET]
                        old_key = (
                            str(selected_record["Lazada订单号"]).strip(),
                            str(selected_record["商品名称"]).strip(),
                            str(selected_record["颜色"]).strip(),
                        )
                        key_mask = (
                            latest_lazada["Lazada订单号"].fillna("").astype(str).str.strip().eq(old_key[0])
                            & latest_lazada["商品名称"].fillna("").astype(str).str.strip().eq(old_key[1])
                            & latest_lazada["颜色"].fillna("").astype(str).str.strip().eq(old_key[2])
                        )
                        matches = latest_lazada.index[key_mask]
                        if len(matches) != 1:
                            raise ValueError("原流水已变化，请刷新后重新选择。")
                        new_name, new_color = split_sku_label(edit_sku_label.split("｜", 1)[0])
                        replacement_raw = pd.DataFrame([{
                            "Lazada订单号": edit_order.strip(),
                            "日期": edit_date.strftime("%Y/%m/%d"),
                            "商品名称": new_name,
                            "颜色": new_color,
                            "销售数量": int(edit_qty),
                            "成交单价": float(edit_price),
                            "商品营业额": "",
                            "备注": edit_note.strip(),
                        }])
                        existing_without_old = latest_lazada.drop(index=matches[0])
                        normalized = _normalize_lazada_sales_import(
                            replacement_raw,
                            latest_stock,
                            existing_without_old,
                            entry_method="手动修正",
                        )
                        if normalized["errors"]:
                            raise ValueError("；".join(normalized["errors"]))
                        result = _replace_lazada_sale(
                            latest_lazada,
                            latest_stock,
                            matches[0],
                            normalized["rows"],
                        )
                        with atomic_erp_write():
                            _save_lazada_sales_frames(result["stock"], result["lazada"], write_guard=_assert_legacy_sheet_write_allowed)
                        readback = JIT_fetch(["Stock", LAZADA_SHEET])
                        verified, message = _verify_lazada_sales_commit(
                            normalized["rows"], result["stock"], readback[LAZADA_SHEET], readback["Stock"]
                        )
                        st.session_state.lazada_flash = {
                            "verified": verified,
                            "message": "Lazada 流水和库存已同步修正。" if verified else (
                                f"修改已提交，但回读核对未通过：{message} 请勿重复操作。"
                            ),
                        }
                        st.session_state.lazada_reset_key += 1
                        st.rerun()
                    except Exception as error:
                        st.error(f"修改失败：{error}")

            with revoke_tab:
                st.warning("撤销后，本笔数量会退回货柜库存，并从累计已售中扣回。")
                revoke_confirmed = st.checkbox(
                    "确认撤销这条 Lazada 流水",
                    key=f"lazada_revoke_confirm_{st.session_state.lazada_reset_key}",
                )
                if st.button(
                    "撤销并恢复库存",
                    type="primary",
                    use_container_width=True,
                    disabled=not revoke_confirmed,
                    key="lazada_revoke_submit",
                ):
                    try:
                        fresh = JIT_fetch(["Stock", LAZADA_SHEET])
                        latest_stock = fresh["Stock"]
                        latest_lazada = fresh[LAZADA_SHEET]
                        key_mask = (
                            latest_lazada["Lazada订单号"].fillna("").astype(str).str.strip().eq(str(selected_record["Lazada订单号"]).strip())
                            & latest_lazada["商品名称"].fillna("").astype(str).str.strip().eq(str(selected_record["商品名称"]).strip())
                            & latest_lazada["颜色"].fillna("").astype(str).str.strip().eq(str(selected_record["颜色"]).strip())
                        )
                        matches = latest_lazada.index[key_mask]
                        if len(matches) != 1:
                            raise ValueError("原流水已变化，请刷新后重新选择。")
                        result = _revoke_lazada_sale(latest_lazada, latest_stock, matches[0])
                        with atomic_erp_write():
                            _save_lazada_sales_frames(result["stock"], result["lazada"], write_guard=_assert_legacy_sheet_write_allowed)
                        readback = JIT_fetch(["Stock", LAZADA_SHEET])
                        remaining_mask = (
                            readback[LAZADA_SHEET]["Lazada订单号"].fillna("").astype(str).str.strip().eq(str(selected_record["Lazada订单号"]).strip())
                            & readback[LAZADA_SHEET]["商品名称"].fillna("").astype(str).str.strip().eq(str(selected_record["商品名称"]).strip())
                            & readback[LAZADA_SHEET]["颜色"].fillna("").astype(str).str.strip().eq(str(selected_record["颜色"]).strip())
                        )
                        expected_stock_row = result["stock"][
                            result["stock"]["商品名称"].fillna("").astype(str).str.strip().eq(str(selected_record["商品名称"]).strip())
                            & result["stock"]["颜色"].fillna("").astype(str).str.strip().eq(str(selected_record["颜色"]).strip())
                        ]
                        actual_stock_row = readback["Stock"][
                            readback["Stock"]["商品名称"].fillna("").astype(str).str.strip().eq(str(selected_record["商品名称"]).strip())
                            & readback["Stock"]["颜色"].fillna("").astype(str).str.strip().eq(str(selected_record["颜色"]).strip())
                        ]
                        stock_columns = ["展示数量", "货柜数量", "储物间数量", "已售出数量", "总库存"]
                        revoke_verified = (
                            not remaining_mask.any()
                            and len(expected_stock_row) == 1
                            and len(actual_stock_row) == 1
                            and all(
                                to_int(expected_stock_row.iloc[0][column])
                                == to_int(actual_stock_row.iloc[0][column])
                                for column in stock_columns
                            )
                        )
                        st.session_state.lazada_flash = {
                            "verified": revoke_verified,
                            "message": (
                                "Lazada 流水已撤销，数量已退回货柜库存。"
                                if revoke_verified
                                else "撤销已提交，但自动回读未能确认完整结果。请先刷新核对，不要重复撤销。"
                            ),
                        }
                        st.session_state.lazada_reset_key += 1
                        st.rerun()
                    except Exception as error:
                        st.error(f"撤销失败：{error}")

# =========================================================================================
# ================================== 🚀 Admin 专属代码 ======================================
# =========================================================================================
if is_admin:
    with t1:
        f_opts_stk = df_stock.copy()
        stock_list_labels = []
        if not f_opts_stk.empty:
            f_opts_stk['disp_name'] = translate_series(f_opts_stk['商品名称']).fillna('').astype(str)
            f_opts_stk['disp_color'] = translate_series(f_opts_stk['颜色']).fillna('').astype(str)
            f_opts_stk['label'] = f_opts_stk['disp_name'] + " (" + f_opts_stk['disp_color'] + ")"
            stock_list_labels = f_opts_stk['label'].tolist()
            
        inv_live_tab, inv_recon_tab, inv_ops_tab, inv_logs_tab = st.tabs(["📍 实时库存", "📦 档期库存复盘", "🧾 出入库/盘点操作", "📜 底单流水"])
        with inv_live_tab:
            render_inventory_snapshot('admin')

        with inv_ops_tab:
            st.subheader("🧾 出入库/盘点操作")
            t1_a, t1_d, t1_e, t1_b, t1_c = st.tabs(["📥 补货入库 (Restock)", "📤 批量入库", "📋 批量盘点", "🔄 货位调拨 (Transfer)", "⚖️ 盘点平账 (Adjust)"])
        
        with t1_a:
            with st.form("form_restock"):
                c1, c2, c3 = st.columns(3)
                r_sku = c1.selectbox("选择到货商品", stock_list_labels) if stock_list_labels else c1.selectbox("选择到货商品", ["请先在侧边栏新增商品"])
                r_date = c2.date_input("入库日期", value=datetime.now())
                r_loc = c3.selectbox("卸货存放至", ["储物间数量", "货柜数量", "展示数量"])
                
                c4, c5, c6 = st.columns(3)
                r_qty = c4.number_input("入库数量", min_value=1, step=1, value=50)
                r_cost = c5.number_input("此批单件进价 ($) - 留空不改", value=0.0, format="%.2f")
                r_note = c6.text_input("备注单号或说明", placeholder="如：国内空运第3批...")
                
                if st.form_submit_button("✅ 确认入库", type="primary", use_container_width=True):
                    if stock_list_labels:
                        fresh = JIT_fetch([STOCK_SHEET, RESTOCK_SHEET])
                        latest_stock = fresh[STOCK_SHEET]
                        latest_restock = fresh[RESTOCK_SHEET]
                        
                        sel_disp_name = r_sku.rsplit(" (", 1)[0]
                        sel_disp_color = r_sku.rsplit(" (", 1)[1].replace(")", "")
                        real_name = t_val(sel_disp_name, 'cn')
                        real_color = t_val(sel_disp_color, 'cn')
                        
                        match_idx = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(real_name).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(real_color).strip())].index
                        if not match_idx.empty:
                            idx = match_idx[0]
                            latest_stock.at[idx, r_loc] = to_int(latest_stock.at[idx, r_loc]) + r_qty
                            latest_stock.at[idx, '总库存'] = recalc_total_stock(latest_stock, idx)
                            if r_cost > 0: latest_stock.at[idx, '进价成本'] = r_cost 
                                
                            new_log = pd.DataFrame([[
                                r_date.strftime("%Y/%m/%d"), "入库", real_name, real_color, r_qty, 
                                f"存入: {r_loc.replace('数量','')}", r_cost, r_note
                            ]], columns=RESTOCK_COLS)
                            
                            latest_restock = pd.concat([new_log, latest_restock], ignore_index=True)
                            with atomic_erp_write():
                                save_data(latest_stock, STOCK_SHEET)
                                save_data(latest_restock, RESTOCK_SHEET)
                            st.success(f"🎉 补货成功！已入库 {r_qty} 件至【{r_loc.replace('数量','')}】。")
                            st.rerun()
                        else:
                            st.error(f"⚠️ 找不到对应商品：{real_name} ({real_color})，请检查是否已被删除。")

        with t1_d:
            render_bulk_inventory_import()
        with t1_e:
            st.markdown("### 📋 批量盘点覆盖")
            inventory_count_mode = st.radio(
                "盘点方式",
                ["完整盘点覆盖", "部分库位更新"],
                index=0,
                horizontal=True,
                key="inventory_count_mode",
            )
            inventory_count_full_override = (
                inventory_count_mode == "完整盘点覆盖"
            )
            if inventory_count_full_override:
                st.info(
                    f"模板已自动填入当前 **{ACTIVE_SYSTEM_CONFIG['label']}** "
                    "的商品名称和颜色。完整盘点会覆盖所有库存位置，空白按 0 处理。"
                )
            else:
                st.info(
                    f"模板已自动填入当前 **{ACTIVE_SYSTEM_CONFIG['label']}** "
                    "的商品名称和颜色。部分更新只修改填写的库存位置；"
                    "空白保留旧值，填写 0 才会归零。"
                )
            count_flash = st.session_state.pop("inventory_count_flash", None)
            if count_flash:
                if count_flash.get("verified"):
                    st.success(count_flash.get("message", "批量盘点完成。"))
                else:
                    st.warning(count_flash.get("message", "批量盘点回读核对未完成。"))

            count_top1, count_top2 = st.columns(2)
            inventory_count_date = count_top1.date_input(
                "盘点日期",
                value=datetime.now().date(),
                key="inventory_count_date",
            )
            inventory_count_name = count_top2.text_input(
                "盘点批次名称（选填）",
                placeholder="例如：新快闪前总盘点",
                key="inventory_count_name",
            )
            if df_stock.empty:
                st.warning("当前系统没有 SKU，暂时无法生成盘点模板。")
            else:
                st.download_button(
                    "⬇️ 下载当前库存盘点模板",
                    data=_build_inventory_count_template_bytes(df_stock),
                    file_name=f"Taka_{ACTIVE_SYSTEM_CONFIG['label']}_盘点覆盖模板.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                    key="download_inventory_count_template",
                )

            inventory_count_upload = st.file_uploader(
                "上传盘点文件",
                type=["xlsx", "csv"],
                key="inventory_count_file",
                help="请使用上方按钮生成的当前库存模板。",
            )
            if inventory_count_upload is not None:
                count_file_bytes = inventory_count_upload.getvalue()
                try:
                    if inventory_count_upload.name.lower().endswith(".csv"):
                        inventory_count_raw = pd.read_csv(
                            BytesIO(count_file_bytes), dtype=object
                        )
                    else:
                        inventory_count_raw = pd.read_excel(
                            BytesIO(count_file_bytes), sheet_name=0, dtype=object
                        )
                except Exception as count_read_error:
                    inventory_count_raw = None
                    st.error(
                        "盘点文件无法读取，请重新下载模板。"
                        f"错误：{count_read_error}"
                    )

                if inventory_count_raw is not None:
                    count_normalized = _normalize_inventory_count_import(
                        inventory_count_raw,
                        df_stock,
                        blank_as_zero=inventory_count_full_override,
                    )
                    count_rows = count_normalized["rows"]
                    count_errors = list(count_normalized["errors"])
                    count_warnings = list(count_normalized["warnings"])
                    count_preview = _build_inventory_count_preview(
                        count_rows, df_stock
                    )
                    changed_count_preview = count_preview[
                        count_preview.get("状态", pd.Series(dtype="object")).eq("将调整")
                    ].copy()
                    count_surplus = int(
                        changed_count_preview.get(
                            "可售库存差额", pd.Series(dtype="float64")
                        ).clip(lower=0).sum()
                    )
                    count_shortage = int(
                        -changed_count_preview.get(
                            "可售库存差额", pd.Series(dtype="float64")
                        ).clip(upper=0).sum()
                    )
                    cm1, cm2, cm3, cm4 = st.columns(4)
                    cm1.metric("模板 SKU", len(count_preview))
                    cm2.metric("将调整", f"{len(changed_count_preview)} 个")
                    cm3.metric("可售盘盈", f"{count_surplus} 件")
                    cm4.metric("可售盘亏", f"{count_shortage} 件")

                    for message in count_errors:
                        st.error(message)
                    if count_warnings:
                        with st.expander(
                            f"未填写数量的 SKU（{len(count_warnings)} 条，不会修改）",
                            expanded=False,
                        ):
                            for message in count_warnings:
                                st.caption(message)

                    st.markdown("**账面数→盘点数→差额**")
                    if not count_preview.empty:
                        st.dataframe(
                            count_preview.drop(
                                columns=["_Excel行号"], errors="ignore"
                            ),
                            use_container_width=True,
                            hide_index=True,
                        )

                    confirm_inventory_count = st.checkbox(
                        "我已核对预览差额，确认用盘点数覆盖对应库位",
                        value=False,
                        key="confirm_inventory_count_override",
                    )
                    count_submit_disabled = (
                        bool(count_errors)
                        or changed_count_preview.empty
                        or not confirm_inventory_count
                    )
                    if st.button(
                        "✅ 确认覆盖库存",
                        type="primary",
                        use_container_width=True,
                        disabled=count_submit_disabled,
                        key="submit_inventory_count_override",
                    ):
                        fresh_count = JIT_fetch([STOCK_SHEET, RESTOCK_SHEET])
                        latest_count_stock = fresh_count[STOCK_SHEET]
                        latest_count_restock = fresh_count[RESTOCK_SHEET]
                        final_count_normalized = _normalize_inventory_count_import(
                            inventory_count_raw,
                            latest_count_stock,
                            blank_as_zero=inventory_count_full_override,
                        )
                        final_count_rows = final_count_normalized["rows"]
                        final_count_errors = list(final_count_normalized["errors"])
                        final_count_preview = _build_inventory_count_preview(
                            final_count_rows, latest_count_stock
                        )
                        final_changed_count = final_count_preview[
                            final_count_preview.get(
                                "状态", pd.Series(dtype="object")
                            ).eq("将调整")
                        ]
                        if final_changed_count.empty:
                            final_count_errors.append(
                                "最新后台库存已与盘点数一致，无需重复覆盖。"
                            )

                        if final_count_errors:
                            for message in final_count_errors:
                                st.error(message)
                        else:
                            count_now = datetime.now()
                            count_seed = (
                                f"{count_now.isoformat()}|{inventory_count_upload.name}|"
                                f"{st.session_state.get('current_user', '店长')}"
                            )
                            count_suffix = hashlib.sha1(
                                count_seed.encode("utf-8")
                            ).hexdigest()[:4].upper()
                            inventory_count_batch_id = (
                                f"COUNT-{count_now.strftime('%Y%m%d-%H%M%S')}-"
                                f"{count_suffix}"
                            )
                            applied_count = _apply_inventory_count_import(
                                final_count_rows,
                                latest_count_stock,
                                latest_count_restock,
                                count_date=inventory_count_date.strftime("%Y/%m/%d"),
                                batch_id=inventory_count_batch_id,
                                upload_timestamp=count_now.strftime("%Y-%m-%d %H:%M:%S"),
                                batch_name=inventory_count_name,
                            )
                            try:
                                with atomic_erp_write():
                                    _save_bulk_inventory_frames(
                                        applied_count["stock"], applied_count["restock"], STOCK_SHEET,
                                        RESTOCK_SHEET, write_guard=_assert_legacy_sheet_write_allowed,
                                    )
                            except Exception as count_save_error:
                                st.error(
                                    "批量盘点未能提交，后台没有返回成功。"
                                    f"请检查网络后重试。错误：{count_save_error}"
                                )
                            else:
                                count_readback = JIT_fetch(
                                    [STOCK_SHEET, RESTOCK_SHEET]
                                )
                                count_verified, count_verify_message = (
                                    _verify_bulk_inventory_commit(
                                        applied_count["stock"],
                                        count_readback[STOCK_SHEET],
                                        count_readback[RESTOCK_SHEET],
                                        final_count_rows,
                                        inventory_count_batch_id,
                                        applied_count["summary"]["流水数"],
                                    )
                                )
                                summary = applied_count["summary"]
                                if count_verified:
                                    count_message = (
                                        f"批量盘点完成：调整 {summary['调整SKU数']} 个 SKU，"
                                        f"可售盘盈 {summary['盘盈件数']} 件，"
                                        f"可售盘亏 {summary['盘亏件数']} 件。"
                                    )
                                else:
                                    count_message = (
                                        f"批次 {inventory_count_batch_id} 已提交，"
                                        f"但自动回读核对未完成：{count_verify_message} "
                                        "请先查看底单流水，不要立即重复上传。"
                                    )
                                st.session_state["inventory_count_flash"] = {
                                    "verified": count_verified,
                                    "message": count_message,
                                }
                                st.rerun()

        with t1_b:
            with st.form("form_transfer"):
                c1, c2, c3, c4 = st.columns(4)
                t_sku = c1.selectbox("选择调拨商品", stock_list_labels, key="t_sku") if stock_list_labels else c1.selectbox("选择", ["空"])
                t_src = c2.selectbox("从何处移出 (源)", ["储物间数量", "货柜数量", "展示数量"])
                t_dst = c3.selectbox("移到何处去 (目标)", ["货柜数量", "展示数量", "储物间数量"])
                t_qty = c4.number_input("移动数量", min_value=1, step=1, value=10)
                
                if st.form_submit_button("🔄 确认移库", type="primary", use_container_width=True):
                    if stock_list_labels and t_src != t_dst:
                        fresh = JIT_fetch([STOCK_SHEET, RESTOCK_SHEET])
                        latest_stock = fresh[STOCK_SHEET]
                        latest_restock = fresh[RESTOCK_SHEET]
                        
                        sel_disp_name = t_sku.rsplit(" (", 1)[0]
                        sel_disp_color = t_sku.rsplit(" (", 1)[1].replace(")", "")
                        real_name = t_val(sel_disp_name, 'cn')
                        real_color = t_val(sel_disp_color, 'cn')
                        
                        match_idx = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(real_name).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(real_color).strip())].index
                        if not match_idx.empty:
                            idx = match_idx[0]
                            curr_src_qty = to_int(latest_stock.at[idx, t_src])
                            if curr_src_qty < t_qty:
                                st.error(f"⚠️ {t_src.replace('数量','')} 库存不足！仅剩 {curr_src_qty} 件。")
                            else:
                                latest_stock.at[idx, t_src] = curr_src_qty - t_qty
                                latest_stock.at[idx, t_dst] = to_int(latest_stock.at[idx, t_dst]) + t_qty
                                
                                new_log = pd.DataFrame([[
                                    datetime.now().strftime("%Y/%m/%d"), "调拨", real_name, real_color, t_qty, 
                                    f"{t_src.replace('数量','')} -> {t_dst.replace('数量','')}", 0, "内部货架整理"
                                ]], columns=RESTOCK_COLS)
                                
                                latest_restock = pd.concat([new_log, latest_restock], ignore_index=True)
                                with atomic_erp_write():
                                    save_data(latest_stock, STOCK_SHEET)
                                    save_data(latest_restock, RESTOCK_SHEET)
                                st.success("✅ 移库成功！总库存数量不变。")
                                st.rerun()
                        else:
                            st.error(f"⚠️ 找不到对应商品：{real_name} ({real_color})。")

        with t1_c:
            with st.form("form_adjust"):
                c1, c2, c3, c4 = st.columns(4)
                a_sku = c1.selectbox("选择需平账商品", stock_list_labels, key="a_sku") if stock_list_labels else c1.selectbox("选择", ["空"])
                a_loc = c2.selectbox("发生差异的库位", ["货柜数量", "展示数量", "储物间数量", "坏货数量"])
                a_diff = c3.number_input("盘点差异 (+为盘盈, -为盘亏丢失)", value=0, step=1, help="例如发现被偷了1件，填 -1")
                a_note = c4.text_input("平账原因 (必填)", placeholder="例如：盘点发现丢失...")
                
                submitted = st.form_submit_button("⚖️ 确认记账", type="primary", use_container_width=True)
                if submitted:
                    if not stock_list_labels or a_sku == "空":
                        st.error("⚠️ 当前没有可供平账的商品档案！")
                    elif a_diff == 0:
                        st.error("⚠️ 盘点差异不能为 0！(填0等于没修改库存)")
                    elif a_note.strip() == "":
                        st.error("⚠️ 平账原因不能为空！请简要填写由于什么导致的差异，方便查账。")
                    else:
                        fresh = JIT_fetch([STOCK_SHEET, RESTOCK_SHEET])
                        latest_stock = fresh[STOCK_SHEET]
                        latest_restock = fresh[RESTOCK_SHEET]
                        
                        sel_disp_name = a_sku.rsplit(" (", 1)[0]
                        sel_disp_color = a_sku.rsplit(" (", 1)[1].replace(")", "")
                        real_name = t_val(sel_disp_name, 'cn')
                        real_color = t_val(sel_disp_color, 'cn')
                        
                        match_idx = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(real_name).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(real_color).strip())].index
                        if not match_idx.empty:
                            idx = match_idx[0]
                            latest_stock.at[idx, a_loc] = to_int(latest_stock.at[idx, a_loc]) + a_diff
                            if a_loc != '坏货数量':
                                latest_stock.at[idx, '总库存'] = recalc_total_stock(latest_stock, idx)
                            
                            adj_type = "盘盈" if a_diff > 0 else "盘亏"
                            new_log = pd.DataFrame([[
                                datetime.now().strftime("%Y/%m/%d"), adj_type, real_name, real_color, a_diff, 
                                f"库位: {a_loc.replace('数量','')}", 0, a_note
                            ]], columns=RESTOCK_COLS)
                            
                            latest_restock = pd.concat([new_log, latest_restock], ignore_index=True)
                            with atomic_erp_write():
                                save_data(latest_stock, STOCK_SHEET)
                                save_data(latest_restock, RESTOCK_SHEET)
                            st.success(f"✅ 盘点账目已抹平！记录类型：{adj_type}。")
                            st.rerun()
                        else:
                            st.error(f"⚠️ 找不到对应商品：{real_name} ({real_color})。")

        with inv_recon_tab:
            st.subheader("📦 档期库存复盘")
            st.caption("用于查一个档期从期初库存、入库、销售、盘点调整到当前库存的完整链路。旧档期自动倒推；新档期可锁定开档快照。")

            campaigns_for_inventory = _campaign_options()
            period_mode_options = ["临时日期范围"]
            if campaigns_for_inventory:
                period_mode_options.insert(0, "选择已保存档期")
            period_mode = st.radio("选择复盘方式", period_mode_options, horizontal=True, key="inventory_recon_mode")

            if period_mode == "选择已保存档期" and campaigns_for_inventory:
                period_labels = list(campaigns_for_inventory.keys())
                selected_period_label = st.selectbox("选择档期", period_labels, key="inventory_recon_campaign")
                inv_period_name, inv_start, inv_end = campaigns_for_inventory[selected_period_label]
            else:
                inv_start, inv_end = date_range_picker("📅 临时库存复盘日期区间", "📅 Temporary Inventory Reconciliation Range", key="inventory_recon_temp_range")
                inv_period_name = f"临时库存复盘 {inv_start} 至 {inv_end}"

            inv_period_key = _period_inventory_key(inv_period_name, inv_start, inv_end)
            st.info(f"当前复盘区间：**{inv_period_name}** ｜ **{inv_start} 至 {inv_end}**")

            locked_rows = pd.DataFrame()
            if not df_inventory_snapshot.empty:
                locked_rows = df_inventory_snapshot[df_inventory_snapshot['档期键'].astype(str).str.strip() == inv_period_key].copy()
            if locked_rows.empty:
                st.warning("这个档期还没有开档快照。当前期初库存会使用历史流水自动倒推。")
            else:
                latest_snapshot_date = locked_rows['快照日期'].astype(str).replace('', pd.NA).dropna()
                latest_snapshot_text = latest_snapshot_date.iloc[-1] if not latest_snapshot_date.empty else "已记录"
                st.success(f"这个档期已有开档快照：{len(locked_rows)} 条 SKU 记录｜最近快照：{latest_snapshot_text}")

            snap_col1, snap_col2 = st.columns([1, 2])
            snapshot_button_label = "🔒 锁定本档期开档库存" if locked_rows.empty else "🔁 重新锁定本档期开档库存（最新一次为准）"
            if snap_col1.button(snapshot_button_label, type="primary", use_container_width=True, key="lock_inventory_opening_snapshot"):
                if df_stock.empty:
                    st.error("当前没有库存商品，无法锁定快照。")
                else:
                    fresh = JIT_fetch([INVENTORY_SNAPSHOT_SHEET, STOCK_SHEET])
                    latest_snapshots = fresh[INVENTORY_SNAPSHOT_SHEET]
                    latest_stock = fresh[STOCK_SHEET]
                    snapshot_date = datetime.now().strftime("%Y/%m/%d")
                    snapshot_rows = []
                    for _, row in latest_stock.iterrows():
                        real_name = str(row.get('商品名称', '')).strip()
                        real_color = str(row.get('颜色', '')).strip()
                        if not real_name and not real_color:
                            continue
                        location_total = sum(to_int(row.get(col, 0)) for col in ['展示数量', '货柜数量', '储物间数量'])
                        opening_stock = location_total if location_total > 0 else to_int(row.get('总库存', 0))
                        snapshot_rows.append([
                            inv_period_key,
                            inv_period_name,
                            pd.to_datetime(inv_start).strftime("%Y/%m/%d"),
                            pd.to_datetime(inv_end).strftime("%Y/%m/%d"),
                            snapshot_date,
                            real_name,
                            real_color,
                            opening_stock,
                            st.session_state.get("current_user", "店长"),
                            "开档库存快照",
                        ])
                    if snapshot_rows:
                        append_rows_data(INVENTORY_SNAPSHOT_SHEET, snapshot_rows, INVENTORY_SNAPSHOT_COLS)
                        st.success(f"已锁定 {len(snapshot_rows)} 个 SKU 的开档库存快照。")
                        st.rerun()
                    else:
                        st.warning("没有可锁定的 SKU。")
            snap_col2.caption("锁定快照只新增记录，不会修改库存、销售或补货流水。若重复锁定，同一档期会以最新一次快照为准。")

            recon_df = compute_period_inventory_reconciliation(
                df_stock,
                df_sales,
                df_restock,
                inv_start,
                inv_end,
                snapshot_df=df_inventory_snapshot,
                period_key=inv_period_key,
                period_name=inv_period_name,
                staff_purchase_df=df_staff_purchase,
            )

            if recon_df.empty:
                st.info("这个区间暂无可复盘的库存数据。")
            else:
                recon_view = get_f(recon_df, q).copy()
                if recon_view.empty:
                    st.info("没有符合全局搜索条件的库存复盘数据。")
                else:
                    recon_view['售罄率%'] = (pd.to_numeric(recon_view['售罄率'], errors='coerce').fillna(0) * 100).round(1)
                    diff_abs = pd.to_numeric(recon_view['库存差异'], errors='coerce').fillna(0).abs().sum()
                    diff_sku_count = int((pd.to_numeric(recon_view['库存差异'], errors='coerce').fillna(0) != 0).sum())
                    source_text = " / ".join([f"{k}: {v}" for k, v in recon_view['期初库存来源'].value_counts().to_dict().items()])
                    rc1, rc2, rc3 = st.columns(3)
                    rc1.metric("有差异 SKU", f"{diff_sku_count} 个")
                    rc2.metric("库存差异合计", f"{int(diff_abs)} 件")
                    rc3.metric("期初来源", source_text if source_text else "-")
                    missing_source_count = int((recon_view['期初库存来源'].astype(str) == "缺入库流水").sum())
                    if missing_source_count > 0:
                        st.warning(f"有 {missing_source_count} 个 SKU 缺少截至档期末的入库/初始建档流水。系统不会再硬倒推虚高的期初库存；建议补录入库记录或为新档期锁定开档快照。")

                    show_recon_cols = [
                        'SKU', '期初库存来源', '库存预警', '期初库存', '本期入库', '本期调整', '本期可售量',
                        '本期POS售出', '本期换货净出库', '本期员工内购', '理论期末库存',
                        '当前库存', '库存差异', '差异解释', '售罄率%', '库存年龄天数'
                    ]
                    st.dataframe(
                        recon_view[show_recon_cols].style.format({'售罄率%': '{:.1f}%'}),
                        use_container_width=True,
                        hide_index=True,
                    )
                    st.download_button(
                        "⬇️ 导出库存复盘 CSV",
                        data=convert_df_to_csv(recon_view[show_recon_cols]),
                        file_name=f"Takashimaya_库存复盘_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                        mime="text/csv",
                        use_container_width=True,
                    )

                    st.divider()
                    st.markdown("### 🔍 单 SKU 核账诊断")
                    st.caption("当某个 SKU 库存差异很大时，在这里逐条查看入库、POS、换货、盘点和员工内购流水。")
                    diag_labels = recon_view['SKU'].astype(str).tolist()
                    diag_sku_label = st.selectbox("选择要核账的 SKU", diag_labels, key="inventory_recon_sku_diagnostic")
                    diag_row = recon_view[recon_view['SKU'].astype(str) == str(diag_sku_label)].iloc[0]
                    diag = compute_sku_inventory_diagnostic(
                        df_stock,
                        df_sales,
                        df_restock,
                        df_staff_purchase,
                        inv_start,
                        inv_end,
                        diag_row['商品名称'],
                        diag_row['颜色'],
                        diag_row['期初库存'],
                        diag_row['当前库存'],
                    )
                    ds = diag["summary"]
                    st.info(
                        f"主复盘公式：期初 {ds['期初库存']} + 入库 {ds['本期入库']} + 盘点调整 {ds['本期盘点调整']} "
                        f"- POS正常售出 {ds['POS正常售出']} = 主公式理论库存 {ds['主公式理论库存']}。"
                    )
                    st.warning(
                        f"诊断追加影响：换货净出库 {ds['换货净出库']}，员工内购扣库存 {ds['员工内购扣库存']}。"
                        f"纳入后理论库存 {ds['诊断理论库存']}，当前库存 {ds['当前库存']}，诊断后差异 {ds['诊断后差异']}。"
                    )
                    dm1, dm2, dm3, dm4 = st.columns(4)
                    dm1.metric("主公式差异", f"{ds['主公式差异']} 件")
                    dm2.metric("换货净出库", f"{ds['换货净出库']} 件")
                    dm3.metric("员工内购扣库存", f"{ds['员工内购扣库存']} 件")
                    dm4.metric("诊断后差异", f"{ds['诊断后差异']} 件")

                    raw_tabs = st.tabs(["POS正常销售", "换货 EXC", "入库/盘点/调拨", "员工内购"])
                    raw_specs = [
                        ("normal_sales", raw_tabs[0], ['订单号', '日期', '收银员', '商品名称', '颜色', '销售数量', '成交单价', '总营业额']),
                        ("exchange_sales", raw_tabs[1], ['订单号', '日期', '收银员', '商品名称', '颜色', '销售数量', '成交单价', '总营业额']),
                        ("restock", raw_tabs[2], ['记录日期', '操作类型', '商品名称', '颜色', '变动数量', '库位详情', '备注']),
                        ("staff_purchases", raw_tabs[3], ['内购单号', '日期', '员工姓名', '商品名称', '颜色', '购买数量', '扣款金额', '是否扣库存', '备注']),
                    ]
                    for table_key, tab_obj, cols in raw_specs:
                        with tab_obj:
                            raw_df = diag["tables"][table_key].copy()
                            if raw_df.empty:
                                st.info("这个区间没有相关流水。")
                            else:
                                show_cols = [c for c in cols if c in raw_df.columns]
                                st.dataframe(raw_df[show_cols], use_container_width=True, hide_index=True)
        with inv_logs_tab:
            st.subheader("📜 底单流水")
            st.caption("查看所有补货、调拨、盘盈、盘亏等 ERP 底单记录。")
            df_r_disp = get_f(df_restock, q).copy()
            df_r_disp['操作类型'] = translate_series(df_r_disp['操作类型'])
            df_r_disp['商品名称'] = translate_series(df_r_disp['商品名称'])
            df_r_disp['颜色'] = translate_series(df_r_disp['颜色'])
            if st.session_state.lang == 'en': df_r_disp.rename(columns=col_map, inplace=True)
            st.dataframe(df_r_disp, use_container_width=True)

    with t2:
        # 🔥 调用统一的 POS 收银引擎
        render_pos_engine('admin')
        
        st.divider()
        st.markdown("### 📝 销售流水编辑与防飞单机制")
        if st.session_state.get("last_order_id"):
            st.success(f"✅ 刚刚已写入销售流水：{st.session_state.last_order_id}。最新流水会显示在下方最上面。")
        if st.button("🔄 手动刷新销售流水", use_container_width=True, key="btn_refresh_sales_table_admin"):
            st.session_state.sheet_versions[SALES_SHEET] = st.session_state.sheet_versions.get(SALES_SHEET, 0) + 1
            st.session_state.sales_reset_key += 1
            st.rerun()
        f_sl = sort_sales_latest_first(get_f(df_sales, q))
        if not f_sl.empty:
            try:
                fx_feed = _fetch_daily_cny_per_sgd()
                fx_feed_error = False
            except Exception:
                fx_feed = {"rate": 0.0, "date": "", "source": "ECB"}
                fx_feed_error = True

            with st.expander("💱 汇率成本模型（管理员估算）", expanded=False):
                fx_c1, fx_c2 = st.columns(2)
                fx_benchmark_rate = fx_c1.number_input(
                    "原进价基准汇率（1 SGD = CNY）",
                    min_value=0.0001,
                    value=5.3000,
                    step=0.0100,
                    format="%.4f",
                    key="admin_sales_fx_benchmark_rate",
                )
                fx_current_rate = fx_c2.number_input(
                    "当日参考汇率（1 SGD = CNY）",
                    min_value=0.0000,
                    value=round(float(fx_feed.get("rate", 0.0)), 4),
                    step=0.0100,
                    format="%.4f",
                    key="admin_sales_fx_current_rate",
                )
                if fx_feed_error:
                    st.warning("ECB 当日参考汇率暂时无法取得；输入手动汇率后仍可使用估算模型。")
                else:
                    st.caption(
                        f"参考数据：{fx_feed['source']} · {fx_feed['date']} · "
                        f"1 SGD = {fx_feed['rate']:.4f} CNY"
                    )
                st.caption("该结果是参考汇率估算，不代表银行或厂商最终结算汇率。")

            fx_model_enabled = (
                math.isfinite(float(fx_benchmark_rate))
                and math.isfinite(float(fx_current_rate))
                and float(fx_benchmark_rate) > 0
                and float(fx_current_rate) > 0
            )
            f_sl_sel = f_sl.copy()
            # 保留这条流水在 Sales 表里的原始行号，用来做“单条精确撤销”。
            # 这列会被隐藏，不展示给用户。
            f_sl_sel['__sales_source_index'] = f_sl_sel.index.astype(int)
            f_sl_sel['__sku_original_name'] = f_sl_sel['商品名称'].astype(str)
            f_sl_sel['__sku_original_color'] = f_sl_sel['颜色'].astype(str)
            
            f_sl_sel['成交单价'] = pd.to_numeric(f_sl_sel['成交单价'], errors='coerce').fillna(0.0)
            f_sl_sel['总营业额'] = pd.to_numeric(f_sl_sel['总营业额'], errors='coerce').fillna(0.0)

            if fx_model_enabled:
                f_sl_sel = _apply_sales_fx_model(
                    f_sl_sel,
                    df_stock,
                    benchmark_rate=fx_benchmark_rate,
                    current_rate=fx_current_rate,
                )
            
            f_sl_sel['商品名称'] = translate_series(f_sl_sel['商品名称'])
            f_sl_sel['颜色'] = translate_series(f_sl_sel['颜色'])
            
            fx_column_map = {
                '人民币进价': 'Purchase Cost CNY',
                '档案进价 SGD': 'Recorded Cost SGD',
                '今日汇率估算进价 SGD': 'FX-estimated Cost SGD',
                '汇率成本差/件': 'FX Cost Difference / Item',
                '本单汇率影响': 'FX Impact / Sale',
                '汇率后估算毛利': 'FX-adjusted Estimated Margin',
            }
            if st.session_state.lang == 'en':
                f_sl_sel.rename(columns={**col_map, **fx_column_map}, inplace=True)
            sales_name_col = 'Product' if st.session_state.lang == 'en' else '商品名称'
            u_col = 'Unit Price' if st.session_state.lang == 'en' else '成交单价'
            t_col = 'Total Amount' if st.session_state.lang == 'en' else '总营业额'
            rmb_cost_col = 'Purchase Cost CNY' if st.session_state.lang == 'en' else '人民币进价'
            fx_money_cols = list(fx_column_map.values()) if st.session_state.lang == 'en' else list(fx_column_map.keys())
            money_formats = {u_col: '${:.2f}', t_col: '${:.2f}'}
            money_formats.update({column: '${:.2f}' for column in fx_money_cols if column in f_sl_sel.columns and column != rmb_cost_col})
            if rmb_cost_col in f_sl_sel.columns:
                money_formats[rmb_cost_col] = '¥{:.2f}'
            styled_sl = f_sl_sel.style.format(money_formats, na_rep='—').map(
                lambda _: 'color: #0b65c2; text-decoration: underline;', subset=[sales_name_col]
            )
            
            visible_sales_cols = [c for c in f_sl_sel.columns if not c.startswith('__')]
            
            sales_event = st.dataframe(
                styled_sl, 
                column_config={
                    '__sales_source_index': None,
                    '__sku_original_name': None, '__sku_original_color': None,
                    sales_name_col: st.column_config.TextColumn(sales_name_col, help='点击商品名查看详情；点击其他数据可撤销流水'),
                }, 
                column_order=visible_sales_cols,
                use_container_width=True, hide_index=True, 
                on_select='rerun', selection_mode='single-cell',
                key=f"sales_detail_table_{st.session_state.sales_reset_key}"
            )

            sel = pd.DataFrame()
            if sales_event.selection.cells:
                row_pos, clicked_col = sales_event.selection.cells[0]
                if 0 <= row_pos < len(f_sl_sel):
                    clicked_row = f_sl_sel.iloc[row_pos]
                    if clicked_col == sales_name_col:
                        st.session_state.sales_reset_key += 1
                        show_sku_detail(str(clicked_row['__sku_original_name']), str(clicked_row['__sku_original_color']))
                    else:
                        sel = f_sl_sel.iloc[[row_pos]]
            
            if not sel.empty:
                if len(sel) > 1:
                    st.warning("⚠️ 为了防止误删，现在不支持批量撤销。请只勾选 1 条销售流水。")
                    st.button("🔄 取消所有选中", key="btn_cancel_sales", on_click=clear_sales)
                else:
                    r_del = sel.iloc[0]
                    del_order_id = str(r_del['Order ID' if st.session_state.lang == 'en' else '订单号']).strip()
                    del_product = str(r_del['__sku_original_name']).strip()
                    del_variant = str(r_del['__sku_original_color']).strip()
                    del_qty = to_int(r_del['Qty' if st.session_state.lang == 'en' else '销售数量'])
                    del_amount = to_float(r_del['Total Amount' if st.session_state.lang == 'en' else '总营业额'])
                    st.warning(f"即将撤销 1 条销售流水：`{del_order_id}` / `{del_product} ({del_variant})` / 数量 `{del_qty}` / 金额 `${del_amount:.2f}`。此操作会同步回补库存。")

                    sc1, sc2, _ = st.columns([1.8, 1.5, 4])
                    with sc1:
                        if st.button("🗑️ 确认撤销这 1 条流水", type="primary"):
                            fresh = JIT_fetch([STOCK_SHEET, SALES_SHEET])
                            latest_stock = fresh[STOCK_SHEET]
                            latest_sales = fresh[SALES_SHEET]
                            
                            real_n = t_val(del_product, 'cn')
                            real_c = t_val(del_variant, 'cn')
                            q_val = del_qty

                            try:
                                source_idx = int(float(r_del.get('__sales_source_index', -1)))
                            except Exception:
                                source_idx = -1

                            t_idx = None
                            if source_idx in latest_sales.index:
                                row_check = latest_sales.loc[source_idx]
                                same_row = (
                                    str(row_check.get('订单号', '')).strip() == del_order_id and
                                    str(row_check.get('商品名称', '')).strip() == str(real_n).strip() and
                                    str(row_check.get('颜色', '')).strip() == str(real_c).strip() and
                                    to_int(row_check.get('销售数量', 0)) == q_val
                                )
                                if same_row:
                                    t_idx = source_idx

                            if t_idx is None:
                                cond = (latest_sales['订单号'].astype(str).str.strip() == del_order_id) & \
                                       (latest_sales['商品名称'].astype(str).str.strip() == str(real_n).strip()) & \
                                       (latest_sales['颜色'].astype(str).str.strip() == str(real_c).strip()) & \
                                       (pd.to_numeric(latest_sales['销售数量'], errors='coerce').fillna(0).astype(int) == q_val)
                                match_idxs = latest_sales[cond].index.tolist()
                                if len(match_idxs) == 1:
                                    t_idx = match_idxs[0]
                                elif len(match_idxs) > 1:
                                    st.error("⚠️ 检测到多条完全相似的流水。为防止误删，请先点「手动刷新销售流水」后再试。")
                                    st.stop()
                                else:
                                    st.error("⚠️ 未在云端找到这条流水，可能已被删除或页面不是最新。请先手动刷新。")
                                    st.stop()

                            m = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(real_n).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(real_c).strip())].index
                            if not m.empty:
                                latest_stock.at[m[0], '货柜数量'] = to_int(latest_stock.at[m[0], '货柜数量']) + q_val
                                latest_stock.at[m[0], '已售出数量'] = to_int(latest_stock.at[m[0], '已售出数量']) - q_val
                                latest_stock.at[m[0], '总库存'] = recalc_total_stock(latest_stock, m[0])

                            latest_sales = latest_sales.drop(index=t_idx).reset_index(drop=True)
                            with atomic_erp_write():
                                save_data(latest_stock, STOCK_SHEET)
                                save_data(latest_sales, SALES_SHEET)
                            st.session_state.sales_reset_key += 1
                            st.success("✅ 已精确撤销 1 条销售流水。")
                            st.rerun()
                    with sc2:
                        st.button("🔄 取消所有选中", key="btn_cancel_sales", on_click=clear_sales)

                if len(sel) == 1:
                    st.markdown("### ⚙️ 修改此笔流水 (Edit Log)")
                    r = sel.iloc[0]
                    real_n = t_val(r['Product' if st.session_state.lang == 'en' else '商品名称'], 'cn')
                    real_c = t_val(r['Variant' if st.session_state.lang == 'en' else '颜色'], 'cn')
                    o_id = str(r['Order ID' if st.session_state.lang == 'en' else '订单号']).strip()
                    o_dt = str(r['Date' if st.session_state.lang == 'en' else '日期']).strip()
                    o_qty = to_int(r['Qty' if st.session_state.lang == 'en' else '销售数量'])
                    o_prc = to_float(r['Unit Price' if st.session_state.lang == 'en' else '成交单价'])

                    f_opts_stk = df_stock.copy()
                    f_opts_stk['dn'] = translate_series(f_opts_stk['商品名称']).fillna('').astype(str)
                    f_opts_stk['dc'] = translate_series(f_opts_stk['颜色']).fillna('').astype(str)
                    f_opts_stk['label'] = f_opts_stk['dn'] + " (" + f_opts_stk['dc'] + ")"
                    stk_lbls = f_opts_stk['label'].tolist()
                    
                    curr_lbl = f"{t_val(real_n, 'en' if st.session_state.lang == 'en' else 'cn')} ({t_val(real_c, 'en' if st.session_state.lang == 'en' else 'cn')})"
                    if curr_lbl not in stk_lbls: stk_lbls.insert(0, curr_lbl)
                    
                    with st.form("edit_sale_form_admin"):
                        e_c1, e_c2, e_c3, e_c4 = st.columns(4)
                        try: parsed_date = pd.to_datetime(o_dt).date()
                        except: parsed_date = datetime.now().date()
                        
                        e_date = e_c1.date_input("交易日期 Date", value=parsed_date)
                        e_prod = e_c2.selectbox("商品 Product", stk_lbls, index=stk_lbls.index(curr_lbl))
                        e_qty = e_c3.number_input("数量 Qty", value=o_qty, min_value=1)
                        e_price = e_c4.number_input("单价 Price ($)", value=o_prc, format="%.2f")
                        
                        if st.form_submit_button("💾 保存修改 (Save)", type="primary"):
                            fresh = JIT_fetch([STOCK_SHEET, SALES_SHEET])
                            latest_stock = fresh[STOCK_SHEET]
                            latest_sales = fresh[SALES_SHEET]
                            
                            cond = (latest_sales['订单号'].astype(str).str.strip() == o_id) & \
                                   (latest_sales['商品名称'].astype(str).str.strip() == str(real_n).strip()) & \
                                   (latest_sales['颜色'].astype(str).str.strip() == str(real_c).strip()) & \
                                   (pd.to_numeric(latest_sales['销售数量'], errors='coerce').fillna(0).astype(int) == o_qty)
                            
                            true_idx = latest_sales[cond].index
                            if not true_idx.empty:
                                t_idx = true_idx[0]
                                m_old = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(real_n).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(real_c).strip())].index
                                if not m_old.empty:
                                    latest_stock.at[m_old[0], '货柜数量'] = to_int(latest_stock.at[m_old[0], '货柜数量']) + o_qty
                                    latest_stock.at[m_old[0], '已售出数量'] = to_int(latest_stock.at[m_old[0], '已售出数量']) - o_qty
                                    latest_stock.at[m_old[0], '总库存'] = recalc_total_stock(latest_stock, m_old[0])
                                    
                                new_n = t_val(e_prod.rsplit(" (", 1)[0], 'cn')
                                new_c = t_val(e_prod.rsplit(" (", 1)[1].replace(")", ""), 'cn')
                                
                                m_new = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(new_n).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(new_c).strip())].index
                                if not m_new.empty:
                                    latest_stock.at[m_new[0], '货柜数量'] = to_int(latest_stock.at[m_new[0], '货柜数量']) - e_qty
                                    latest_stock.at[m_new[0], '已售出数量'] = to_int(latest_stock.at[m_new[0], '已售出数量']) + e_qty
                                    latest_stock.at[m_new[0], '总库存'] = recalc_total_stock(latest_stock, m_new[0])
                                    
                                latest_sales.at[t_idx, '日期'] = e_date.strftime("%Y/%m/%d")
                                latest_sales.at[t_idx, '商品名称'] = new_n
                                latest_sales.at[t_idx, '颜色'] = new_c
                                latest_sales.at[t_idx, '销售数量'] = e_qty
                                latest_sales.at[t_idx, '成交单价'] = e_price
                                latest_sales.at[t_idx, '总营业额'] = e_qty * e_price
                                
                                with atomic_erp_write():
                                    save_data(latest_stock, STOCK_SHEET)
                                    save_data(latest_sales, SALES_SHEET)
                                st.session_state.sales_reset_key += 1
                                st.success("✅ 修改成功！"); st.rerun()
                            else:
                                st.error("⚠️ 未在云端找到该流水！可能是已被删除或数量有偏差。")
        else:
            st.info("No logs.")

    with t3:
        st.subheader("📊 财务与客流报表")
        
        t3_start, t3_end = date_range_picker("📅 毛利/客流日期区间", "📅 Margin / Traffic Date Range", key="admin_margin_range_today")
        st.info(f"📅 此看板的财务数据按上方日期区间计算：**{t3_start}** 至 **{t3_end}**")

        if not df_sales.empty:
            df_sales['日期_dt'] = pd.to_datetime(df_sales['日期'], errors='coerce')
            df_sales_clean = df_sales.dropna(subset=['日期_dt']).copy()
            
            if not df_sales_clean.empty:
                f_sales_range = df_sales_clean[(df_sales_clean['日期_dt'] >= pd.Timestamp(t3_start)) & (df_sales_clean['日期_dt'] <= pd.Timestamp(t3_end))].copy()
                
                f_sales_range['销售数量'] = pd.to_numeric(f_sales_range['销售数量'], errors='coerce').fillna(0)
                f_sales_range['总营业额'] = pd.to_numeric(f_sales_range['总营业额'], errors='coerce').fillna(0.0)
                
                # Tab 3 only: normalize and deduplicate the SKU cost lookup before merging.
                # Otherwise duplicate Stock rows can duplicate a sales row during merge and distort margin.
                df_stock_calc = df_stock[['商品名称', '颜色', '进价成本']].copy()
                df_stock_calc['_sku_name'] = df_stock_calc['商品名称'].fillna('').astype(str).str.strip()
                df_stock_calc['_sku_color'] = df_stock_calc['颜色'].fillna('').astype(str).str.strip()
                df_stock_calc['进价成本'] = pd.to_numeric(df_stock_calc['进价成本'], errors='coerce').fillna(0.0)
                df_stock_calc = df_stock_calc.drop_duplicates(subset=['_sku_name', '_sku_color'], keep='last')

                f_sales_range['_sku_name'] = f_sales_range['商品名称'].fillna('').astype(str).str.strip()
                f_sales_range['_sku_color'] = f_sales_range['颜色'].fillna('').astype(str).str.strip()
                f_sales_range = f_sales_range.merge(
                    df_stock_calc[['_sku_name', '_sku_color', '进价成本']],
                    on=['_sku_name', '_sku_color'],
                    how='left'
                )
                f_sales_range['进价成本'] = pd.to_numeric(f_sales_range['进价成本'], errors='coerce').fillna(0.0)
                f_sales_range['具体毛利'] = f_sales_range['总营业额'] - (f_sales_range['销售数量'] * f_sales_range['进价成本'])
                f_sales_range.drop(columns=['_sku_name', '_sku_color'], inplace=True, errors='ignore')
                
                f_sales_range = get_f(f_sales_range, q)
                
                if not f_sales_range.empty:
                    tot_rev = f_sales_range['总营业额'].sum()
                    tot_items = f_sales_range['销售数量'].sum()
                    tot_margin = f_sales_range['具体毛利'].sum()
                    
                    valid_orders = f_sales_range[
                        (~f_sales_range['订单号'].astype(str).str.contains('历史单', na=False)) & 
                        (~f_sales_range['订单号'].astype(str).str.contains('EXC-', na=False))
                    ]
                    order_count = valid_orders['订单号'].nunique()
                    
                    legacy_orders = f_sales_range[f_sales_range['订单号'].astype(str).str.contains('历史单', na=False)]
                    total_order_count = order_count + len(legacy_orders)
                    
                    df_traffic_clean = df_traffic.copy()
                    if not df_traffic_clean.empty:
                        df_traffic_clean['日期_dt'] = pd.to_datetime(df_traffic_clean['日期'], errors='coerce')
                        f_traffic_range = df_traffic_clean[(df_traffic_clean['日期_dt'] >= pd.Timestamp(t3_start)) & (df_traffic_clean['日期_dt'] <= pd.Timestamp(t3_end))]
                        total_traffic = pd.to_numeric(f_traffic_range['有效客流'], errors='coerce').fillna(0).sum()
                    else:
                        total_traffic = 0
                        
                    conv_rate = (total_order_count / total_traffic * 100) if total_traffic > 0 else 0.0
                    acv = tot_rev / total_order_count if total_order_count > 0 else 0
                    upt = tot_items / total_order_count if total_order_count > 0 else 0
                    
                    period = st.radio("维度", ["Daily", "Weekly", "Monthly"], horizontal=True)
                    if "Daily" in period: f_sales_range['周期'] = f_sales_range['日期_dt'].dt.strftime('%Y/%m/%d')
                    elif "Weekly" in period: f_sales_range['周期'] = (f_sales_range['日期_dt'] - pd.to_timedelta(f_sales_range['日期_dt'].dt.dayofweek, unit='D')).dt.strftime('Week of %b %d')
                    else: f_sales_range['周期'] = f_sales_range['日期_dt'].dt.strftime('%Y/%m')
                    
                    summ = f_sales_range.groupby(['周期', '商品名称', '颜色']).agg({'销售数量':'sum', '总营业额':'sum', '具体毛利':'sum'}).reset_index()
                    
                    delta_days = (t3_end - t3_start).days + 1
                    
                    st.markdown(f"### 🏬 核心客流漏斗矩阵 {f'(已过滤: {q})' if q else ''}")
                    m1, m2, m3 = st.columns(3)
                    m1.metric("👁️ 有效总客流 (选中期间)", f"{int(total_traffic)} 人")
                    m2.metric("💳 交易单数", f"{total_order_count} 单")
                    m3.metric("🔄 购买转化率", f"{conv_rate:.1f}%")
                    
                    st.divider()
                    
                    m4, m5, m6 = st.columns(3)
                    m4.metric("💰 总营业额", f"${tot_rev:.2f}")
                    m5.metric("🛒 平均客单价 (ACV)", f"${acv:.2f}")
                    m6.metric("🛍️ 连带率 (UPT)", f"{upt:.2f} 件/单")
                    
                    st.divider()
                    
                    c1, c2, c3, c4 = st.columns(4)
                    c1.metric("具体毛利", f"${tot_margin:.2f}")
                    c2.metric("总售出件数", f"{int(tot_items)} 件")
                    
                    avg_m = tot_margin / tot_rev * 100 if tot_rev > 0 else 0
                    c3.metric("平均毛利率", f"{avg_m:.1f}%")
                    
                    avg_daily = tot_rev / delta_days if delta_days > 0 else 0
                    c4.metric("日均坪效 (每日营收)", f"${avg_daily:.2f}")
                    
                    st.divider()
                    st.markdown("### 📈 营收与毛利走势")
                    chart_data_t3 = summ.groupby('周期')[['总营业额', '具体毛利']].sum().sort_index(ascending=True)
                    if period == "Daily":
                        chart_data_t3.index = chart_data_t3.index.map(_format_chart_date_label)
                    st.bar_chart(chart_data_t3, use_container_width=True)

                    dl_c1, dl_c2 = st.columns([1, 4])
                    with dl_c1:
                        csv_t3 = convert_df_to_csv(summ)
                        st.download_button(
                            label="⬇️ 一键导出毛利报表 (CSV)",
                            data=csv_t3,
                            file_name=f"Takashimaya_毛利报表_{datetime.now().strftime('%Y%m%d')}.csv",
                            mime="text/csv",
                            type="primary"
                        )
                    
                    st.dataframe(summ.sort_values('周期', ascending=False).style.format({'总营业额':"${:.2f}", '具体毛利':"${:.2f}", '销售数量':"{:d}"}), use_container_width=True)
                else:
                    st.info("💡 在选定时间段内没有找到符合搜索条件的销售记录。")
            else:
                st.info("流水表中没有有效的日期数据。")

    with t4:
        st.subheader("👥 员工档案与门禁管理")
        with st.expander("➕ 新增人员档案 (含合作厂商)", expanded=False):
            with st.form("add_employee"):
                c1, c2 = st.columns(2)
                e_name = c1.text_input("人员姓名")
                e_role = c2.selectbox("身份职位", ["店长", "全职店员", "兼职店员", "实习生", "合作厂商", "市场洞察访客", "Jewel运营访客", "其他"])
                c3, c4, c5 = st.columns(3)
                e_wage = c3.number_input("时薪 ($/小时, 厂商填0)", min_value=0.0, step=0.5, value=12.0, format="%.2f")
                e_phone = c4.text_input("联系方式 (选填)")
                e_date = c5.date_input("入职/开通日期", value=datetime.now())
                system_labels = [cfg["label"] for cfg in CATEGORY_SYSTEMS.values()]
                new_staff_system = ('titanium_new' if LEGACY_TITANIUM_PAUSED
                                    else DEFAULT_CATEGORY_SYSTEM)
                e_systems = st.multiselect(
                    "可进入系统",
                    system_labels,
                    default=[CATEGORY_SYSTEMS[new_staff_system]["label"]],
                    help="员工仅能进入获授权且正在运营的系统；多系统员工可自行切换。",
                )
                if st.form_submit_button("保存人员信息"):
                    employee_name_key = e_name.strip().casefold()
                    existing_employee_name_keys = (
                        df_employee["员工姓名"]
                        .fillna("")
                        .astype(str)
                        .str.strip()
                        .str.casefold()
                    )
                    if employee_name_key == "": st.warning("⚠️ 姓名不能为空！")
                    elif not e_systems: st.warning("⚠️ 请至少选择一个可进入系统。")
                    elif existing_employee_name_keys.eq(employee_name_key).any(): st.warning(f"⚠️ 人员 {e_name.strip()} 已经存在！")
                    else:
                        fresh_emp = JIT_fetch([EMP_SHEET])[EMP_SHEET]
                        fresh_employee_name_keys = (
                            fresh_emp["员工姓名"]
                            .fillna("")
                            .astype(str)
                            .str.strip()
                            .str.casefold()
                        )
                        if fresh_employee_name_keys.eq(employee_name_key).any():
                            st.warning(f"⚠️ 人员 {e_name.strip()} 已经存在！")
                        else:
                            new_emp = pd.DataFrame([[e_name.strip(), e_role, e_wage, e_phone, e_date.strftime("%Y/%m/%d"), "", "在职", ", ".join(e_systems)]], columns=EMP_COLS)
                            fresh_emp = pd.concat([fresh_emp, new_emp], ignore_index=True)
                            save_data(fresh_emp, EMP_SHEET) 
                            st.session_state.emp_reset_key += 1
                            st.rerun()

        emp_status_filter = st.radio(
            "人员显示范围",
            ["在职", "离职", "全部"],
            horizontal=True,
            key="emp_status_filter",
            help="移除人员会设为离职并隐藏在默认列表中，不会删除历史销售、考勤或工资记录。",
        )
        f_employee = get_f(df_employee, q)
        if not f_employee.empty and emp_status_filter != "全部":
            f_employee = f_employee[f_employee['状态'].fillna('').astype(str).str.strip() == emp_status_filter]
        if not f_employee.empty:
            v_emp = f_employee.copy()
            v_emp.insert(0, "选择", False)
            if erp_workbook is not None:
                v_emp['登录密码'] = ''
            
            v_emp['时薪'] = pd.to_numeric(v_emp['时薪'], errors='coerce').fillna(0.0)
            labels = [config['label'] for config in CATEGORY_SYSTEMS.values()]
            permission_options = [', '.join(group) for count in range(1, len(labels) + 1)
                                  for group in combinations(labels, count)]
            permission_options += [value for value in v_emp[SYSTEM_PERMISSION_COL].fillna('').astype(str).unique()
                                   if value and value not in permission_options]
            v_emp[SYSTEM_PERMISSION_COL] = v_emp[SYSTEM_PERMISSION_COL].fillna("").astype(str).replace("", "钛杯系统")
            
            editor_key = f"emp_editor_{st.session_state.emp_reset_key}"
            edited_emp = st.data_editor(
                v_emp, 
                column_config={
                    "选择": st.column_config.CheckboxColumn("选择", default=False),
                    "状态": st.column_config.SelectboxColumn("在离职状态", options=["在职", "离职"]),
                    "时薪": st.column_config.NumberColumn("时薪", format="$%.2f", min_value=0.0, step=0.5),
                    "登录密码": st.column_config.TextColumn(
                        "设置新 PIN" if erp_workbook is not None else "登录密码 (店长清空后，人员可重新设置)"),
                    SYSTEM_PERMISSION_COL: st.column_config.SelectboxColumn("可进入系统", options=permission_options, required=True)
                }, 
                disabled=['员工姓名', '入职日期'], 
                use_container_width=True, hide_index=True, key=editor_key
            )
            
            editor_state = st.session_state.get(editor_key, {})
            if editor_state.get("edited_rows"):
                has_real_edits = False
                fresh_emp = JIT_fetch([EMP_SHEET])[EMP_SHEET]
                for idx, row in edited_emp.iterrows():
                    is_changed = False
                    for c in EMP_COLS:
                        if str(row[c]) != str(v_emp.loc[idx, c]):
                            is_changed = True
                            break
                    if is_changed:
                        has_real_edits = True
                        for col in EMP_COLS:
                            if erp_workbook is not None and col == '登录密码':
                                if str(row[col]).strip():
                                    fresh_emp.at[idx, col] = hash_pin(str(row[col]).strip())
                                continue
                            fresh_emp.at[idx, col] = row[col]
                if has_real_edits:
                    save_data(fresh_emp, EMP_SHEET)
                    st.success("✅ 人员档案修改已保存！")
                    st.session_state.emp_reset_key += 1
                    st.rerun()
            
            selected_emp = edited_emp[edited_emp["选择"] == True]
            if not selected_emp.empty:
                col_btn1, col_btn2, _ = st.columns([1.8, 1.5, 4])
                with col_btn1:
                    if st.button("🚪 移除选中人员（设为离职）", type="primary", key="deactivate_emp"):
                        fresh_emp = JIT_fetch([EMP_SHEET])[EMP_SHEET]
                        selected_names = selected_emp['员工姓名'].fillna('').astype(str).str.strip().tolist()
                        remove_mask = fresh_emp['员工姓名'].fillna('').astype(str).str.strip().isin(selected_names)
                        fresh_emp.loc[remove_mask, '状态'] = '离职'
                        fresh_emp.loc[remove_mask, '登录密码'] = ''
                        save_data(fresh_emp, EMP_SHEET)
                        st.success(f"✅ 已移除 {int(remove_mask.sum())} 人：设为离职并清空登录密码。")
                        st.session_state.emp_reset_key += 1
                        st.rerun()
                with col_btn2: st.button("🔄 取消所有选中", key="btn_cancel_emp", on_click=clear_emp)
                with st.expander("危险操作：彻底删除人员记录", expanded=False):
                    st.warning("彻底删除会移除人员档案本身；历史销售/考勤里的名字仍会保留，但不建议日常使用。")
                    if st.button("🗑️ 彻底删除选中人员", key="hard_delete_emp"):
                        fresh_emp = JIT_fetch([EMP_SHEET])[EMP_SHEET]
                        selected_names = selected_emp['员工姓名'].fillna('').astype(str).str.strip().tolist()
                        fresh_emp = fresh_emp[~fresh_emp['员工姓名'].fillna('').astype(str).str.strip().isin(selected_names)]
                        save_data(fresh_emp, EMP_SHEET)
                        st.session_state.emp_reset_key += 1
                        st.rerun()
        else:
            st.info("当前筛选范围内暂无人员。")

        st.divider()
        st.subheader("⏰ 排班与打卡记录")
        
        if df_employee.empty:
            st.info("💡 请先在上方添加人员。")
        if not df_employee.empty:
            with st.expander("➕ 帮员工补录打卡", expanded=True):
                with st.form("add_attendance_admin"):
                    c1, c2 = st.columns(2)
                    att_name = c1.selectbox("选择员工", df_employee['员工姓名'].astype(str).tolist())
                    att_date = c2.date_input("工作日期", value=datetime.now())
                    
                    c3, c4 = st.columns(2)
                    att_start = c3.time_input("上班时间", value=time(10, 0))
                    att_end = c4.time_input("下班时间", value=time(18, 0))
                    att_scope = st.selectbox(
                        "本班归属", ATT_SCOPES,
                        index=ATT_SCOPES.index(ACTIVE_SYSTEM_CONFIG['label']),
                        key="admin_attendance_scope",
                    )
                    
                    if st.form_submit_button("确认记录考勤"):
                        fresh_att = JIT_fetch([ATT_SHEET])[ATT_SHEET]
                        dt_start = datetime.combine(att_date, att_start)
                        dt_end = datetime.combine(att_date, att_end)
                        if dt_end < dt_start: dt_end += timedelta(days=1)
                            
                        duration_hours = (dt_end - dt_start).total_seconds() / 3600.0
                        
                        wage_val = df_employee[df_employee['员工姓名'] == att_name]['时薪'].iloc[0]
                        hourly_wage = to_float(wage_val)
                        total_wage = duration_hours * hourly_wage
                        
                        new_att = pd.DataFrame([[
                            att_name, att_date.strftime("%Y/%m/%d"), 
                            att_start.strftime("%H:%M"), att_end.strftime("%H:%M"), 
                            round(duration_hours, 2), round(total_wage, 2), att_scope
                        ]], columns=ATT_COLS)
                        
                        fresh_att = pd.concat([new_att, fresh_att], ignore_index=True)
                        save_data(fresh_att, ATT_SHEET) 
                        
                        st.success(f"已记录 {att_name} 的工时: {round(duration_hours, 1)} 小时，核算薪资: ${round(total_wage, 2)}")
                        st.rerun()

            st.markdown("### 🕒 考勤记录查询")
            att_start, att_end = date_range_picker("📅 考勤记录日期区间", "📅 Attendance Date Range", key="admin_attendance_range_today")
            f_att = filter_by_date_range(df_attendance, '日期', att_start, att_end)
            f_att = get_f(f_att, q)
            if not f_att.empty:
                v_att = f_att.copy()
                v_att.insert(0, "选择", False)
                
                v_att['核算薪资'] = pd.to_numeric(v_att['核算薪资'], errors='coerce').fillna(0.0)
                styled_att = v_att.style.format({'核算薪资': '${:.2f}'})
                
                edited_att = st.data_editor(
                    styled_att, 
                    column_config={"选择": st.column_config.CheckboxColumn("选择", default=False)}, 
                    disabled=f_att.columns.tolist(), 
                    use_container_width=True, hide_index=True, 
                    key=f"att_editor_{st.session_state.att_reset_key}"
                )
                selected_att = edited_att[edited_att["选择"] == True]

                if len(selected_att) == 1:
                    selected_shift = selected_att.iloc[0]
                    current_scope = str(selected_shift.get(ATT_SCOPE_COL, '')).strip()
                    scope_options = ATT_SCOPES
                    corrected_scope = st.selectbox(
                        "选中班次归属", scope_options,
                        index=scope_options.index(current_scope) if current_scope in scope_options else 0,
                        key="admin_selected_attendance_scope",
                    )
                    if st.button("保存班次归属", key="save_attendance_scope"):
                        fresh_att = JIT_fetch([ATT_SHEET])[ATT_SHEET]
                        match = (
                            fresh_att['员工姓名'].astype(str).str.strip().eq(str(selected_shift['员工姓名']).strip())
                            & fresh_att['日期'].astype(str).str.strip().eq(str(selected_shift['日期']).strip())
                            & fresh_att['开始时间'].astype(str).str.strip().eq(str(selected_shift['开始时间']).strip())
                            & fresh_att['结束时间'].astype(str).str.strip().eq(str(selected_shift['结束时间']).strip())
                        )
                        if int(match.sum()) != 1:
                            st.error("无法唯一定位这条考勤，请先核对重复记录。")
                        else:
                            fresh_att.loc[match, ATT_SCOPE_COL] = corrected_scope
                            save_data(fresh_att, ATT_SHEET)
                            st.session_state.att_reset_key += 1
                            st.success("班次归属已更新。")
                            st.rerun()
                
                if not selected_att.empty:
                    col_btn1, col_btn2, _ = st.columns([1.5, 1.5, 4])
                    with col_btn1:
                        if st.button("🗑️ 删除选中打卡记录", type="primary", key="del_att"):
                            fresh_att = JIT_fetch([ATT_SHEET])[ATT_SHEET]
                            for _, row in selected_att.iterrows():
                                fresh_att = fresh_att[~((fresh_att['员工姓名'].astype(str).str.strip() == str(row['员工姓名']).strip()) & (fresh_att['日期'].astype(str).str.strip() == str(row['日期']).strip()) & (fresh_att['开始时间'].astype(str).str.strip() == str(row['开始时间']).strip()))]
                            save_data(fresh_att, ATT_SHEET)
                            st.session_state.att_reset_key += 1 
                            st.rerun()
                    with col_btn2: st.button("🔄 取消所有选中", key="btn_cancel_att", on_click=clear_att)
                
                st.divider()
                total_hours = pd.to_numeric(f_att['工作时长'], errors='coerce').fillna(0).sum()
                total_wage = pd.to_numeric(f_att['核算薪资'], errors='coerce').fillna(0).sum()
                
                c_t1, c_t2, c_t3 = st.columns([2, 1, 1])
                c_t1.markdown(f"**🧾 列表总计** (共 {len(f_att)} 条记录)")
                c_t2.metric("当前列表总工时", f"{total_hours:.1f} 小时")
                c_t3.metric("当前列表总薪资支出", f"${total_wage:.2f}")

        admin_daily_close_title_statuses = daily_close_snapshot_statuses(
            st.session_state.get("admin_daily_close_snapshot")
        )
        with st.expander(
            (
                "🧾 每日关店报告｜"
                f"钛杯：{admin_daily_close_title_statuses['titanium']}｜"
                f"丝绸：{admin_daily_close_title_statuses['silk']}｜"
                f"新钛杯：{admin_daily_close_title_statuses['titanium_new']}｜"
                f"瓷器：{admin_daily_close_title_statuses['ceramic']}"
            ),
            expanded=False,
        ):
            with st.form("admin_daily_close_query_form"):
                admin_close_c1, admin_close_c2 = st.columns(2)
                admin_daily_close_date = admin_close_c1.date_input(
                    "报告日期",
                    value=datetime.now().date(),
                    key="admin_daily_close_date",
                )
                admin_daily_close_scope = admin_close_c2.selectbox(
                    "查看范围",
                    ["全部"] + [config['label'] for config in CATEGORY_SYSTEMS.values()],
                    key="admin_daily_close_scope",
                )
                admin_daily_close_submitted = st.form_submit_button(
                    "生成/刷新关店报告",
                    use_container_width=True,
                )

            if admin_daily_close_submitted:
                admin_daily_close_date_value = pd.to_datetime(
                    admin_daily_close_date,
                    errors="coerce",
                )
                if pd.isna(admin_daily_close_date_value):
                    st.warning("报告日期无法识别，请重新选择。")
                else:
                    admin_daily_close_day = (
                        admin_daily_close_date_value.date()
                    )
                    load_daily_close_records_safe.clear()
                    (
                        admin_daily_close_records,
                        admin_daily_close_record_error,
                    ) = load_daily_close_records_safe()

                    admin_daily_close_data = {}
                    admin_daily_close_preliminary = {}
                    admin_daily_close_source_error = ""
                    for system_key in CATEGORY_SYSTEMS:
                        (
                            system_data,
                            system_source_error,
                        ) = load_category_close_data_safe(
                            system_key
                        )
                        if system_source_error:
                            admin_daily_close_source_error = (
                                system_source_error
                            )
                        admin_daily_close_data[system_key] = system_data
                        admin_daily_close_preliminary[system_key] = (
                            build_daily_close_summary(
                                system_data["stock"],
                                system_data["sales"],
                                df_attendance,
                                system_data["restock"],
                                admin_daily_close_day,
                                allocated_wage=None,
                            )
                        )

                    admin_daily_close_first_system = next(
                        iter(CATEGORY_SYSTEMS),
                        None,
                    )
                    admin_daily_close_total_wage = (
                        float(
                            admin_daily_close_preliminary[
                                admin_daily_close_first_system
                            ]["admin_summary"]["人工成本"]
                        )
                        if admin_daily_close_first_system is not None
                        else 0.0
                    )
                    admin_daily_close_revenue = {
                        system_key: result["admin_summary"]["营业额"]
                        for system_key, result
                        in admin_daily_close_preliminary.items()
                    }
                    admin_daily_close_wage_allocations = (
                        allocate_category_wages(
                            admin_daily_close_revenue,
                            admin_daily_close_total_wage,
                        )
                    )
                    admin_daily_close_results = {}
                    for system_key, system_data in (
                        admin_daily_close_data.items()
                    ):
                        admin_daily_close_results[system_key] = (
                            build_daily_close_summary(
                                system_data["stock"],
                                system_data["sales"],
                                df_attendance,
                                system_data["restock"],
                                admin_daily_close_day,
                                allocated_wage=admin_daily_close_wage_allocations.get(system_key, 0.0),
                            )
                        )

                    if admin_daily_close_scope == "全部":
                        admin_daily_close_scope_keys = list(
                            CATEGORY_SYSTEMS.keys()
                        )
                        admin_daily_close_settlement = sum(
                            admin_daily_close_results[key]["admin_summary"][
                                "商场实际回款"
                            ]
                            for key in admin_daily_close_scope_keys
                        )
                        admin_daily_close_product_cost = sum(
                            admin_daily_close_results[key]["admin_summary"][
                                "商品成本"
                            ]
                            for key in admin_daily_close_scope_keys
                        )
                        admin_daily_close_contribution = (
                            admin_daily_close_settlement
                            - admin_daily_close_product_cost
                        )
                        admin_daily_close_overview = {
                            "营业额": round(
                                sum(
                                    admin_daily_close_results[key][
                                        "admin_summary"
                                    ]["营业额"]
                                    for key in admin_daily_close_scope_keys
                                ),
                                2,
                            ),
                            "订单数": sum(
                                admin_daily_close_results[key][
                                    "admin_summary"
                                ]["订单数"]
                                for key in admin_daily_close_scope_keys
                            ),
                            "售出件数": sum(
                                admin_daily_close_results[key][
                                    "admin_summary"
                                ]["售出件数"]
                                for key in admin_daily_close_scope_keys
                            ),
                            "商场实际回款": round(
                                admin_daily_close_settlement,
                                2,
                            ),
                            "商场抽成": round(
                                sum(
                                    admin_daily_close_results[key][
                                        "admin_summary"
                                    ]["商场抽成"]
                                    for key in admin_daily_close_scope_keys
                                ),
                                2,
                            ),
                            "商品成本": round(
                                admin_daily_close_product_cost,
                                2,
                            ),
                            "人工成本": round(admin_daily_close_total_wage, 2),
                            "真实净利润": round(
                                admin_daily_close_contribution
                                - admin_daily_close_total_wage,
                                2,
                            ),
                            "保本完成度%": (
                                round(
                                    admin_daily_close_contribution
                                    / admin_daily_close_total_wage
                                    * 100,
                                    2,
                                )
                                if admin_daily_close_total_wage > 0
                                else None
                            ),
                        }
                    else:
                        admin_daily_close_selected_key = next(
                            key
                            for key, config in CATEGORY_SYSTEMS.items()
                            if config["label"]
                            == admin_daily_close_scope
                        )
                        admin_daily_close_scope_keys = [
                            admin_daily_close_selected_key
                        ]
                        admin_daily_close_overview = (
                            admin_daily_close_results[
                                admin_daily_close_selected_key
                            ]["admin_summary"]
                        )

                    if admin_daily_close_source_error:
                        st.warning(admin_daily_close_source_error)
                    else:
                        st.session_state[
                            "admin_daily_close_snapshot"
                        ] = {
                            "date": admin_daily_close_day,
                            "scope": admin_daily_close_scope,
                            "records": admin_daily_close_records,
                            "record_error": (
                                admin_daily_close_record_error
                            ),
                            "results": admin_daily_close_results,
                            "overview": admin_daily_close_overview,
                            "scope_keys": admin_daily_close_scope_keys,
                            "total_wage": admin_daily_close_total_wage,
                            "wage_allocations": (
                                admin_daily_close_wage_allocations
                            ),
                        }
                        st.rerun()

            admin_daily_close_snapshot = st.session_state.get("admin_daily_close_snapshot")
            if admin_daily_close_snapshot is None:
                st.info(
                    "选择日期和范围后，点击“生成/刷新关店报告”。"
                    "未生成时不会读取 Sheet 或重新计算。"
                )
            else:
                admin_daily_close_render_day = admin_daily_close_snapshot["date"]
                admin_daily_close_render_scope = admin_daily_close_snapshot["scope"]
                admin_daily_close_day = admin_daily_close_render_day
                admin_daily_close_scope = admin_daily_close_render_scope
                admin_daily_close_records = admin_daily_close_snapshot["records"]
                admin_daily_close_record_error = admin_daily_close_snapshot[
                    "record_error"
                ]
                admin_daily_close_results = admin_daily_close_snapshot["results"]
                admin_daily_close_overview = admin_daily_close_snapshot["overview"]
                admin_daily_close_scope_keys = admin_daily_close_snapshot[
                    "scope_keys"
                ]
                if admin_daily_close_record_error:
                    st.warning(admin_daily_close_record_error)

                if admin_daily_close_snapshot:
                    admin_daily_close_cash = _takashimaya_cash_values(
                        admin_daily_close_overview["营业额"]
                    )
                    st.caption(
                        "人工口径：全部视图只扣一次当日 Attendance 总工资；"
                        "单品类按钛杯/丝绸当日正常 POS 营业额比例分摊。"
                        "若两边营业额均为 0，全部仍扣实际工资，单品类分摊为 $0。"
                    )
                    st.markdown(
                        f"#### {admin_daily_close_render_scope}｜"
                        f"{admin_daily_close_render_day.strftime('%Y/%m/%d')}"
                    )
                    admin_close_m1, admin_close_m2, admin_close_m3 = (
                        st.columns(3)
                    )
                    admin_close_m1.metric(
                        "营业额",
                        f"${admin_daily_close_overview['营业额']:.2f}",
                    )
                    admin_close_m2.metric(
                        "订单",
                        f"{int(admin_daily_close_overview['订单数'])} 单",
                    )
                    admin_close_m3.metric(
                        "售出件数",
                        f"{int(admin_daily_close_overview['售出件数'])} 件",
                    )
                    admin_close_m4, admin_close_m5, admin_close_m6 = (
                        st.columns(3)
                    )
                    admin_close_m4.metric(
                        "商场抽成 (36%)",
                        f"${admin_daily_close_cash['商场抽成(36%)']:.2f}",
                    )
                    admin_close_m5.metric(
                        "抽成后金额（未扣抽成GST）",
                        f"${admin_daily_close_cash['抽成后金额(未扣抽成GST)']:.2f}",
                    )
                    admin_close_m6.metric(
                        "高岛屋抽成GST (9%)",
                        f"${admin_daily_close_cash['高岛屋抽成GST(9%)']:.2f}",
                    )
                    admin_close_m7, admin_close_m8, admin_close_m9 = (
                        st.columns(3)
                    )
                    admin_close_m7.metric(
                        "预计银行到账",
                        f"${admin_daily_close_cash['预计银行到账']:.2f}",
                    )
                    admin_close_m8.metric(
                        "商品成本",
                        f"${admin_daily_close_overview['商品成本']:.2f}",
                    )
                    admin_close_m9.metric(
                        "人工成本",
                        f"${admin_daily_close_overview['人工成本']:.2f}",
                    )
                    admin_close_m10, admin_close_m11 = st.columns(2)
                    admin_close_m10.metric(
                        "现金口径净利润",
                        f"${admin_daily_close_overview['真实净利润']:.2f}",
                    )
                    admin_daily_close_breakeven = (
                        admin_daily_close_overview["保本完成度%"]
                    )
                    admin_close_m11.metric(
                        "保本完成度",
                        (
                            f"{admin_daily_close_breakeven:.1f}%"
                            if admin_daily_close_breakeven is not None
                            else "无需人工保本"
                        ),
                    )

                    admin_daily_close_tabs = st.tabs(
                        [
                            CATEGORY_SYSTEMS[key]["label"]
                            for key in admin_daily_close_scope_keys
                        ]
                    )
                    admin_daily_close_record_dates = pd.to_datetime(
                        admin_daily_close_records.get(
                            "报告日期",
                            pd.Series(
                                dtype="object",
                                index=admin_daily_close_records.index,
                            ),
                        ),
                        errors="coerce",
                    ).dt.date
                    admin_daily_close_record_systems = (
                        admin_daily_close_records.get(
                            "品类系统",
                            pd.Series(
                                dtype="object",
                                index=admin_daily_close_records.index,
                            ),
                        )
                        .fillna("")
                        .astype(str)
                        .str.strip()
                    )

                    for system_tab, system_key in zip(
                        admin_daily_close_tabs,
                        admin_daily_close_scope_keys,
                    ):
                        with system_tab:
                            system_label = CATEGORY_SYSTEMS[system_key][
                                "label"
                            ]
                            system_result = admin_daily_close_results[
                                system_key
                            ]
                            system_summary = system_result["admin_summary"]
                            system_cash = _takashimaya_cash_values(
                                system_summary["营业额"]
                            )

                            system_record_mask = (
                                admin_daily_close_record_dates.eq(
                                    admin_daily_close_day
                                )
                                & admin_daily_close_record_systems.isin(
                                    [system_key, system_label]
                                )
                            )
                            system_record_rows = (
                                admin_daily_close_records.loc[
                                    system_record_mask
                                ]
                            )
                            system_record = (
                                system_record_rows.iloc[-1]
                                if not system_record_rows.empty
                                else None
                            )
                            system_record_status = close_report_status(
                                system_record
                            )
                            status_icon = {
                                "未提交": "⚪",
                                "已提交": "✅",
                                "有异常": "⚠️",
                            }.get(system_record_status, "⚪")
                            st.markdown(
                                f"##### {status_icon} 员工备注状态："
                                f"{system_record_status}"
                            )
                            if system_record is None:
                                st.caption("该日期尚无员工保存的关店备注。")
                            else:
                                raw_status_c1, raw_status_c2 = st.columns(2)
                                raw_status_c1.markdown(
                                    "**库存状态**  \n"
                                    f"{system_record.get('库存状态', '') or '未记录'}"
                                )
                                raw_status_c2.markdown(
                                    "**特殊事项状态**  \n"
                                    f"{system_record.get('特殊事项状态', '') or '未记录'}"
                                )
                                record_c1, record_c2 = st.columns(2)
                                record_c1.markdown(
                                    "**异常说明**  \n"
                                    f"{system_record.get('异常说明', '') or '无'}"
                                )
                                record_c2.markdown(
                                    "**客户反馈**  \n"
                                    f"{system_record.get('客户反馈', '') or '无'}"
                                )
                                st.markdown(
                                    "**明日交接事项**  \n"
                                    f"{system_record.get('明日交接事项', '') or '无'}"
                                )
                                st.caption(
                                    "最后提交："
                                    f"{system_record.get('最后提交人', '') or '未记录'}"
                                    "｜"
                                    f"{system_record.get('最后提交时间', '') or '未记录'}"
                                )

                            st.markdown("##### 品类财务")
                            category_financial = pd.DataFrame(
                                [
                                    {
                                        "营业额": system_summary["营业额"],
                                        "订单": system_summary["订单数"],
                                        "件数": system_summary["售出件数"],
                                        "商场抽成 (36%)": system_cash[
                                            "商场抽成(36%)"
                                        ],
                                        "抽成后金额（未扣抽成GST）": system_cash[
                                            "抽成后金额(未扣抽成GST)"
                                        ],
                                        "高岛屋抽成GST (9%)": system_cash[
                                            "高岛屋抽成GST(9%)"
                                        ],
                                        "预计银行到账": system_cash[
                                            "预计银行到账"
                                        ],
                                        "商品成本": system_summary["商品成本"],
                                        "人工": system_summary["人工成本"],
                                        "现金口径净利润": system_summary[
                                            "真实净利润"
                                        ],
                                        "保本完成度%": system_summary[
                                            "保本完成度%"
                                        ],
                                    }
                                ]
                            )
                            st.dataframe(
                                category_financial.style.format(
                                    {
                                        "营业额": "${:.2f}",
                                        "商场抽成 (36%)": "${:.2f}",
                                        "抽成后金额（未扣抽成GST）": "${:.2f}",
                                        "高岛屋抽成GST (9%)": "${:.2f}",
                                        "预计银行到账": "${:.2f}",
                                        "商品成本": "${:.2f}",
                                        "人工": "${:.2f}",
                                        "现金口径净利润": "${:.2f}",
                                        "保本完成度%": (
                                            lambda value: (
                                                f"{value:.1f}%"
                                                if pd.notna(value)
                                                else "无需人工保本"
                                            )
                                        ),
                                    }
                                ),
                                use_container_width=True,
                                hide_index=True,
                            )

                            staff_frame = system_result["staff"].copy()
                            st.markdown("##### 员工贡献")
                            if staff_frame.empty:
                                st.caption("当日暂无员工销售或考勤记录。")
                            else:
                                st.dataframe(
                                    staff_frame.style.format(
                                        {
                                            "工作时长": "{:.1f}",
                                            "核算薪资": "${:.2f}",
                                            "个人销售额": "${:.2f}",
                                            "销售件数": "{:.0f}",
                                        }
                                    ),
                                    use_container_width=True,
                                    hide_index=True,
                                )

                            detail_c1, detail_c2 = st.columns(2)
                            with detail_c1:
                                st.markdown("##### Top 5 SKU")
                                top_skus = system_result["top_skus"]
                                if top_skus.empty:
                                    st.caption("当日暂无正向 POS 销售。")
                                else:
                                    st.dataframe(
                                        top_skus.style.format(
                                            {
                                                "销售数量": "{:.0f}",
                                                "总营业额": "${:.2f}",
                                            }
                                        ),
                                        use_container_width=True,
                                        hide_index=True,
                                    )
                            with detail_c2:
                                st.markdown("##### 换货与退款")
                                st.write(
                                    f"换货流水：{system_result['exchange_count']} 条"
                                )
                                st.write(
                                    "退款流水："
                                    f"{system_result['refund_count']} 条，"
                                    f"共 {system_result['refunded_items']} 件"
                                )

                            st.markdown("##### 折扣 / 亏损 / 资料警示")
                            discount_alerts = system_result[
                                "discount_alerts"
                            ]
                            if discount_alerts.empty:
                                st.caption("当日没有需特别复核的 SKU。")
                            else:
                                st.dataframe(
                                    discount_alerts,
                                    use_container_width=True,
                                    hide_index=True,
                                )

                            st.markdown("##### 当日库存流水")
                            inventory_events = system_result[
                                "inventory_events"
                            ]
                            if inventory_events.empty:
                                st.caption("当日没有入库、调拨或盘点流水。")
                            else:
                                st.dataframe(
                                    inventory_events,
                                    use_container_width=True,
                                    hide_index=True,
                                )

                            for warning_text in system_result["warnings"]:
                                st.warning(warning_text)

        if not df_employee.empty:
            st.divider()
            st.subheader("🛍️ 员工内购扣款")
            st.caption("用于记录员工拿货/内购金额。发工资时可直接从薪资中扣除；如勾选扣库存，系统会同步从库存中出库。")

            if not df_employee.empty:
                active_purchase_staff_df = df_employee[df_employee['状态'].fillna('').astype(str).str.strip() != '离职'].copy()
                if SYSTEM_PERMISSION_COL in active_purchase_staff_df.columns:
                    active_purchase_staff_df = active_purchase_staff_df[
                        active_purchase_staff_df[SYSTEM_PERMISSION_COL].apply(lambda v: employee_has_system_access(v, ACTIVE_CATEGORY_SYSTEM))
                    ]
                active_staff_for_purchase = active_purchase_staff_df['员工姓名'].astype(str).tolist()
            else:
                active_staff_for_purchase = []
            stock_purchase_options = []
            if not df_stock.empty:
                sp_stock_opts = df_stock.copy()
                sp_stock_opts['disp_name'] = translate_series(sp_stock_opts['商品名称']).fillna('').astype(str)
                sp_stock_opts['disp_color'] = translate_series(sp_stock_opts['颜色']).fillna('').astype(str)
                sp_stock_opts['label'] = sp_stock_opts['disp_name'] + " (" + sp_stock_opts['disp_color'] + ")"
                stock_purchase_options = sp_stock_opts['label'].tolist()

            with st.expander("➕ 记录一笔员工内购", expanded=True):
                if not active_staff_for_purchase:
                    st.warning("⚠️ 暂无在职员工，无法记录内购。")
                elif not stock_purchase_options:
                    st.warning("⚠️ 暂无库存商品，无法记录内购。")
                else:
                    with st.form("add_staff_purchase_form"):
                        sp_c1, sp_c2 = st.columns(2)
                        sp_staff = sp_c1.selectbox("内购员工", active_staff_for_purchase)
                        sp_date = sp_c2.date_input("内购日期", value=datetime.now().date())

                        sp_sku = st.selectbox("内购商品", stock_purchase_options)
                        sel_disp_name, sel_disp_color = split_sku_label(sp_sku)
                        sp_real_name = t_val(sel_disp_name, 'cn')
                        sp_real_color = t_val(sel_disp_color, 'cn')
                        sp_row = df_stock[(df_stock['商品名称'].astype(str).str.strip() == str(sp_real_name).strip()) & (df_stock['颜色'].astype(str).str.strip() == str(sp_real_color).strip())]
                        sp_cost = to_float(sp_row.iloc[0]['进价成本']) if not sp_row.empty else 0.0
                        sp_retail = to_float(sp_row.iloc[0]['售卖价格']) if not sp_row.empty else 0.0
                        sp_available = 0
                        if not sp_row.empty:
                            sp_available = sum(to_int(sp_row.iloc[0][col]) for col in ['展示数量', '货柜数量', '储物间数量'])
                        st.info(f"当前总库存：{sp_available} 件｜进价成本：${sp_cost:.2f}｜原售价：${sp_retail:.2f}")

                        sp_c3, sp_c4, sp_c5 = st.columns(3)
                        sp_qty = sp_c3.number_input("内购数量", min_value=1, step=1, value=1)
                        sp_unit_price = sp_c4.number_input("内购单价 / 工资扣款单价 ($)", min_value=0.0, value=float(sp_retail), format="%.2f", key=f"staff_purchase_unit_{sp_sku}_{st.session_state.staff_purchase_reset_key}")
                        sp_deduct_stock = sp_c5.checkbox("同步扣库存", value=True)
                        sp_note = st.text_input("备注", placeholder="例如：员工福利价/工资扣款/样品自用...")
                        sp_total = round(float(sp_qty) * float(sp_unit_price), 2)
                        sp_cost_total = round(float(sp_qty) * float(sp_cost), 2)
                        st.markdown(f"**本笔工资扣款金额：`${sp_total:.2f}`**")

                        if st.form_submit_button("💾 保存员工内购记录", type="primary", use_container_width=True):
                            fresh = JIT_fetch([STAFF_PURCHASE_SHEET, STOCK_SHEET])
                            latest_sp = fresh[STAFF_PURCHASE_SHEET]
                            latest_stock = fresh[STOCK_SHEET]

                            stock_match = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(sp_real_name).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(sp_real_color).strip())].index
                            if sp_deduct_stock and stock_match.empty:
                                st.error("⚠️ 找不到对应库存商品，无法扣库存。")
                            else:
                                if sp_deduct_stock:
                                    idx_sp = stock_match[0]
                                    latest_total_stock = recalc_total_stock(latest_stock, idx_sp)
                                    if latest_total_stock < int(sp_qty):
                                        st.error(f"⚠️ 总库存不足：当前只有 {latest_total_stock} 件，无法内购 {int(sp_qty)} 件。")
                                        st.stop()
                                    deduct_pos_stock_from_locations(latest_stock, idx_sp, int(sp_qty))
                                    latest_stock.at[idx_sp, '已售出数量'] = to_int(latest_stock.at[idx_sp, '已售出数量']) + int(sp_qty)
                                    latest_stock.at[idx_sp, '总库存'] = recalc_total_stock(latest_stock, idx_sp)

                                sp_id = "EMPBUY-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f")[-22:]
                                new_sp = pd.DataFrame([[
                                    sp_id, sp_date.strftime("%Y/%m/%d"), sp_staff, sp_real_name, sp_real_color,
                                    int(sp_qty), round(float(sp_unit_price), 2), sp_total, sp_cost_total,
                                    st.session_state.get("current_user", "店长"), "是" if sp_deduct_stock else "否", sp_note
                                ]], columns=STAFF_PURCHASE_COLS)

                                latest_sp = pd.concat([new_sp, latest_sp], ignore_index=True)
                                with atomic_erp_write():
                                    save_data(latest_sp, STAFF_PURCHASE_SHEET)
                                    if sp_deduct_stock:
                                        save_data(latest_stock, STOCK_SHEET)
                                st.session_state.staff_purchase_reset_key += 1
                                st.success(f"✅ 已记录 {sp_staff} 的内购扣款：${sp_total:.2f}")
                                st.rerun()

            sp_view = filter_by_date_range(df_staff_purchase, '日期', att_start, att_end)
            sp_view = get_f(sp_view, q)
            if not sp_view.empty:
                sp_view = sp_view.copy()
                for c in ['购买数量', '内购单价', '扣款金额', '成本合计']:
                    sp_view[c] = pd.to_numeric(sp_view[c], errors='coerce').fillna(0.0)

                sp_total_deduction = sp_view['扣款金额'].sum()
                sp_total_qty = sp_view['购买数量'].sum()
                sp_m1, sp_m2 = st.columns(2)
                sp_m1.metric("当前区间内购件数", f"{int(sp_total_qty)} 件")
                sp_m2.metric("当前区间工资扣款总额", f"${sp_total_deduction:.2f}")

                st.markdown("### 📋 员工内购明细")
                sp_display = sp_view.copy()
                sp_display.insert(0, "选择", False)
                sp_display['商品名称'] = translate_series(sp_display['商品名称'])
                sp_display['颜色'] = translate_series(sp_display['颜色'])
                styled_sp = sp_display.style.format({'内购单价': '${:.2f}', '扣款金额': '${:.2f}', '成本合计': '${:.2f}'})
                edited_sp = st.data_editor(
                    styled_sp,
                    column_config={"选择": st.column_config.CheckboxColumn("选择", default=False)},
                    disabled=[c for c in sp_display.columns if c != "选择"],
                    use_container_width=True,
                    hide_index=True,
                    key=f"staff_purchase_editor_{st.session_state.staff_purchase_reset_key}"
                )
                selected_sp = edited_sp[edited_sp["选择"] == True]
                if len(selected_sp) > 1:
                    st.warning("⚠️ 为避免误删，员工内购记录一次只能撤销 1 条。请只勾选 1 条。")
                elif len(selected_sp) == 1:
                    row_sp = selected_sp.iloc[0]
                    st.warning(f"即将撤销 1 条内购记录：{row_sp['员工姓名']} / {row_sp['商品名称']} ({row_sp['颜色']}) / 数量 {row_sp['购买数量']} / 扣款 ${to_float(row_sp['扣款金额']):.2f}")
                    del_c1, del_c2, _ = st.columns([1.8, 1.5, 4])
                    with del_c1:
                        if st.button("🗑️ 确认撤销这 1 条内购", type="primary", key="delete_one_staff_purchase"):
                            fresh = JIT_fetch([STAFF_PURCHASE_SHEET, STOCK_SHEET])
                            latest_sp = fresh[STAFF_PURCHASE_SHEET]
                            latest_stock = fresh[STOCK_SHEET]
                            del_id = str(row_sp['内购单号']).strip()
                            matched_old = latest_sp[latest_sp['内购单号'].astype(str).str.strip() == del_id]
                            if matched_old.empty:
                                st.error("⚠️ 云端找不到这条内购记录，可能已经被删除。")
                                st.stop()
                            old = matched_old.iloc[0]
                            restore_purchase_stock = False
                            if str(old.get('是否扣库存', '')).strip() == '是':
                                real_old_n = t_val(old['商品名称'], 'cn')
                                real_old_c = t_val(old['颜色'], 'cn')
                                old_qty = to_int(old['购买数量'])
                                m_stock = latest_stock[(latest_stock['商品名称'].astype(str).str.strip() == str(real_old_n).strip()) & (latest_stock['颜色'].astype(str).str.strip() == str(real_old_c).strip())].index
                                if not m_stock.empty:
                                    idx_old = m_stock[0]
                                    latest_stock.at[idx_old, '货柜数量'] = to_int(latest_stock.at[idx_old, '货柜数量']) + old_qty
                                    latest_stock.at[idx_old, '已售出数量'] = max(0, to_int(latest_stock.at[idx_old, '已售出数量']) - old_qty)
                                    latest_stock.at[idx_old, '总库存'] = recalc_total_stock(latest_stock, idx_old)
                                    restore_purchase_stock = True
                            latest_sp = latest_sp[latest_sp['内购单号'].astype(str).str.strip() != del_id]
                            with atomic_erp_write():
                                if restore_purchase_stock:
                                    save_data(latest_stock, STOCK_SHEET)
                                save_data(latest_sp, STAFF_PURCHASE_SHEET)
                            st.session_state.staff_purchase_reset_key += 1
                            st.success("✅ 已撤销这 1 条员工内购记录。")
                            st.rerun()
                    with del_c2:
                        st.button("🔄 取消选中", key="cancel_staff_purchase_selection", on_click=clear_staff_purchase)
            else:
                st.info("该考勤日期区间内暂无员工内购扣款记录。")

            st.markdown("### 💳 发工资扣款汇总")
            payroll_wage = pd.DataFrame(columns=['员工姓名', '工作时长', '核算薪资'])
            if not f_att.empty:
                tmp_att_pay = f_att.copy()
                tmp_att_pay['工作时长'] = pd.to_numeric(tmp_att_pay['工作时长'], errors='coerce').fillna(0.0)
                tmp_att_pay['核算薪资'] = pd.to_numeric(tmp_att_pay['核算薪资'], errors='coerce').fillna(0.0)
                payroll_wage = tmp_att_pay.groupby('员工姓名', as_index=False).agg({'工作时长': 'sum', '核算薪资': 'sum'})

            payroll_deduct = pd.DataFrame(columns=['员工姓名', '内购扣款'])
            if not sp_view.empty:
                tmp_sp_pay = sp_view.copy()
                tmp_sp_pay['扣款金额'] = pd.to_numeric(tmp_sp_pay['扣款金额'], errors='coerce').fillna(0.0)
                payroll_deduct = tmp_sp_pay.groupby('员工姓名', as_index=False).agg({'扣款金额': 'sum'}).rename(columns={'扣款金额': '内购扣款'})

            payroll_summary = pd.merge(payroll_wage, payroll_deduct, on='员工姓名', how='outer').fillna(0.0)
            if not payroll_summary.empty:
                payroll_summary['应发工资'] = payroll_summary['核算薪资']
                payroll_summary['实发参考'] = payroll_summary['应发工资'] - payroll_summary['内购扣款']
                payroll_summary = payroll_summary[['员工姓名', '工作时长', '应发工资', '内购扣款', '实发参考']].sort_values('员工姓名')
                st.dataframe(
                    payroll_summary.style.format({'工作时长': '{:.2f}', '应发工资': '${:.2f}', '内购扣款': '${:.2f}', '实发参考': '${:.2f}'}),
                    use_container_width=True,
                    hide_index=True
                )
            else:
                st.info("当前区间暂无工资或内购扣款数据。")

            st.divider()
            st.subheader("💵 月度工资与提成结算")
            st.caption("整月适合长期专柜；自定义日期适合 popup。自定义日期会用 30 天月化营业额判断档位，但提成池仍按实际期间营业额发放。")

            commission_mode = st.radio(
                "选择结算方式",
                ["按整月结算", "自定义日期范围"],
                horizontal=True,
                key="admin_commission_mode",
            )
            if commission_mode == "按整月结算":
                default_commission_month = datetime.now().date().replace(day=1)
                commission_month_pick = st.date_input("选择结算月份", value=default_commission_month, key="admin_commission_month")
                commission_start = commission_month_pick.replace(day=1)
                if commission_start.month == 12:
                    commission_next_month = commission_start.replace(year=commission_start.year + 1, month=1, day=1)
                else:
                    commission_next_month = commission_start.replace(month=commission_start.month + 1, day=1)
                commission_end = commission_next_month - timedelta(days=1)
                commission_tier_basis = None
                commission_period_label = "当前结算月份"
            else:
                custom_c1, custom_c2 = st.columns(2)
                commission_start = custom_c1.date_input("开始日期", value=datetime.now().date().replace(day=1), key="admin_commission_custom_start")
                commission_end = custom_c2.date_input("结束日期", value=datetime.now().date(), key="admin_commission_custom_end")
                if commission_start > commission_end:
                    commission_start, commission_end = commission_end, commission_start
                commission_tier_basis = None
                commission_period_label = "当前自定义结算期"

            commission_result = compute_monthly_commission(
                sales_df=df_sales,
                attendance_df=df_attendance,
                staff_purchase_df=df_staff_purchase,
                stock_df=df_stock,
                start_date=commission_start,
                end_date=commission_end,
                manager_cashiers=DEFAULT_MANAGER_CASHIERS,
                tier_basis_gross=commission_tier_basis,
            )
            commission_summary = commission_result["summary"]
            commission_employees = commission_result["employees"].copy()
            if commission_mode == "自定义日期范围":
                commission_tier_basis = _commission_annualized_gross(
                    commission_summary["月总营业额"],
                    commission_start,
                    commission_end,
                )
                commission_result = compute_monthly_commission(
                    sales_df=df_sales,
                    attendance_df=df_attendance,
                    staff_purchase_df=df_staff_purchase,
                    stock_df=df_stock,
                    start_date=commission_start,
                    end_date=commission_end,
                    manager_cashiers=DEFAULT_MANAGER_CASHIERS,
                    tier_basis_gross=commission_tier_basis,
                )
                commission_summary = commission_result["summary"]
                commission_employees = commission_result["employees"].copy()

            st.info(f"{commission_period_label}：**{commission_start.strftime('%Y-%m-%d')} 至 {commission_end.strftime('%Y-%m-%d')}**。提成营业额不含换货 EXC 流水；净利润保护沿用「净利润」tab 的 GST/高岛屋抽成/成本/人工逻辑。")

            cm1, cm2, cm3, cm4 = st.columns(4)
            cm1.metric("选中期间 POS 零售总营业额", f"${commission_summary['月总营业额']:,.2f}")
            cm2.metric("当前提成档位", f"{commission_summary['当前档位比例'] * 100:.1f}%")
            cm3.metric("最终提成池", f"${commission_summary['最终提成池']:,.2f}", delta=f"理论 ${commission_summary['理论提成池']:,.2f}", delta_color="off")
            cm4.metric("提成后真实净利润", f"${commission_summary['提成后真实净利润']:,.2f}", delta=f"保护上限 ${commission_summary['利润保护上限']:,.2f}", delta_color="off")

            cm5, cm6, cm7, cm8 = st.columns(4)
            cm5.metric("老板/店长销售额", f"${commission_summary['老板/店长销售额']:,.2f}", help="计入店铺总营业额，但不参与员工提成分配。")
            cm6.metric("员工可分配销售额", f"${commission_summary['员工可分配销售额']:,.2f}")
            cm7.metric("档位判断营业额", f"${commission_summary['月化档位营业额']:,.2f}", help="整月模式等于实际营业额；自定义日期模式会折算成 30 天月化营业额。")
            cm8.metric("扣提成前真实净利润", f"${commission_summary['扣提成前真实净利润']:,.2f}")

            tier_df = pd.DataFrame(
                [
                    {"月总营业额达到": "$15,000", "提成池比例": "0.4%"},
                    {"月总营业额达到": "$20,000", "提成池比例": "0.6%"},
                    {"月总营业额达到": "$30,000", "提成池比例": "0.8%"},
                    {"月总营业额达到": "$50,000", "提成池比例": "1.2%"},
                    {"月总营业额达到": "$65,000", "提成池比例": "1.5%"},
                    {"月总营业额达到": "$80,000", "提成池比例": "1.8%"},
                    {"月总营业额达到": "$100,000", "提成池比例": "2.2%"},
                    {"月总营业额达到": "$120,000", "提成池比例": "2.5%"},
                ]
            )
            with st.expander("查看提成档位表", expanded=False):
                st.dataframe(tier_df, use_container_width=True, hide_index=True)
                st.caption("最终提成池最多不超过扣提成前真实净利润的 20%。")

            if commission_employees.empty:
                st.info("该月份暂无员工销售、考勤或内购记录。")
            else:
                display_commission = commission_employees.copy()
                display_commission["销售贡献占比"] = display_commission["销售贡献占比"] * 100
                st.markdown("### 员工结算明细")
                st.dataframe(
                    display_commission.style.format({
                        "工作时长": "{:.2f}",
                        "基础工资": "${:.2f}",
                        "个人销售额": "${:.2f}",
                        "销售贡献占比": "{:.1f}%",
                        "Commission": "${:.2f}",
                        "内购扣款": "${:.2f}",
                        "最终应发": "${:.2f}",
                    }),
                    use_container_width=True,
                    hide_index=True,
                )
                export_commission = commission_employees.copy()
                export_commission["销售贡献占比"] = export_commission["销售贡献占比"] * 100
                st.download_button(
                    "⬇️ 导出月度工资与提成 CSV",
                    export_commission.to_csv(index=False).encode("utf-8-sig"),
                    file_name=f"payroll_commission_{commission_start.strftime('%Y%m%d')}_{commission_end.strftime('%Y%m%d')}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )

    with t5:
        st.subheader("💎 现金口径净利润核算")
        
        t5_start, t5_end = date_range_picker("📅 净利润核算日期区间", "📅 Net Profit Date Range", key="admin_net_profit_range_today")
        st.info(f"📅 此看板的净利数据按上方日期区间计算：**{t5_start}** 至 **{t5_end}**")

        period_sales_np = _dashboard_sales_with_cost(
            df_stock,
            df_sales,
            pd.Timestamp(t5_start).date(),
            pd.Timestamp(t5_end).date(),
        )
        if not period_sales_np.empty or not df_attendance.empty:
            daily_np = _period_daily_financials(
                period_sales_np,
                df_attendance,
                pd.Timestamp(t5_start).date(),
                pd.Timestamp(t5_end).date(),
            ).rename(columns={
                '日期': '日期_str',
                '代扣GST(9%)': '顾客销售GST (9%)',
                '商场抽成(36%)': '商场抽成 (36%)',
                '抽成后金额(未扣抽成GST)': '抽成后金额（未扣抽成GST）',
                '高岛屋抽成GST(9%)': '高岛屋抽成GST (9%)',
            })
            if not daily_np.empty:
                tot_gross = daily_np['总营业额'].sum()
                tot_net_rev = daily_np['免税净营业额'].sum()
                tot_gst = daily_np['顾客销售GST (9%)'].sum()
                tot_comm = daily_np['商场抽成 (36%)'].sum()
                tot_after_commission = daily_np[
                    '抽成后金额（未扣抽成GST）'
                ].sum()
                tot_commission_gst = daily_np['高岛屋抽成GST (9%)'].sum()
                tot_settlement = daily_np['预计银行到账'].sum()
                tot_cogs = daily_np['总进价成本'].sum()
                tot_wage = daily_np['人工成本'].sum()
                tot_net = daily_np['真实净利润'].sum()

                pct_gst = (tot_gst / tot_gross * 100) if tot_gross > 0 else 0
                pct_comm = (tot_comm / tot_gross * 100) if tot_gross > 0 else 0
                pct_cogs = (tot_cogs / tot_gross * 100) if tot_gross > 0 else 0
                pct_wage = (tot_wage / tot_gross * 100) if tot_gross > 0 else 0
                pct_net = (tot_net / tot_gross * 100) if tot_gross > 0 else 0

                st.info(
                    "💡 现金口径说明：预计银行到账 = 顾客含税营业额剥离销售 GST 后，"
                    "扣除按免税净额计算的 36% 商场抽成，以及该抽成的 9% GST。"
                    "现金口径净利润再扣商品成本与打卡人工。进项 GST 是否可抵扣尚未确认，"
                    "当前不预先计入任何税务返还。"
                )
                
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("💰 选中期间总营业额", f"${tot_gross:.2f}", delta="100.0% (营收基准)", delta_color="off")
                m2.metric("🏛️ 顾客销售GST (9%)", f"${tot_gst:.2f}", delta=f"占比: {pct_gst:.1f}%", delta_color="off")
                m3.metric("📉 商场抽成 (36%)", f"${tot_comm:.2f}", delta=f"占比: {pct_comm:.1f}%", delta_color="off")
                m4.metric("抽成后金额（未扣抽成GST）", f"${tot_after_commission:.2f}")
                
                st.divider()
                
                m5, m6, m7, m8 = st.columns(4)
                m5.metric("高岛屋抽成GST (9%)", f"${tot_commission_gst:.2f}")
                m6.metric("💵 预计银行到账", f"${tot_settlement:.2f}")
                m7.metric("📦 商品进价成本", f"${tot_cogs:.2f}", delta=f"占比: {pct_cogs:.1f}%", delta_color="off")
                m8.metric("👥 打卡人工成本", f"${tot_wage:.2f}", delta=f"占比: {pct_wage:.1f}%", delta_color="off")

                st.divider()
                np_metric, _ = st.columns([1, 3])
                np_metric.metric(
                    "💎 现金口径净利润",
                    f"${tot_net:.2f}",
                    delta=f"含税净利率: {pct_net:.1f}%",
                    delta_color="normal",
                )

                with st.expander("人民币成本与汇率影响（参考）", expanded=False):
                    try:
                        rmb_fx_feed = _fetch_daily_cny_per_sgd()
                    except Exception:
                        rmb_fx_feed = {"rate": 0.0, "date": "", "source": "ECB"}

                    saved_fx_rate = st.session_state.get(
                        "admin_sales_fx_current_rate", 0.0
                    )
                    try:
                        saved_fx_rate = float(saved_fx_rate)
                    except (TypeError, ValueError):
                        saved_fx_rate = 0.0
                    rmb_reference_rate = (
                        saved_fx_rate
                        if math.isfinite(saved_fx_rate) and saved_fx_rate > 0
                        else float(rmb_fx_feed.get("rate", 0.0))
                    )

                    if rmb_reference_rate <= 0:
                        st.warning(
                            "当日参考汇率暂时无法取得；现有净利润数据不受影响。"
                        )
                    else:
                        rmb_cost_reference = _compute_period_rmb_cost_reference(
                            period_sales_np,
                            df_stock,
                            rmb_reference_rate,
                        )
                        if rmb_cost_reference["可比销售件数"] == 0:
                            st.info("当前期间暂无带人民币进价的销售商品。")
                        else:
                            rc1, rc2, rc3, rc4 = st.columns(4)
                            rc1.metric(
                                "厂商人民币成本",
                                f"¥{rmb_cost_reference['人民币成本合计']:,.2f}",
                            )
                            rc2.metric(
                                "今日折算成本",
                                f"${rmb_cost_reference['折算新币成本']:,.2f}",
                            )
                            rc3.metric(
                                "可比系统成本",
                                f"${rmb_cost_reference['可比系统成本']:,.2f}",
                            )
                            rc4.metric(
                                "成本差额",
                                f"${rmb_cost_reference['成本差额']:+,.2f}",
                                help="正数表示按人民币进价和参考汇率折算后的成本更高。",
                            )

                        rate_date = str(rmb_fx_feed.get("date", "")).strip()
                        rate_note = f" · ECB数据日期 {rate_date}" if rate_date else ""
                        st.caption(
                            f"参考口径：1 SGD = {rmb_reference_rate:.4f} CNY{rate_note}。"
                            "本区块仅供核对，不参与上方净利润计算。"
                        )
                        missing_rmb_quantity = rmb_cost_reference[
                            "缺少人民币进价件数"
                        ]
                        if missing_rmb_quantity > 0:
                            st.warning(
                                f"有 {missing_rmb_quantity:g} 件销售缺少人民币进价，"
                                "未计入本参考区。"
                            )

                st.divider()
                st.markdown("### 📈 每日营收 vs 现金口径净利润趋势")
                chart_data_t5 = (
                    daily_np.set_index('日期_str')[['总营业额', '真实净利润']]
                    .rename(columns={'真实净利润': '现金口径净利润'})
                    .sort_index(ascending=True)
                )
                chart_data_t5.index = chart_data_t5.index.map(_format_chart_date_label)
                net_profit_chart_mode = st.radio(
                    "图表显示方式",
                    ["柱状图", "折线图", "柱状图 + 折线图"],
                    horizontal=True,
                    key="net_profit_chart_mode",
                )
                if net_profit_chart_mode in ["柱状图", "柱状图 + 折线图"]:
                    st.bar_chart(chart_data_t5, use_container_width=True)
                if net_profit_chart_mode in ["折线图", "柱状图 + 折线图"]:
                    st.line_chart(chart_data_t5, use_container_width=True)

                st.markdown("### 📅 每日盈亏明细榜 (Daily P&L)")
                dl_c3, dl_c4 = st.columns([1.5, 4])
                with dl_c3:
                    export_np = daily_np.rename(
                        columns={'真实净利润': '现金口径净利润'}
                    )
                    csv_t5 = convert_df_to_csv(export_np)
                    st.download_button(
                        label="⬇️ 一键导出净利润明细 (CSV)",
                        data=csv_t5,
                        file_name=f"Takashimaya_净利明细_{datetime.now().strftime('%Y%m%d')}.csv",
                        mime="text/csv",
                        type="primary"
                    )

                show_np = daily_np.rename(columns={
                    '日期_str': '日期',
                    '真实净利润': '现金口径净利润',
                })
                
                def color_net_profit(val):
                    try:
                        val = float(val)
                        if val > 0: return 'background-color: #e6ffe6; color: #006600; font-weight: bold;'
                        elif val < 0: return 'background-color: #ffe6e6; color: #cc0000; font-weight: bold;'
                    except: pass
                    return ''
                
                format_dict = {
                    '总营业额': '${:.2f}', '免税净营业额': '${:.2f}', '顾客销售GST (9%)': '${:.2f}',
                    '商场抽成 (36%)': '${:.2f}', '抽成后金额（未扣抽成GST）': '${:.2f}',
                    '高岛屋抽成GST (9%)': '${:.2f}', '预计银行到账': '${:.2f}',
                    '总进价成本': '${:.2f}', '人工成本': '${:.2f}',
                    '毛利润': '${:.2f}', '现金口径净利润': '${:.2f}'
                }
                
                try:
                    styled_np = show_np.style.format(format_dict).map(color_net_profit, subset=['现金口径净利润'])
                except AttributeError:
                    styled_np = show_np.style.format(format_dict).applymap(color_net_profit, subset=['现金口径净利润'])

                st.dataframe(styled_np, use_container_width=True, hide_index=True)
            else:
                st.info("该日期范围内暂无销售或考勤记录。")
        else:
            st.info("该日期范围内暂无销售或考勤记录。")

        with st.expander("🔍 单日利润诊断", expanded=False):
            diagnosis_start = pd.Timestamp(t5_start).date()
            diagnosis_end = pd.Timestamp(t5_end).date()
            diagnosis_dates = set()

            for diagnosis_source in (df_sales, df_attendance):
                if diagnosis_source is None or diagnosis_source.empty or "日期" not in diagnosis_source.columns:
                    continue
                source_dates = pd.to_datetime(
                    diagnosis_source["日期"], errors="coerce"
                ).dropna().dt.date
                diagnosis_dates.update(
                    source_date
                    for source_date in source_dates
                    if diagnosis_start <= source_date <= diagnosis_end
                )

            diagnosis_dates = sorted(diagnosis_dates, reverse=True)
            if not diagnosis_dates:
                st.info("当前净利润查询范围内暂无销售或考勤记录，暂时没有可诊断的日期。")
            else:
                selected_diagnosis_date = st.selectbox(
                    "选择诊断日期",
                    diagnosis_dates,
                    index=0,
                    format_func=lambda value: value.strftime("%Y/%m/%d"),
                    key="daily_profit_diagnosis_date",
                )
                diagnosis = compute_daily_profit_diagnosis(
                    df_stock,
                    df_sales,
                    df_attendance,
                    selected_diagnosis_date,
                )
                diagnosis_summary = diagnosis["summary"]

                for warning_message in diagnosis["warnings"]:
                    st.warning(warning_message)

                st.markdown("#### 实际 vs 按当前档案原价模拟")
                dg1, dg2, dg3, dg4 = st.columns(4)
                dg1.metric(
                    "实际营业额",
                    f"${diagnosis_summary['实际营业额']:,.2f}",
                )
                dg2.metric(
                    "原价模拟营业额",
                    f"${diagnosis_summary['原价模拟营业额']:,.2f}",
                )
                dg3.metric(
                    "实际现金口径净利润",
                    f"${diagnosis_summary['实际净利润']:,.2f}",
                )
                dg4.metric(
                    "原价模拟现金口径净利润",
                    f"${diagnosis_summary['原价模拟净利润']:,.2f}",
                )

                dg_return1, dg_return2, dg_return3, dg_return4 = st.columns(4)
                dg_return1.metric(
                    "实际高岛屋抽成GST (9%)",
                    f"${diagnosis_summary['实际高岛屋抽成GST(9%)']:,.2f}",
                )
                dg_return2.metric(
                    "原价模拟高岛屋抽成GST (9%)",
                    f"${diagnosis_summary['原价模拟高岛屋抽成GST(9%)']:,.2f}",
                )
                dg_return3.metric(
                    "实际预计银行到账",
                    f"${diagnosis_summary['实际预计银行到账']:,.2f}",
                )
                dg_return4.metric(
                    "原价模拟预计银行到账",
                    f"${diagnosis_summary['原价模拟预计银行到账']:,.2f}",
                )

                dg5, dg6, dg7, dg8 = st.columns(4)
                dg5.metric(
                    "折扣减少营业额",
                    f"${diagnosis_summary['折扣减少营业额']:,.2f}",
                )
                dg6.metric(
                    "折扣减少净利润",
                    f"${diagnosis_summary['折扣减少净利润']:,.2f}",
                )
                dg7.metric(
                    "商品成本",
                    f"${diagnosis_summary['商品成本']:,.2f}",
                )
                dg8.metric(
                    "人工成本",
                    f"${diagnosis_summary['人工成本']:,.2f}",
                )

                diagnosis_detail = diagnosis["sku_detail"]
                if diagnosis_detail.empty:
                    st.info("该日没有 SKU 销售明细；如有考勤记录，上方仍会计入人工成本。")
                else:
                    diagnosis_status_styles = {
                        "资料不完整": "background-color: #fff3cd; color: #664d03;",
                        "亏损销售": "background-color: #f8d7da; color: #842029;",
                        "深度折扣": "background-color: #ffe5d0; color: #7a3e00;",
                        "轻度折扣": "background-color: #fff3cd; color: #664d03;",
                        "接近原价": "background-color: #d1e7dd; color: #0f5132;",
                        "成交价高于当前档案价": "background-color: #cff4fc; color: #055160;",
                        "退款/数量冲抵": "background-color: #e9ecef; color: #495057;",
                    }

                    def color_diagnosis_status(value):
                        return diagnosis_status_styles.get(str(value), "")

                    diagnosis_format = {
                        "销售数量": "{:.2f}",
                        "实际成交单价": "${:.2f}",
                        "当前商品原价": "${:.2f}",
                        "折扣率%": "{:.1f}%",
                        "单件成本": "${:.2f}",
                        "实际单件净贡献": "${:.2f}",
                        "原价单件净贡献": "${:.2f}",
                        "利润损失": "${:.2f}",
                    }
                    try:
                        styled_diagnosis = (
                            diagnosis_detail.style
                            .format(diagnosis_format)
                            .map(color_diagnosis_status, subset=["状态"])
                        )
                    except AttributeError:
                        styled_diagnosis = (
                            diagnosis_detail.style
                            .format(diagnosis_format)
                            .applymap(color_diagnosis_status, subset=["状态"])
                        )
                    st.dataframe(
                        styled_diagnosis,
                        use_container_width=True,
                        hide_index=True,
                    )

    with t6:
        st.subheader("🤝 B2B 大客户与企采订单管理")
        st.info("💡 B2B订单独立核算，免收快闪店抽成！支持【单一商品】与【多件组合套装】双模式。")

        if not df_b2b.empty:
            for num_col in ['总计应收', '已收定金', '货物成本', '物流成本', '关税']:
                df_b2b[num_col] = pd.to_numeric(df_b2b[num_col], errors='coerce').fillna(0.0)
                
            df_b2b['待收尾款'] = df_b2b['总计应收'] - df_b2b['已收定金']
            df_b2b['B2B净利润'] = df_b2b['总计应收'] - df_b2b['货物成本'] - df_b2b['物流成本'] - df_b2b['关税']
            
            df_b2b['预估净利率'] = df_b2b.apply(lambda r: f"{(r['B2B净利润'] / r['总计应收'] * 100):.1f}%" if r['总计应收'] > 0 else "0.0%", axis=1)
            
            tot_b2b_val = df_b2b['总计应收'].sum()
            tot_b2b_collected = df_b2b['已收定金'].sum()
            tot_b2b_pending = df_b2b['待收尾款'].sum()
            tot_b2b_profit = df_b2b['B2B净利润'].sum()
            
            pct_b2b_profit = (tot_b2b_profit / tot_b2b_val * 100) if tot_b2b_val > 0 else 0.0
            
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("💼 B2B 总合同额", f"${tot_b2b_val:.2f}")
            c2.metric("💰 已回款金额", f"${tot_b2b_collected:.2f}")
            c3.metric("⏳ 待结清尾款", f"${tot_b2b_pending:.2f}")
            c4.metric("💎 B2B 预估净利润", f"${tot_b2b_profit:.2f}", delta=f"净利率: {pct_b2b_profit:.1f}%", delta_color="off")

        with st.expander("➕ 录入全新 B2B 订单", expanded=False):
            col1, col2 = st.columns(2)
            b2b_client = col1.text_input("🏢 客户/企业名称 (必填)", placeholder="例如：NGS")
            b2b_date = col2.date_input("📅 建单日期", value=datetime.now())

            order_mode = st.radio("🛒 选择订单商品模式", ["🎯 单一商品 (常规下单)", "📦 多件组合 / 礼盒套装"], horizontal=True)

            final_name = ""
            final_color = ""
            final_qty = 0
            final_price = 0.0
            final_total = 0.0
            final_notes = ""

            if order_mode == "🎯 单一商品 (常规下单)":
                st.write("📦 **商品信息 (二选一)**")
                f_opts_b2b = get_f(df_stock, "").copy() 
                stock_list = []
                if not f_opts_b2b.empty:
                    f_opts_b2b['dn'] = translate_series(f_opts_b2b['商品名称']).fillna('').astype(str)
                    f_opts_b2b['dc'] = translate_series(f_opts_b2b['颜色']).fillna('').astype(str)
                    f_opts_b2b['label'] = f_opts_b2b['dn'] + " (" + f_opts_b2b['dc'] + ")" 
                    stock_list = f_opts_b2b['label'].tolist()
                    
                col_sel, col_cust_name, col_cust_color = st.columns([2, 1.5, 1])
                b2b_prod = col_sel.selectbox("方式A：选择现有商品", ["(不选择)"] + stock_list)
                b2b_custom_prod = col_cust_name.text_input("方式B：手动输入定制商品", placeholder="填写此项将覆盖左侧")
                b2b_custom_color = col_cust_color.text_input("定制颜色", placeholder="选填")

                c_q, c_p = st.columns(2)
                b2b_qty = c_q.number_input("采购数量", min_value=1, value=100, step=10)
                b2b_price = c_p.number_input("B2B 批发单价 ($)", format="%.2f", min_value=0.0)

                final_total = b2b_qty * b2b_price
                final_qty = b2b_qty
                final_price = b2b_price

                if b2b_custom_prod.strip() != "":
                    final_name = b2b_custom_prod.strip()
                    final_color = b2b_custom_color.strip()
                else:
                    if b2b_prod != "(不选择)":
                        sel_disp_name = b2b_prod.rsplit(" (", 1)[0]
                        sel_disp_color = b2b_prod.rsplit(" (", 1)[1].replace(")", "")
                        final_name = t_val(sel_disp_name, 'cn')
                        final_color = t_val(sel_disp_color, 'cn')
                    else:
                        final_name = ""

            else:
                combo_name = st.text_input("📦 组合大单名称 (必填)", placeholder="例如：NGS 100件定制混装礼盒")
                st.write("👇 **请在下方表格中录入组合包含的商品明细 (可自由添加多行)**")
                
                default_df = pd.DataFrame([{"商品或定制名称": "钛杯", "颜色/规格": "默认", "单价($)": 0.0, "数量": 1}])
                
                edited_cart = st.data_editor(
                    default_df, 
                    num_rows="dynamic", 
                    use_container_width=True, 
                    key="b2b_combo_cart",
                    column_config={
                        "单价($)": st.column_config.NumberColumn(format="%.2f", min_value=0.0), 
                        "数量": st.column_config.NumberColumn(min_value=1, step=1)
                    }
                )

                desc_items = []
                for cart_idx, cart_row in edited_cart.iterrows():
                    try:
                        cart_p = float(cart_row["单价($)"])
                        cart_q = int(cart_row["数量"])
                        cart_n = str(cart_row["商品或定制名称"]).strip()
                        cart_c = str(cart_row["颜色/规格"]).strip()
                        if cart_n:
                            final_total += cart_p * cart_q
                            final_qty += cart_q
                            item_str = f"{cart_n}({cart_c})x{cart_q}" if cart_c else f"{cart_n}x{cart_q}"
                            desc_items.append(item_str)
                    except:
                        pass

                st.info(f"🧮 **系统实时核算：** 此组合共计 **{final_qty}** 件物品，总金额 **${final_total:.2f}**")
                final_name = f"【组合】{combo_name.strip()}"
                final_color = "多件混装"
                final_price = 0.0 
                combo_details_str = " + ".join(desc_items)

            st.markdown("---")
            st.write("🚚 **履约成本与交易状态**")
            c10, c11, c12, c13 = st.columns(4)
            b2b_deposit = c10.number_input("已收定金/首款 ($)", format="%.2f", min_value=0.0)
            b2b_cogs = c11.number_input("预估总货物成本 ($)", format="%.2f", min_value=0.0)
            b2b_shipping = c12.number_input("预估物流总成本 ($)", format="%.2f", min_value=0.0)
            b2b_tax = c13.number_input("预估关税 ($)", format="%.2f", min_value=0.0)

            c8, c9, c_dead = st.columns([1, 1.5, 1])
            b2b_status = c8.selectbox("当前状态", ["意向/沟通中", "已付定金/备货中", "已发货/待结尾款", "✅ 订单已完成"])
            b2b_notes = c9.text_input("附加备注信息", placeholder="发货要求等...")
            b2b_deadline = c_dead.date_input("约定交货日期", value=datetime.now() + timedelta(days=30))

            if st.button("🚀 确认创建 B2B 订单", type="primary", use_container_width=True):
                if b2b_client.strip() == "":
                    st.error("⚠️ 请填写客户/企业名称！")
                elif not final_name or final_name == "【组合】":
                    st.error("⚠️ 请正确选择商品或填写组合名称！")
                else:
                    fresh_b2b = JIT_fetch([B2B_SHEET])[B2B_SHEET]
                    
                    balance = final_total - b2b_deposit
                    if order_mode == "📦 多件组合 / 礼盒套装":
                        final_notes_combined = f"明细: {combo_details_str} | 备注: {b2b_notes}"
                    else:
                        final_notes_combined = b2b_notes

                    new_b2b = pd.DataFrame([[
                        b2b_date.strftime("%Y/%m/%d"), b2b_client, final_name, final_color,
                        final_qty, final_price, final_total, b2b_cogs, b2b_shipping, b2b_tax, b2b_deposit, balance,
                        b2b_deadline.strftime("%Y/%m/%d"), b2b_status, final_notes_combined
                    ]], columns=B2B_COLS)

                    fresh_b2b = pd.concat([new_b2b, fresh_b2b], ignore_index=True)
                    save_data(fresh_b2b, B2B_SHEET)
                    st.success(f"✅ B2B 订单创建成功！客户：{b2b_client}")
                    st.rerun()

        st.divider()
        st.markdown("### 📋 B2B 订单明细榜 (全字段解禁，可直接双击涂改)")
        
        f_b2b = get_f(df_b2b, q)
        if not f_b2b.empty:
            v_b2b = f_b2b.copy()
            v_b2b.insert(0, "选择", False)
            
            disabled_cols = ['待收尾款', 'B2B净利润', '预估净利率']
            
            styled_b2b = v_b2b.style.format({
                'B2B单价': '${:.2f}', '总计应收': '${:.2f}', 
                '货物成本': '${:.2f}', '物流成本': '${:.2f}', '关税': '${:.2f}',
                '已收定金': '${:.2f}', '待收尾款': '${:.2f}', 'B2B净利润': '${:.2f}'
            })
            
            editor_key = f"b2b_editor_{st.session_state.b2b_reset_key}"
            edited_b2b = st.data_editor(
                styled_b2b, 
                column_config={
                    "选择": st.column_config.CheckboxColumn("选择", default=False),
                    "订单状态": st.column_config.SelectboxColumn("订单状态", options=["意向/沟通中", "已付定金/备货中", "已发货/待结尾款", "✅ 订单已完成"])
                }, 
                disabled=disabled_cols, 
                use_container_width=True, hide_index=True, 
                key=editor_key
            )
            
            editor_state = st.session_state.get(editor_key, {})
            if editor_state.get("edited_rows"):
                has_real_edits = False
                fresh_b2b = JIT_fetch([B2B_SHEET])[B2B_SHEET]
                for idx, row in edited_b2b.iterrows():
                    editable_cols = ['货物成本', '物流成本', '关税', '已收定金', '订单状态', '约定交期', '备注']
                    is_changed = False
                    for c in editable_cols:
                        if str(row[c]) != str(v_b2b.loc[idx, c]):
                            is_changed = True
                            break
                    
                    if is_changed:
                        has_real_edits = True
                        for col in B2B_COLS:
                            if col in row:
                                fresh_b2b.at[idx, col] = row[col]
                        
                        total_receivable = float(row['总计应收'] or 0)
                        deposit = float(row['已收定金'] or 0)
                        fresh_b2b.at[idx, '待收尾款'] = total_receivable - deposit
                        
                if has_real_edits:
                    save_data(fresh_b2b[B2B_COLS], B2B_SHEET) 
                    st.success("✅ B2B 订单修改已全量精准保存！")
                    st.session_state.b2b_reset_key += 1
                    st.rerun()

            selected_b2b = edited_b2b[edited_b2b["选择"] == True]
            if not selected_b2b.empty:
                bc1, bc2, _ = st.columns([1.5, 1.5, 4])
                with bc1:
                    if st.button("🗑️ 删除选中订单", type="primary", key="del_b2b"):
                        fresh_b2b = JIT_fetch([B2B_SHEET])[B2B_SHEET]
                        for _, row in selected_b2b.iterrows():
                            fresh_b2b = fresh_b2b[~((fresh_b2b['客户名称'].astype(str).str.strip() == str(row['客户名称']).strip()) & (fresh_b2b['商品名称'].astype(str).str.strip() == str(row['商品名称']).strip()) & (fresh_b2b['创建日期'].astype(str).str.strip() == str(row['创建日期']).strip()))]
                        save_data(fresh_b2b[B2B_COLS], B2B_SHEET)
                        st.session_state.b2b_reset_key += 1 
                        st.rerun()
                with bc2: st.button("🔄 取消选中", key="btn_cancel_b2b", on_click=clear_b2b)
        else:
            st.info("💡 暂无 B2B 订单记录或没有找到符合搜索条件的订单。")

    with t7:
        st.subheader("🗣️ 新加坡本地客户产品反馈池")
        st.info("💡 收集一线真实声音：不论是产品性能还是非产品的本土化优化，都是下一步行动的数据支撑！")

        fb_type_options = [
            "产品功能性", "产品优化", 
            "保温保冷效能", "外观颜值 / 颜色", "材质手感 / 重量", 
            "清洗 / 异味问题", "杯盖 / 密封性", "价格因素", 
            "🌏 本土化优化 (非产品)", "夸奖 / 好评", "其他建议"
        ]
        fb_customer_options = ["本地散客", "VIP / 老客复购", "送礼需求", "游客", "B2B企业客户"]
        fb_status_options = ["🚨 待处理 / 待评估", "📝 已记录 / 待反馈工厂", "✅ 已解决 / 已采纳"]

        with st.expander("➕ 快速录入新反馈", expanded=True):
            f_opts_fb = get_f(df_stock, "").copy()
            with st.form("add_feedback"):
                c1, c2 = st.columns(2)
                fb_date = c1.date_input("反馈日期", value=datetime.now())
                if not f_opts_fb.empty:
                    fb_prod = c2.selectbox("提及的商品", f_opts_fb['商品名称'].unique().tolist() + ["全系产品 / 通用"])
                else:
                    fb_prod = c2.text_input("提及的商品", "全系产品 / 通用")

                c3, c4 = st.columns(2)
                fb_type = c3.selectbox("反馈痛点 / 类型", fb_type_options)
                fb_customer = c4.selectbox("客户画像", fb_customer_options)

                fb_detail = st.text_area("🗣️ 客户原话或详细描述 (越具体越好)", placeholder="例如：客人觉得杯盖拧起来有点紧，或者希望包装袋能换成本地人更喜欢的材质...")

                fb_status = st.selectbox("当前跟进状态", fb_status_options)

                if st.form_submit_button("保存客户反馈", type="primary", use_container_width=True):
                    if fb_detail.strip() == "":
                        st.warning("⚠️ 详细反馈内容不能为空！")
                    else:
                        fresh_fb = JIT_fetch([FEEDBACK_SHEET])[FEEDBACK_SHEET]
                        new_fb = pd.DataFrame([[
                            fb_date.strftime("%Y/%m/%d"), fb_prod, fb_customer, fb_type, fb_detail, fb_status
                        ]], columns=FEEDBACK_COLS)
                        fresh_fb = pd.concat([new_fb, fresh_fb], ignore_index=True)
                        save_data(fresh_fb, FEEDBACK_SHEET)
                        st.success("✅ 宝贵的一线反馈已入库！")
                        st.rerun()

        st.divider()
        
        f_fb = get_f(df_feedback, q)
        if not f_fb.empty:
            fb_c1, fb_c2 = st.columns(2)
            with fb_c1:
                st.markdown("**📌 哪些痛点被疯狂吐槽？(分类雷达)**")
                type_counts = f_fb['反馈类型'].value_counts()
                st.bar_chart(type_counts)
            with fb_c2:
                st.markdown("**📌 哪款产品话题度最高？(商品雷达)**")
                prod_counts = f_fb['商品名称'].value_counts()
                st.bar_chart(prod_counts)

            st.markdown("### 📋 客户反馈追踪处理台 (可直接涂改所有项目)")
            v_fb = f_fb.copy()
            v_fb.insert(0, "选择", False)

            editor_key = f"fb_editor_{st.session_state.fb_reset_key}"
            edited_fb = st.data_editor(
                v_fb,
                column_config={
                    "选择": st.column_config.CheckboxColumn("选择", default=False),
                    "跟进状态": st.column_config.SelectboxColumn("跟进状态", options=fb_status_options),
                    "反馈类型": st.column_config.SelectboxColumn("反馈类型", options=fb_type_options),
                    "客户画像": st.column_config.SelectboxColumn("客户画像", options=fb_customer_options)
                },
                disabled=[], 
                use_container_width=True, hide_index=True,
                key=editor_key
            )

            editor_state = st.session_state.get(editor_key, {})
            if editor_state.get("edited_rows"):
                has_real_edits = False
                fresh_fb = JIT_fetch([FEEDBACK_SHEET])[FEEDBACK_SHEET]
                for idx, row in edited_fb.iterrows():
                    is_changed = False
                    for c in FEEDBACK_COLS:
                        if str(row[c]) != str(v_fb.loc[idx, c]):
                            is_changed = True
                            break
                    if is_changed:
                        has_real_edits = True
                        for col in FEEDBACK_COLS:
                            fresh_fb.at[idx, col] = row[col]
                if has_real_edits:
                    save_data(fresh_fb, FEEDBACK_SHEET)
                    st.success("✅ 客户反馈修改已全量精准保存！")
                    st.session_state.fb_reset_key += 1
                    st.rerun()

            selected_fb = edited_fb[edited_fb["选择"] == True]
            if not selected_fb.empty:
                fbc1, fbc2, _ = st.columns([1.5, 1.5, 4])
                with fbc1:
                    if st.button("🗑️ 删除选中反馈", type="primary", key="del_fb"):
                        fresh_fb = JIT_fetch([FEEDBACK_SHEET])[FEEDBACK_SHEET]
                        for _, row in selected_fb.iterrows():
                            fresh_fb = fresh_fb[~((fresh_fb['详细原话'].astype(str).str.strip() == str(row['详细原话']).strip()) & (fresh_fb['反馈日期'].astype(str).str.strip() == str(row['反馈日期']).strip()) & (fresh_fb['商品名称'].astype(str).str.strip() == str(row['商品名称']).strip()))]
                        save_data(fresh_fb, FEEDBACK_SHEET)
                        st.session_state.fb_reset_key += 1
                        st.rerun()
                with fbc2: st.button("🔄 取消选中", key="btn_cancel_fb", on_click=clear_fb)
        else:
            st.info("💡 暂无客户反馈记录或没有找到符合条件的反馈。")

    with t8:
        st.subheader("🧠 战略 BI")
        st.info("新的 BI 已移到左侧「📅 档期中心 / Popup 对比」。在那里可以管理档期、做单档期 SKU 复盘，并进行两个 popup 档期对比。")
        if st.button("📅 打开档期中心 / Popup 对比", type="primary", use_container_width=True, key="open_campaign_bi_from_tab"):
            st.session_state.admin_page = "campaign_bi"
            st.rerun()

    if t9 is not None:
        with t9:
            render_lazada_workspace()

# ================= 🚀 Tab 3/4: 厂商专属层 (Supplier) =================
elif is_supplier:
    with t1:
        render_inventory_snapshot('supplier')
        
    with t2:
        st.subheader(t("🧾 销售产品对账查询", "🧾 Sold Items Reconciliation"))
        if not df_sales.empty:
            df_s = df_sales.copy()
            df_s['日期_dt'] = pd.to_datetime(df_s['日期'], errors='coerce')
            df_s = df_s.dropna(subset=['日期_dt'])
            if not df_s.empty:
                s_start, s_end = date_range_picker("📅 选择查询日期区间", "📅 Select Date Range", key="sup_sales_date_today")
                    
                f_s = df_s[(df_s['日期_dt'].dt.date >= s_start) & (df_s['日期_dt'].dt.date <= s_end)]
                f_s = get_f(f_s, q)
                if not f_s.empty:
                    f_s['销售数量'] = pd.to_numeric(f_s['销售数量'], errors='coerce').fillna(0)
                    tot_qty = f_s['销售数量'].sum()
                    
                    st.metric(t("📦 区间总售出件数", "📦 Total Items Sold"), f"{int(tot_qty)}")
                    
                    f_s['商品名称'] = translate_series(f_s['商品名称'])
                    f_s['颜色'] = translate_series(f_s['颜色'])
                    supplier_sales_cols = ['日期', '商品名称', '颜色', '销售数量']
                    supplier_sales = (
                        f_s[supplier_sales_cols]
                        .groupby(['日期', '商品名称', '颜色'], as_index=False)['销售数量']
                        .sum()
                        .sort_values('日期', ascending=False)
                    )
                    
                    df_disp = supplier_sales.copy()
                    if st.session_state.lang == 'en': df_disp.rename(columns=col_map, inplace=True)
                    st.dataframe(df_disp, use_container_width=True, hide_index=True)
                else: st.info(t("该区间内无符合条件的记录。", "No records found in this range."))
    
    with t3:
        st.subheader(t("📦 进货与入库对账单 (ERP 底单)", "📦 Inbound Records"))
        r_s, r_e = date_range_picker("📅 入库对账日期区间", "📅 Inbound Record Date Range", key="supplier_restock_range_today")
        st.info(f"📅 此对账单按上方日期区间计算：**{r_s}** 至 **{r_e}**")
        
        if not df_restock.empty:
            dr = df_restock.copy()
            dr['dt'] = pd.to_datetime(dr['记录日期'], errors='coerce')
            dr = dr.dropna(subset=['dt'])
            if not dr.empty:
                fr = dr[(dr['dt'].dt.date >= r_s) & (dr['dt'].dt.date <= r_e)]
                fr = get_f(fr, q)
                
                if not fr.empty:
                    fr['操作类型'] = translate_series(fr['操作类型'])
                    a_ops = [str(x) for x in fr['操作类型'].fillna('').unique().tolist() if str(x).strip() != '']
                    s_defs = list(set([op for op in [t_val("入库", "en"), t_val("初始建档", "en"), "入库", "初始建档"] if op in a_ops]))
                    
                    tf = st.multiselect(t("筛选操作类型", "Filter Ops"), options=a_ops, default=s_defs)
                    if tf:
                        fr = fr[fr['操作类型'].isin(tf)]
                        fr['商品名称'] = translate_series(fr['商品名称'])
                        fr['颜色'] = translate_series(fr['颜色'])
                        
                        tot_i = fr['变动数量'].apply(lambda x: pd.to_numeric(x, errors='coerce')).fillna(0).sum()
                        st.metric(t("🚛 筛选后累计变动数量", "🚛 Total Qty"), f"{int(tot_i)}")
                        
                        show_cols = ['记录日期', '操作类型', '商品名称', '颜色', '变动数量', '库位详情', '备注']
                        df_disp = fr[show_cols].copy()
                        if st.session_state.lang == 'en': df_disp.rename(columns=col_map, inplace=True)
                        st.dataframe(df_disp, use_container_width=True, hide_index=True)
                    else:
                        st.info(t("无对应类型的记录。", "No records matched."))
                else:
                    st.info(t("该区间无对账记录。", "No records in range."))

    with t4:
        st.subheader(t("🤝 B2B 订单对账单", "🤝 B2B Orders"))
        b_s, b_e = date_range_picker("📅 B2B 订单日期区间", "📅 B2B Order Date Range", key="supplier_b2b_range_today")
        st.info(f"📅 此对账单按上方日期区间计算：**{b_s}** 至 **{b_e}**")
        
        if not df_b2b.empty:
            db = df_b2b.copy()
            db['dt'] = pd.to_datetime(db['创建日期'], errors='coerce')
            db = db.dropna(subset=['dt'])
            if not db.empty:
                fb = db[(db['dt'].dt.date >= b_s) & (db['dt'].dt.date <= b_e)]
                fb = get_f(fb, q)
                
                if not fb.empty:
                    for c in ['采购数量', 'B2B单价', '总计应收', '已收定金']:
                        if c in fb.columns: fb[c] = pd.to_numeric(fb[c], errors='coerce').fillna(0.0)
                    fb['待收尾款'] = fb['总计应收'] - fb['已收定金']
                    
                    c1, c2 = st.columns(2)
                    c1.metric(t("📦 B2B 总采购件数", "📦 Total B2B Qty"), f"{int(fb['采购数量'].sum())}")
                    c2.metric(t("💰 B2B 总计应收金额", "💰 Total B2B Value"), f"${fb['总计应收'].sum():.2f}")
                    
                    fb['商品名称'] = translate_series(fb['商品名称'])
                    fb['颜色'] = translate_series(fb['颜色'])
                    fb['订单状态'] = translate_series(fb['订单状态'])
                    
                    df_disp = fb[['创建日期', '客户名称', '商品名称', '颜色', '采购数量', 'B2B单价', '总计应收', '已收定金', '待收尾款', '约定交期', '订单状态', '备注']].copy()
                    if st.session_state.lang == 'en': df_disp.rename(columns=col_map, inplace=True)
                    uc, tc, dc, bc = ('B2B Price', 'Total Recv.', 'Deposit', 'Balance') if st.session_state.lang == 'en' else ('B2B单价', '总计应收', '已收定金', '待收尾款')
                    st.dataframe(df_disp.style.format({uc: '${:.2f}', tc: '${:.2f}', dc: '${:.2f}', bc: '${:.2f}'}), use_container_width=True, hide_index=True)
                else:
                    st.info(t("该区间无数据。", "No records in range."))

# ================= 🚀 Tab 3: 员工打卡层 (Employee) =================
elif is_employee:
    with t1:
        render_inventory_snapshot('employee')
        
    with t2:
        render_pos_engine('employee')
        st.divider()
        st.markdown(t("### 📝 我的销售流水 (只读)", "### 📝 My Sales Logs (Read-only)"))
        log_date = st.date_input(t("查询日期", "Log Date"), value=datetime.now().date(), key="employee_sales_log_date")
        fresh_sales_view = JIT_fetch([SALES_SHEET])[SALES_SHEET]
        f_sl = get_f(fresh_sales_view, q)
        if not f_sl.empty:
            log_date_str = log_date.strftime("%Y/%m/%d")
            current_staff = str(st.session_state.get("current_user", "")).strip()
            today_sales = f_sl[(f_sl['日期'].astype(str).str.strip() == log_date_str) & (f_sl['收银员'].astype(str).str.strip() == current_staff)].copy()
            today_sales = sort_sales_latest_first(today_sales)
            if not today_sales.empty:
                today_sales['成交单价'] = pd.to_numeric(today_sales['成交单价'], errors='coerce').fillna(0.0)
                today_sales['总营业额'] = pd.to_numeric(today_sales['总营业额'], errors='coerce').fillna(0.0)
                today_sales['商品名称'] = translate_series(today_sales['商品名称'])
                today_sales['颜色'] = translate_series(today_sales['颜色'])
                if st.session_state.lang == 'en': today_sales.rename(columns=col_map, inplace=True)
                
                u_col = 'Unit Price' if st.session_state.lang == 'en' else '成交单价'
                t_col = 'Total Amount' if st.session_state.lang == 'en' else '总营业额'
                st.dataframe(today_sales.style.format({u_col: '${:.2f}', t_col: '${:.2f}'}), use_container_width=True, hide_index=True)
            else:
                st.write(t("该日期暂无你的销售流水。", "No sales logs for you on this date."))
                
    with t3:
        st.subheader(t("⏰ 员工考勤打卡", "⏰ Staff Timeclock"))
        st.info(t("💡 请如实填报您的上下班时间，系统将自动核算工资。", "💡 Please log your daily working hours below. System will auto-calculate wage."))
        
        with st.form("emp_attendance_form"):
            emp_name = st.session_state.current_user
            st.markdown(f"**{t('当前打卡人', 'Current Staff')}:** `{emp_name}`")
            
            att_date = st.date_input(t("工作日期", "Work Date"), value=datetime.now())
            
            c1, c2 = st.columns(2)
            att_start = c1.time_input(t("上班时间", "Clock In Time"), value=time(10, 0))
            att_end = c2.time_input(t("下班时间", "Clock Out Time"), value=time(18, 0))
            allowed_shift_systems = st.session_state.get('allowed_category_systems', [ACTIVE_CATEGORY_SYSTEM])
            shift_scopes = [CATEGORY_SYSTEMS[key]['label'] for key in allowed_shift_systems if key in CATEGORY_SYSTEMS]
            if len(shift_scopes) > 1:
                shift_scopes.append('共用')
            if not shift_scopes:
                shift_scopes = [ACTIVE_SYSTEM_CONFIG['label']]
            active_shift_scope = ACTIVE_SYSTEM_CONFIG['label']
            att_scope = st.selectbox(
                t("本班归属", "Shift system"), shift_scopes,
                index=shift_scopes.index(active_shift_scope) if active_shift_scope in shift_scopes else 0,
            )
            
            if st.form_submit_button(t("✅ 确认打卡 (提交本班次)", "✅ Submit Time"), type="primary", use_container_width=True):
                fresh_att = JIT_fetch([ATT_SHEET])[ATT_SHEET]
                fresh_emp = JIT_fetch([EMP_SHEET])[EMP_SHEET]
                
                # 计算时长
                dt_start = datetime.combine(att_date, att_start)
                dt_end = datetime.combine(att_date, att_end)
                if dt_end < dt_start: dt_end += timedelta(days=1)
                duration_hours = (dt_end - dt_start).total_seconds() / 3600.0
                
                # 强转去空格防匹配报错
                emp_rows = fresh_emp[fresh_emp['员工姓名'].astype(str).str.strip() == str(emp_name).strip()]
                if not emp_rows.empty: hourly_wage = to_float(emp_rows.iloc[0]['时薪'])
                else: hourly_wage = 0.0
                
                total_wage = duration_hours * hourly_wage
                
                new_att = pd.DataFrame([[
                    emp_name, att_date.strftime("%Y/%m/%d"), 
                    att_start.strftime("%H:%M"), att_end.strftime("%H:%M"), 
                    round(duration_hours, 2), round(total_wage, 2), att_scope
                ]], columns=ATT_COLS)
                
                fresh_att = pd.concat([new_att, fresh_att], ignore_index=True)
                save_data(fresh_att, ATT_SHEET) 
                
                st.success(t(f"打卡成功！共计 {round(duration_hours, 1)} 小时。", f"Success! Total {round(duration_hours, 1)} hrs."))
                st.rerun()

        st.divider()
        st.markdown(t("### 📝 我的历史打卡记录 (只读)", "### 📝 My Time Logs (Read-only)"))
        f_att = get_f(df_attendance, q)
        my_att = f_att[f_att['员工姓名'].astype(str).str.strip() == str(st.session_state.current_user).strip()].copy() if not f_att.empty else pd.DataFrame()
        
        if not my_att.empty:
            my_att['核算薪资'] = pd.to_numeric(my_att['核算薪资'], errors='coerce').fillna(0.0)
            my_disp = my_att.copy()
            if st.session_state.lang == 'en': my_disp.rename(columns=col_map, inplace=True)
            w_col = 'Est. Wage' if st.session_state.lang == 'en' else '核算薪资'
            st.dataframe(my_disp.style.format({w_col: '${:.2f}'}), use_container_width=True, hide_index=True)
            
            tot_h = pd.to_numeric(my_att['工作时长'], errors='coerce').fillna(0).sum()
            tot_w = my_att['核算薪资'].sum()
            c3, c4 = st.columns(2)
            c3.metric(t("累积总工时", "Total Hours"), f"{tot_h:.1f}")
            c4.metric(t("预估总薪资", "Total Est. Wage"), f"${tot_w:.2f}")
        else:
            st.info(t("暂无打卡记录。", "No time logs found."))

        with st.expander("🧾 我的每日关店报告", expanded=False):
            employee_daily_close_user = str(
                st.session_state.get("current_user", "")
            ).strip()
            employee_daily_close_user_key = (
                employee_daily_close_user.casefold()
            )
            (
                employee_daily_close_permission_frame,
                employee_daily_close_permission_error,
            ) = load_employee_permissions_safe()
            employee_daily_close_session_systems = [
                system_key
                for system_key in st.session_state.get(
                    "allowed_category_systems",
                    [],
                )
                if system_key in CATEGORY_SYSTEMS
            ]
            if employee_daily_close_permission_error:
                employee_daily_close_allowed_systems = []
                employee_daily_close_access_error = (
                    employee_daily_close_permission_error
                )
            else:
                (
                    employee_daily_close_allowed_systems,
                    employee_daily_close_access_error,
                ) = _resolve_employee_close_access(
                    employee_daily_close_permission_frame,
                    employee_daily_close_user,
                    employee_daily_close_session_systems,
                )

            if not employee_daily_close_allowed_systems:
                st.session_state.pop(
                    "employee_daily_close_snapshot",
                    None,
                )
                st.session_state.pop(
                    "employee_daily_close_flash",
                    None,
                )
                st.warning(
                    employee_daily_close_access_error
                    or "当前账号没有可提交关店报告的品类权限。"
                )
            else:
                employee_daily_close_flash = st.session_state.pop(
                    "employee_daily_close_flash",
                    "",
                )
                if employee_daily_close_flash:
                    st.success(employee_daily_close_flash)

                with st.form("employee_daily_close_query_form"):
                    employee_daily_close_date = st.date_input(
                        "报告日期",
                        value=datetime.now().date(),
                        key="employee_daily_close_date",
                    )
                    if len(employee_daily_close_allowed_systems) == 1:
                        employee_daily_close_system = (
                            employee_daily_close_allowed_systems[0]
                        )
                        st.caption(
                            "当前品类："
                            f"{CATEGORY_SYSTEMS[employee_daily_close_system]['label']}"
                        )
                    else:
                        employee_daily_close_system_labels = {
                            CATEGORY_SYSTEMS[system_key]["label"]: system_key
                            for system_key in employee_daily_close_allowed_systems
                        }
                        employee_daily_close_selected_label = st.selectbox(
                            "品类系统",
                            list(employee_daily_close_system_labels.keys()),
                            key="employee_daily_close_system",
                        )
                        employee_daily_close_system = (
                            employee_daily_close_system_labels[
                                employee_daily_close_selected_label
                            ]
                        )
                    employee_daily_close_query_submitted = (
                        st.form_submit_button(
                            "查看/刷新关店数据",
                            use_container_width=True,
                        )
                    )

                if employee_daily_close_query_submitted:
                    load_employee_permissions_safe.clear()
                    (
                        employee_daily_close_query_permissions,
                        employee_daily_close_query_permission_error,
                    ) = load_employee_permissions_safe()
                    if employee_daily_close_query_permission_error:
                        employee_daily_close_query_allowed = []
                        employee_daily_close_query_access_error = (
                            employee_daily_close_query_permission_error
                        )
                    else:
                        (
                            employee_daily_close_query_allowed,
                            employee_daily_close_query_access_error,
                        ) = _resolve_employee_close_access(
                            employee_daily_close_query_permissions,
                            employee_daily_close_user,
                            employee_daily_close_session_systems,
                        )
                    employee_daily_close_day_value = pd.to_datetime(
                        employee_daily_close_date,
                        errors="coerce",
                    )
                    if (
                        employee_daily_close_system
                        not in employee_daily_close_query_allowed
                    ):
                        st.session_state.pop(
                            "employee_daily_close_snapshot",
                            None,
                        )
                        st.session_state.pop(
                            "employee_daily_close_flash",
                            None,
                        )
                        st.warning(
                            employee_daily_close_query_access_error
                            or "当前账号没有该品类权限，未读取关店数据。"
                        )
                    elif pd.isna(employee_daily_close_day_value):
                        st.warning("报告日期无法识别，请重新选择。")
                    else:
                        employee_daily_close_allowed_systems = (
                            employee_daily_close_query_allowed
                        )
                        employee_daily_close_day = (
                            employee_daily_close_day_value.date()
                        )
                        (
                            employee_daily_close_data,
                            employee_daily_close_source_error,
                        ) = load_category_close_data_safe(
                            employee_daily_close_system
                        )
                        if employee_daily_close_source_error:
                            st.warning(employee_daily_close_source_error)
                        load_daily_close_records_safe.clear()
                        (
                            employee_daily_close_records,
                            employee_daily_close_record_error,
                        ) = load_daily_close_records_safe()
                        employee_daily_close_summary = (
                            build_daily_close_summary(
                                employee_daily_close_data["stock"],
                                employee_daily_close_data["sales"],
                                df_attendance,
                                employee_daily_close_data["restock"],
                                employee_daily_close_day,
                                allocated_wage=None,
                            )
                        )
                        employee_daily_close_safe_view = get_daily_close_view(
                            employee_daily_close_summary,
                            "employee",
                            employee_daily_close_user,
                        )
                        employee_daily_close_saved_record = None
                        if (
                            not employee_daily_close_records.empty
                            and not employee_daily_close_record_error
                        ):
                            employee_daily_close_record_dates = pd.to_datetime(
                                employee_daily_close_records["报告日期"],
                                errors="coerce",
                            ).dt.date
                            employee_daily_close_record_systems = (
                                employee_daily_close_records["品类系统"]
                                .fillna("")
                                .astype(str)
                                .str.strip()
                            )
                            employee_daily_close_system_label = (
                                CATEGORY_SYSTEMS[
                                    employee_daily_close_system
                                ]["label"]
                            )
                            employee_daily_close_record_rows = (
                                employee_daily_close_records.loc[
                                    employee_daily_close_record_dates.eq(
                                        employee_daily_close_day
                                    )
                                    & employee_daily_close_record_systems.isin(
                                        [
                                            employee_daily_close_system,
                                            employee_daily_close_system_label,
                                        ]
                                    )
                                ]
                            )
                            if not employee_daily_close_record_rows.empty:
                                employee_daily_close_saved_record = (
                                    employee_daily_close_record_rows.iloc[
                                        -1
                                    ].to_dict()
                                )
                        if not employee_daily_close_source_error:
                            st.session_state[
                                "employee_daily_close_snapshot"
                            ] = {
                                "safe_view": employee_daily_close_safe_view,
                                "date": employee_daily_close_day,
                                "system": employee_daily_close_system,
                                "saved_record": (
                                    employee_daily_close_saved_record
                                ),
                                "record_error": (
                                    employee_daily_close_record_error
                                ),
                                "status": close_report_status(
                                    employee_daily_close_saved_record
                                ),
                            }

                employee_daily_close_snapshot = st.session_state.get(
                    "employee_daily_close_snapshot"
                )
                if (
                    employee_daily_close_snapshot is not None
                    and employee_daily_close_snapshot.get("system")
                    not in employee_daily_close_allowed_systems
                ):
                    st.session_state.pop("employee_daily_close_snapshot", None)
                    employee_daily_close_snapshot = None
                    st.warning(
                        "原关店快照不在当前品类权限内，请重新查询。"
                    )
                if employee_daily_close_snapshot is None:
                    st.info(
                        "选择日期后点击“查看/刷新关店数据”。"
                        "未点击时不会读取后台或重新计算。"
                    )
                else:
                    employee_daily_close_render_system = (
                        employee_daily_close_snapshot["system"]
                    )
                    employee_daily_close_render_day = (
                        employee_daily_close_snapshot["date"]
                    )
                    employee_daily_close_safe_view = (
                        employee_daily_close_snapshot["safe_view"]
                    )
                    employee_daily_close_saved_record = (
                        employee_daily_close_snapshot.get("saved_record")
                    )
                    employee_daily_close_record_error = (
                        employee_daily_close_snapshot.get("record_error", "")
                    )
                    if employee_daily_close_record_error:
                        st.warning(employee_daily_close_record_error)

                    st.markdown(
                        f"#### "
                        f"{CATEGORY_SYSTEMS[employee_daily_close_render_system]['label']}"
                        f"｜{employee_daily_close_render_day.strftime('%Y/%m/%d')}"
                    )
                    employee_daily_close_public = (
                        employee_daily_close_safe_view["summary"]
                    )
                    employee_close_m1, employee_close_m2, employee_close_m3 = (
                        st.columns(3)
                    )
                    employee_close_m1.metric(
                        "营业额",
                        f"${employee_daily_close_public['营业额']:.2f}",
                    )
                    employee_close_m2.metric(
                        "订单数",
                        f"{int(employee_daily_close_public['订单数'])} 单",
                    )
                    employee_close_m3.metric(
                        "售出件数",
                        f"{int(employee_daily_close_public['售出件数'])} 件",
                    )
                    employee_close_m4, employee_close_m5 = st.columns(2)
                    employee_close_m4.metric(
                        "我的销售额",
                        f"${employee_daily_close_public['我的销售额']:.2f}",
                    )
                    employee_close_m5.metric(
                        "我的工时",
                        f"{employee_daily_close_public['我的工时']:.2f} 小时",
                    )

                    st.markdown("##### Top SKU")
                    employee_daily_close_top = (
                        employee_daily_close_safe_view["top_skus"]
                    )
                    if employee_daily_close_top.empty:
                        st.caption("该日期暂无销售商品。")
                    else:
                        st.dataframe(
                            employee_daily_close_top,
                            use_container_width=True,
                            hide_index=True,
                        )

                    employee_daily_close_status = close_report_status(
                        employee_daily_close_saved_record
                    )
                    employee_daily_close_status_icon = {
                        "未提交": "⚪",
                        "已提交": "✅",
                        "有异常": "⚠️",
                    }.get(employee_daily_close_status, "⚪")
                    st.markdown(
                        f"##### {employee_daily_close_status_icon} "
                        f"当前提交状态：{employee_daily_close_status}"
                    )
                    if employee_daily_close_saved_record:
                        st.caption(
                            "最后提交："
                            f"{employee_daily_close_saved_record.get('最后提交人', '')}"
                            "｜"
                            f"{employee_daily_close_saved_record.get('最后提交时间', '')}"
                        )

                    employee_daily_close_existing = (
                        employee_daily_close_saved_record or {}
                    )
                    employee_daily_close_inventory_default = (
                        employee_daily_close_existing.get("库存状态", "正常")
                    )
                    if employee_daily_close_inventory_default not in {
                        "正常",
                        "有异常",
                    }:
                        employee_daily_close_inventory_default = "正常"
                    employee_daily_close_special_default = (
                        employee_daily_close_existing.get(
                            "特殊事项状态",
                            "没有",
                        )
                    )
                    if employee_daily_close_special_default not in {
                        "没有",
                        "有",
                    }:
                        employee_daily_close_special_default = "没有"

                    employee_daily_close_saved_revision = str(
                        employee_daily_close_existing.get(
                            "最后提交时间",
                            "",
                        )
                    ).strip()
                    employee_daily_close_form_context = "|".join(
                        [
                            employee_daily_close_user_key,
                            employee_daily_close_render_day.isoformat(),
                            employee_daily_close_render_system,
                            employee_daily_close_saved_revision,
                            json.dumps(
                                {
                                    key: str(
                                        employee_daily_close_existing.get(
                                            key,
                                            "",
                                        )
                                    )
                                    for key in (
                                        "库存状态",
                                        "特殊事项状态",
                                        "异常说明",
                                        "客户反馈",
                                        "明日交接事项",
                                    )
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        ]
                    )
                    employee_daily_close_form_token = hashlib.sha256(
                        employee_daily_close_form_context.encode("utf-8")
                    ).hexdigest()[:16]
                    employee_daily_close_form_key = (
                        "employee_daily_close_form_"
                        f"{employee_daily_close_form_token}"
                    )

                    with st.form(employee_daily_close_form_key):
                        employee_close_f1, employee_close_f2 = st.columns(2)
                        employee_daily_close_inventory_status = (
                            employee_close_f1.radio(
                                "库存状态",
                                ["正常", "有异常"],
                                index=(
                                    1
                                    if employee_daily_close_inventory_default
                                    == "有异常"
                                    else 0
                                ),
                                horizontal=True,
                                key=(
                                    "employee_daily_close_inventory_"
                                    f"{employee_daily_close_form_token}"
                                ),
                            )
                        )
                        employee_daily_close_special_status = (
                            employee_close_f2.radio(
                                "坏货、换货或待处理订单",
                                ["没有", "有"],
                                index=(
                                    1
                                    if employee_daily_close_special_default
                                    == "有"
                                    else 0
                                ),
                                horizontal=True,
                                key=(
                                    "employee_daily_close_special_"
                                    f"{employee_daily_close_form_token}"
                                ),
                            )
                        )
                        employee_daily_close_explanation = st.text_area(
                            "异常说明",
                            value=employee_daily_close_existing.get(
                                "异常说明",
                                "",
                            ),
                            key=(
                                "employee_daily_close_explanation_"
                                f"{employee_daily_close_form_token}"
                            ),
                        )
                        employee_daily_close_feedback = st.text_area(
                            "客户反馈",
                            value=employee_daily_close_existing.get(
                                "客户反馈",
                                "",
                            ),
                            key=(
                                "employee_daily_close_feedback_"
                                f"{employee_daily_close_form_token}"
                            ),
                        )
                        employee_daily_close_handover = st.text_area(
                            "明日交接",
                            value=employee_daily_close_existing.get(
                                "明日交接事项",
                                "",
                            ),
                            key=(
                                "employee_daily_close_handover_"
                                f"{employee_daily_close_form_token}"
                            ),
                        )
                        employee_daily_close_save_submitted = (
                            st.form_submit_button(
                                "保存关店备注",
                                type="primary",
                                use_container_width=True,
                            )
                        )

                    if employee_daily_close_save_submitted:
                        (
                            employee_daily_close_latest_employees,
                            employee_daily_close_latest_permission_error,
                        ) = _load_employee_permissions_uncached_safe()
                        if employee_daily_close_latest_permission_error:
                            st.session_state.pop(
                                "employee_daily_close_snapshot",
                                None,
                            )
                            st.session_state.pop(
                                "employee_daily_close_flash",
                                None,
                            )
                            employee_daily_close_latest_allowed = []
                            employee_daily_close_latest_access_error = (
                                employee_daily_close_latest_permission_error
                            )
                        else:
                            (
                                employee_daily_close_latest_allowed,
                                employee_daily_close_latest_access_error,
                            ) = _resolve_employee_close_access(
                                employee_daily_close_latest_employees,
                                employee_daily_close_user,
                                employee_daily_close_session_systems,
                            )
                        employee_daily_close_permission_ok = (
                            employee_daily_close_render_system
                            in employee_daily_close_latest_allowed
                        )

                        if not employee_daily_close_permission_ok:
                            st.session_state.pop(
                                "employee_daily_close_snapshot",
                                None,
                            )
                            st.session_state.pop(
                                "employee_daily_close_flash",
                                None,
                            )
                            st.error(
                                employee_daily_close_latest_access_error
                                or "当前账号已没有该品类权限，关店备注未保存。"
                            )
                        else:
                            (
                                employee_daily_close_payload_ok,
                                employee_daily_close_payload_error,
                            ) = validate_daily_close_payload(
                                employee_daily_close_inventory_status,
                                employee_daily_close_special_status,
                                employee_daily_close_explanation,
                            )
                            if not employee_daily_close_payload_ok:
                                st.warning(
                                    employee_daily_close_payload_error
                                )
                            else:
                                employee_daily_close_record = {
                                    "报告日期": (
                                        employee_daily_close_render_day.strftime(
                                            "%Y/%m/%d"
                                        )
                                    ),
                                    "品类系统": (
                                        employee_daily_close_render_system
                                    ),
                                    "库存状态": (
                                        employee_daily_close_inventory_status
                                    ),
                                    "特殊事项状态": (
                                        employee_daily_close_special_status
                                    ),
                                    "异常说明": (
                                        employee_daily_close_explanation.strip()
                                    ),
                                    "客户反馈": (
                                        employee_daily_close_feedback.strip()
                                    ),
                                    "明日交接事项": (
                                        employee_daily_close_handover.strip()
                                    ),
                                    "最后提交人": employee_daily_close_user,
                                    "最后提交时间": datetime.now().strftime(
                                        "%Y/%m/%d %H:%M:%S"
                                    ),
                                }
                                employee_daily_close_latest_close = (
                                    upsert_daily_close_record(
                                        pd.DataFrame(
                                            columns=DAILY_CLOSE_COLS
                                        ),
                                        employee_daily_close_record,
                                        DAILY_CLOSE_COLS,
                                    )
                                )
                                (
                                    employee_daily_close_saved,
                                    employee_daily_close_save_error,
                                ) = save_daily_close_records_safe(
                                    employee_daily_close_latest_close
                                )
                                if employee_daily_close_saved:
                                    employee_daily_close_snapshot[
                                        "saved_record"
                                    ] = employee_daily_close_record
                                    employee_daily_close_snapshot[
                                        "status"
                                    ] = close_report_status(
                                        employee_daily_close_record
                                    )
                                    employee_daily_close_snapshot[
                                        "record_error"
                                    ] = ""
                                    st.session_state[
                                        "employee_daily_close_snapshot"
                                    ] = employee_daily_close_snapshot
                                    st.session_state[
                                        "employee_daily_close_flash"
                                    ] = "关店备注已安全保存。"
                                    st.rerun()
                                else:
                                    st.error(
                                        employee_daily_close_save_error
                                        or "关店备注暂时无法保存，请稍后重试。"
                                    )

        st.divider()
        st.markdown(t("### 💵 我的提成与工资", "### 💵 My Commission & Wage"))
        st.caption(t(
            "这里只显示你自己的结算数据；自定义日期会用 30 天月化营业额判断档位，但提成按实际期间营业额发放。",
            "Only your own payroll data is shown here. Custom range uses 30-day annualized sales for tiering, while payout uses actual selected-period sales."
        ))

        emp_commission_mode = st.radio(
            t("选择结算方式", "Settlement Mode"),
            [t("按整月结算", "Monthly"), t("自定义日期范围", "Custom Date Range")],
            horizontal=True,
            key="employee_commission_mode",
        )
        if emp_commission_mode == t("按整月结算", "Monthly"):
            emp_commission_month = st.date_input(t("选择结算月份", "Select Month"), value=datetime.now().date().replace(day=1), key="employee_commission_month")
            emp_commission_start = emp_commission_month.replace(day=1)
            if emp_commission_start.month == 12:
                emp_next_month = emp_commission_start.replace(year=emp_commission_start.year + 1, month=1, day=1)
            else:
                emp_next_month = emp_commission_start.replace(month=emp_commission_start.month + 1, day=1)
            emp_commission_end = emp_next_month - timedelta(days=1)
            emp_tier_basis = None
        else:
            emp_c1, emp_c2 = st.columns(2)
            emp_commission_start = emp_c1.date_input(t("开始日期", "Start Date"), value=datetime.now().date().replace(day=1), key="employee_commission_custom_start")
            emp_commission_end = emp_c2.date_input(t("结束日期", "End Date"), value=datetime.now().date(), key="employee_commission_custom_end")
            if emp_commission_start > emp_commission_end:
                emp_commission_start, emp_commission_end = emp_commission_end, emp_commission_start
            emp_tier_basis = None

        emp_commission_result = compute_monthly_commission(
            sales_df=df_sales,
            attendance_df=df_attendance,
            staff_purchase_df=df_staff_purchase,
            stock_df=df_stock,
            start_date=emp_commission_start,
            end_date=emp_commission_end,
            manager_cashiers=DEFAULT_MANAGER_CASHIERS,
            tier_basis_gross=emp_tier_basis,
        )
        if emp_commission_mode == t("自定义日期范围", "Custom Date Range"):
            emp_tier_basis = _commission_annualized_gross(
                emp_commission_result["summary"]["月总营业额"],
                emp_commission_start,
                emp_commission_end,
            )
            emp_commission_result = compute_monthly_commission(
                sales_df=df_sales,
                attendance_df=df_attendance,
                staff_purchase_df=df_staff_purchase,
                stock_df=df_stock,
                start_date=emp_commission_start,
                end_date=emp_commission_end,
                manager_cashiers=DEFAULT_MANAGER_CASHIERS,
                tier_basis_gross=emp_tier_basis,
            )

        emp_commission_view = get_employee_commission_view(emp_commission_result, st.session_state.current_user)
        emp_safe_summary = emp_commission_view["summary"]
        emp_row = emp_commission_view["employee"]
        st.info(t(
            f"当前结算区间：**{emp_commission_start.strftime('%Y-%m-%d')} 至 {emp_commission_end.strftime('%Y-%m-%d')}**",
            f"Settlement period: **{emp_commission_start.strftime('%Y-%m-%d')} to {emp_commission_end.strftime('%Y-%m-%d')}**"
        ))

        if emp_row.empty:
            st.info(t("该区间暂无你的工资或提成数据。", "No wage or commission data for you in this period."))
        else:
            emp_one = emp_row.iloc[0]
            ec1, ec2, ec3, ec4 = st.columns(4)
            ec1.metric(t("我的销售额", "My Sales"), f"${float(emp_one['个人销售额']):,.2f}")
            ec2.metric(t("我的 Commission", "My Commission"), f"${float(emp_one['Commission']):,.2f}", delta=f"{emp_safe_summary['当前档位比例'] * 100:.1f}% tier", delta_color="off")
            ec3.metric(t("我的基础工资", "My Base Wage"), f"${float(emp_one['基础工资']):,.2f}")
            ec4.metric(t("最终应发", "Final Pay"), f"${float(emp_one['最终应发']):,.2f}")

            emp_display = emp_row.copy()
            emp_display["销售贡献占比"] = emp_display["销售贡献占比"] * 100
            st.dataframe(
                emp_display.style.format({
                    "工作时长": "{:.2f}",
                    "基础工资": "${:.2f}",
                    "个人销售额": "${:.2f}",
                    "销售贡献占比": "{:.1f}%",
                    "Commission": "${:.2f}",
                    "内购扣款": "${:.2f}",
                    "最终应发": "${:.2f}",
                }),
                use_container_width=True,
                hide_index=True,
            )
