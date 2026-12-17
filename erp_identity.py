"""Verify the full-ERP administrator against the existing Retail account."""

import json
import re

import urllib3

from erp_workbook import HTTP, PRODUCTION_URL


OWNER = "taka-owner"
SYSTEMS = {"titanium", "silk", "titanium_new", "ceramic"}


class ManagerIdentity:
    def __init__(self, publishable_key):
        if not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", publishable_key):
            raise ValueError("缺少正式账号验证设置。")
        self.publishable_key = publishable_key

    def _post(self, path, body, token=None):
        headers = {"apikey": self.publishable_key}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            response = HTTP.request("POST", PRODUCTION_URL + path, json=body, headers=headers,
                                    retries=False, redirect=False,
                                    timeout=urllib3.Timeout(connect=4, read=12))
            return json.loads(response.data) if response.status == 200 else None
        except (ValueError, urllib3.exceptions.HTTPError, OSError):
            return None

    def verify(self, username, password):
        if username != OWNER or not password:
            return False
        login = self._post("/auth/v1/token?grant_type=password", {
            "email": f"{OWNER}@taka-retail-pos.streamlit.app", "password": password,
        })
        if not isinstance(login, dict) or not login.get("access_token") or not login.get("user", {}).get("id"):
            return False
        token = login["access_token"]
        uid = login["user"]["id"]
        staff = self._post("/rest/v1/rpc/taka_pos_current_staff", {}, token)
        if not isinstance(staff, list) or len(staff) != 1 or not SYSTEMS.issubset(staff[0].get("systems") or []):
            return False
        admins = self._post("/rest/v1/rpc/taka_pos_admin_login_names", {"p_system": "titanium"}, token)
        return isinstance(admins, list) and any(
            row.get("user_id") == uid and row.get("username") == OWNER for row in admins
        )
