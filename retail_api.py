from dataclasses import dataclass
import re
import time

import httpx


ACCOUNT_DOMAIN = "taka-retail-pos.streamlit.app"


class RetailError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Config:
    url: str
    publishable_key: str

    def __post_init__(self):
        if not re.fullmatch(r"https://[a-z0-9]{20}\.supabase\.co", self.url):
            raise ValueError("请使用 Supabase 项目的 HTTPS Project URL。")
        if not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", self.publishable_key):
            raise ValueError("请使用以 sb_publishable_ 开头的 Publishable key。")


class RetailApi:
    def __init__(self, config: Config, transport: httpx.BaseTransport | None = None):
        self.client = httpx.Client(
            base_url=config.url,
            headers={"apikey": config.publishable_key},
            timeout=12,
            transport=transport,
        )
        self.session = None
        self.expires_at = 0.0

    def request(self, method, path, *, authenticated=False, params=None, data=None):
        headers = {}
        if authenticated:
            if not self.session:
                raise RetailError("sign_in_required")
            if self.expires_at <= time.time() + 30:
                self.update_session(self.request(
                    "POST", "/auth/v1/token",
                    params={"grant_type": "refresh_token"},
                    data={"refresh_token": self.session["refresh_token"]},
                ))
            headers["Authorization"] = f"Bearer {self.session['access_token']}"
        try:
            response = self.client.request(method, path, headers=headers, params=params, json=data)
        except httpx.RequestError as exc:
            raise RetailError("network") from exc
        try:
            payload = response.json() if response.content else None
        except ValueError as exc:
            raise RetailError("invalid_response") from exc
        if response.is_error:
            error = payload if isinstance(payload, dict) else {}
            raise RetailError(
                str(error.get("error_code") or error.get("code") or response.status_code),
                str(error.get("message") or error.get("msg") or ""),
            )
        return payload

    def update_session(self, data):
        if not data or not data.get("access_token") or not data.get("refresh_token"):
            raise RetailError("invalid_response")
        self.session = data
        self.expires_at = time.time() + int(data.get("expires_in", 3600))

    def login_names(self):
        return self.request("POST", "/rest/v1/rpc/taka_pos_login_names", data={})

    def sign_in(self, username, password):
        self.update_session(self.request(
            "POST", "/auth/v1/token", params={"grant_type": "password"},
            data={"email": f"{username}@{ACCOUNT_DOMAIN}", "password": password},
        ))

    def create_staff_account(self, username, display_name, password, systems):
        return self.request("POST", "/functions/v1/taka-manage-staff", authenticated=True, data={
            "username": username, "display_name": display_name, "password": password, "systems": systems,
        })

    def logout(self):
        try:
            self.request("POST", "/auth/v1/logout", authenticated=True, params={"scope": "local"})
        finally:
            self.session = None
            self.client.close()

    def rpc(self, name, args, *, params=None):
        return self.request("POST", f"/rest/v1/rpc/{name}", authenticated=True, data=args, params=params)

    def staff(self):
        rows = self.rpc("taka_pos_current_staff", {})
        if not rows:
            raise RetailError("staff_access_required")
        return rows[0]

    def admin_catalog(self, system):
        products = []
        for offset in range(0, 100_000, 200):
            page = self.rpc("taka_pos_admin_inventory", {"p_system": system}, params={"limit": 200, "offset": offset})
            products.extend(page)
            if len(page) < 200:
                return products
        raise RetailError("catalog_limit")

    def catalog(self, system):
        products = []
        for offset in range(0, 100_000, 200):
            page = self.request("GET", "/rest/v1/taka_pos_products", authenticated=True, params={
                "select": "sku,name,color,list_price_cents,cabinet,display,storage",
                "system": f"eq.{system}", "order": "sort_order,sku", "limit": 200, "offset": offset,
            })
            products.extend(page)
            if len(page) < 200:
                return products
        raise RetailError("catalog_limit")

    def orders(self, *, system=None, sale_date=None, request_id=None):
        params = {
            "select": "request_id,system,sale_date,lines,total_cents,created_at",
            "order": "created_at.desc", "limit": 100,
        }
        if system:
            params["system"] = f"eq.{system}"
        if sale_date:
            params["sale_date"] = f"eq.{sale_date.isoformat()}"
        if request_id:
            params["request_id"] = f"eq.{request_id}"
        return self.request("GET", "/rest/v1/taka_pos_orders", authenticated=True, params=params)

    def checkout(self, request):
        rows = self.rpc("taka_pos_checkout", request)
        if not rows or not rows[0].get("request_id"):
            raise RetailError("invalid_response")
        return rows[0]

    def shifts(self):
        return self.request("GET", "/rest/v1/taka_pos_shifts", authenticated=True, params={
            "select": "work_date,shift_start,shift_end,system,minutes",
            "order": "created_at.desc", "limit": 100,
        })
