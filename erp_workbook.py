"""Server-side workbook compatibility for the existing ERP screens."""

import copy
import json
import re
from contextlib import contextmanager

import urllib3
from gspread.exceptions import WorksheetNotFound
from gspread.utils import numericise_all


PRODUCTION_URL = "https://ndgtbilrvliaxlnejqqz.supabase.co"
CELL_RANGE = re.compile(r"([A-Z]+)([1-9][0-9]*)(?::([A-Z]+)([1-9][0-9]*))?")
HTTP = urllib3.PoolManager()


class WorkbookUnavailable(RuntimeError):
    pass


class WriteConflict(RuntimeError):
    def __init__(self):
        super().__init__("数据刚被其他操作更新。本次未写入，请刷新后重试。")


class SupabaseApi:
    def __init__(self, url, secret):
        if url.rstrip("/") != PRODUCTION_URL or not secret.startswith("sb_secret_"):
            raise WorkbookUnavailable("Supabase 正式项目或服务端密钥配置不正确。")
        self.url = PRODUCTION_URL
        self.headers = {"apikey": secret, "Content-Type": "application/json"}

    def _rpc(self, name, values):
        try:
            response = HTTP.request("POST", f"{self.url}/rest/v1/rpc/{name}",
                                    json=values, headers=self.headers, redirect=False, retries=False,
                                    timeout=urllib3.Timeout(connect=4, read=12))
            data = json.loads(response.data)
        except (ValueError, urllib3.exceptions.HTTPError, OSError) as error:
            raise WorkbookUnavailable("数据库未确认操作结果。若在保存，请先核对流水和库存，不要重复提交。") from error
        if response.status == 409 and isinstance(data, dict) and data.get("message") == "TAKA_ERP_CONFLICT":
            raise WriteConflict()
        if response.status != 200:
            raise WorkbookUnavailable("数据库操作未确认。请检查正式连接，保存后先核对记录再重试。")
        return data

    def read(self, names):
        result = self._rpc("taka_erp_read", {"p_names": list(names)})
        if not isinstance(result, dict):
            raise WorkbookUnavailable("数据库返回了无法识别的数据。")
        return result

    def commit(self, expected, changed):
        if self._rpc("taka_erp_commit", {"p_expected": expected, "p_changed": changed}) is not True:
            raise WorkbookUnavailable("数据库未确认保存结果，请先核对记录。")


class Workbook:
    def __init__(self, api):
        self.api = api
        self._sheets = {}
        self._changed = None
        self._observed = None

    def prefetch(self, names, refresh=False):
        names = sorted({name for name in names if refresh or name not in self._sheets})
        if names:
            if self._changed is not None and refresh:
                raise RuntimeError("Cannot refresh a workbook during a write.")
            result = self.api.read(names)
            for name in names:
                self._sheets[name] = result.get(name, {"revision": 0, "rows": None})
        if self._observed is not None:
            for name in names:
                self._observed[name] = self._sheets[name]["revision"]

    def _rows(self, name):
        self.prefetch([name])
        if self._observed is not None:
            self._observed[name] = self._sheets[name]["revision"]
        if self._changed is not None and name in self._changed:
            return self._changed[name]
        return self._sheets[name]["rows"]

    def worksheet(self, title):
        if self._rows(title) is None:
            raise WorksheetNotFound(title)
        return Worksheet(self, title)

    def add_worksheet(self, title, rows, cols):
        # The first write creates the sheet alongside its contents.
        self._rows(title)
        return Worksheet(self, title)

    @contextmanager
    def atomic(self):
        if self._changed is not None:
            yield
            return
        self._changed = {}
        self._observed = {}
        try:
            yield
            if self._changed:
                self.api.commit(self._observed, self._changed)
                for name, rows in self._changed.items():
                    self._sheets[name] = {"revision": self._observed[name] + 1, "rows": rows}
        finally:
            self._changed = None
            self._observed = None

    def _write(self, name, rows):
        with self.atomic():
            self._rows(name)
            self._changed[name] = rows

    def values_batch_update(self, body):
        with self.atomic():
            for change in body["data"]:
                title, separator, cells = change["range"].rpartition("!")
                if not separator or not title.startswith("'") or not title.endswith("'"):
                    raise ValueError("Expected a quoted sheet title in the range.")
                name = title[1:-1].replace("''", "'")
                Worksheet(self, name).update(change["values"], cells, body.get("valueInputOption", "RAW"))


def _column_index(letters):
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


def _bounds(range_name):
    match = CELL_RANGE.fullmatch(range_name)
    if match is None:
        raise ValueError("Unsupported workbook range.")
    left, top, right, bottom = match.groups()
    return int(top) - 1, _column_index(left), int(bottom or top), _column_index(right or left) + 1


def _value_rows(values, input_option="RAW"):
    return [[cell[1:] if input_option == "USER_ENTERED" and isinstance(cell, str) and cell.startswith("'")
             else "" if cell is None else str(cell) for cell in row] for row in values]


def _trim(rows):
    for row in rows:
        while row and row[-1] == "":
            row.pop()
    while rows and not rows[-1]:
        rows.pop()
    return rows


class Worksheet:
    def __init__(self, workbook, title):
        self.workbook = workbook
        self.title = title

    @property
    def row_count(self):
        return max(1000, len(self.workbook._rows(self.title) or []) + 100)

    @property
    def col_count(self):
        return max(20, max((len(row) for row in (self.workbook._rows(self.title) or [])), default=0) + 5)

    def resize(self, rows=None, cols=None):
        pass

    def get_all_values(self):
        return copy.deepcopy(self.workbook._rows(self.title) or [])

    def row_values(self, index):
        rows = self.workbook._rows(self.title) or []
        return list(rows[index - 1]) if 0 < index <= len(rows) else []

    def get_all_records(self):
        rows = self.get_all_values()
        if not rows:
            return []
        header = rows[0]
        if len(set(header)) != len(header):
            raise ValueError("Duplicate headers in the source workbook.")
        return [dict(zip(header, numericise_all(row + [""] * max(0, len(header) - len(row))))) for row in rows[1:]]

    def replace(self, rows):
        self.workbook._write(self.title, _trim(_value_rows(rows)))

    def update(self, values, range_name, value_input_option="RAW"):
        top, left, _, _ = _bounds(range_name)
        rows = self.get_all_values()
        for offset, change in enumerate(_value_rows(values, value_input_option)):
            index = top + offset
            while len(rows) <= index:
                rows.append([])
            row = rows[index]
            row.extend([""] * max(0, left + len(change) - len(row)))
            row[left:left + len(change)] = change
        self.workbook._write(self.title, _trim(rows))

    def append_rows(self, rows, value_input_option="RAW"):
        self.workbook._write(self.title, self.get_all_values() + _value_rows(rows, value_input_option))

    def batch_update(self, data, value_input_option="RAW"):
        with self.workbook.atomic():
            for change in data:
                self.update(change["values"], change["range"], value_input_option)

    def batch_clear(self, ranges):
        rows = self.get_all_values()
        for cell_range in ranges:
            top, left, bottom, right = _bounds(cell_range)
            for row in rows[top:bottom]:
                for column in range(left, min(right, len(row))):
                    row[column] = ""
        self.workbook._write(self.title, _trim(rows))
