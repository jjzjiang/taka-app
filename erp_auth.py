import hashlib
import hmac
import re
import secrets

from gspread.utils import numericise


PIN_FORMAT = re.compile(r"scrypt\$([0-9a-f]{32})\$([0-9a-f]{64})")


def _derive(pin, salt):
    return hashlib.scrypt(pin.encode("utf-8"), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


def hash_pin(pin):
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${_derive(pin, salt).hex()}"


def pin_matches(pin, stored):
    match = PIN_FORMAT.fullmatch(stored)
    if not match or len(pin) > 256:
        return False
    return hmac.compare_digest(_derive(pin, bytes.fromhex(match[1])), bytes.fromhex(match[2]))


def protect_staff_rows(rows, legacy=False):
    if not rows or "登录密码" not in rows[0]:
        return rows
    column = rows[0].index("登录密码")
    protected = [list(rows[0])]
    for original in rows[1:]:
        row = list(original)
        if len(row) > column:
            value = str(numericise(row[column]) if legacy else row[column]).strip()
            if value in ("0", "nan", ""):
                row[column] = ""
            elif legacy or not PIN_FORMAT.fullmatch(value):
                row[column] = hash_pin(value)
        protected.append(row)
    return protected
