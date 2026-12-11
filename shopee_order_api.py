#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
shopee_order_api.py — โปรแกรม API สั่งซื้อสินค้า Shopee.co.th (ซื้อผ่าน API เท่านั้น)
====================================================================================
ไฟล์ standalone — ไม่แตะไฟล์เดิม ใช้ session เดียวกับโปรไฟล์ browser ใน `user-data/`
(ถ้าเคย login จาก shopee_flash_bot*.py แล้ว ไม่ต้อง login ซ้ำ)

หลักการทำงาน (Hybrid In-Browser, รายละเอียดเต็มดูใน REPORT.md):
  1. browser จริง (Chrome) + session ที่ login → ผ่าน risk control ของ Shopee
  2. อ่านสินค้า/สต็อก: ดัก response ของ `GET /api/v4/pdp/get_pc` ที่หน้าเว็บเรียกเอง
     (หน้าเว็บเรียกเองใน ~3 วิ พร้อม header anti-fraud ครบ) + replay in-page fetch
     โดยใช้ AF headers ที่ดักมาได้ (ยืนยันจากการทดสอบ: reuse ได้)
  3. เลือก variant + จำนวน แล้วกด Buy Now → /cart → "สั่งสินค้า" → /checkout
     (ขั้นตอน UI เหล่านี้จำเป็นเพื่อให้หน้าเว็บสร้างข้อมูล checkout/get + ค่า anti-fraud)
  4. interceptor ดัก `POST /api/v4/checkout/get` ทั้ง request (body: _cft, device_info,
     checkout_session_id + AF headers) และ response (shoporders, ราคา, shipping_orders)
  5. **สั่งซื้อด้วย API เท่านั้น**: ประกอบ body จากข้อมูลที่ถูกดักไว้ + AF headers
     แล้วยิงตรง ๆ `POST /api/v4/checkout/place_order` — ไม่คลิกปุ่ม Place Order
  6. ผลลัพธ์ = order_id จาก response ของ API

ข้อค้นพบจากการทดสอบจริง (สำคัญ):
  - in-page fetch ธรรมดา (ไม่มี AF headers) → 403 risk control เสมอ
  - AF headers (af-ac-enc-dat, af-ac-enc-sz-token, x-sap-ri, x-sap-sec, x-sz-sdk-version)
    เป็นค่าระดับ session → **reuse ได้ข้าม request/ข้าม endpoint** (test: 200)
  - ต้องใช้ `page.wait_for_timeout()` (ห้าม `time.sleep()` ใน loop หลัก)
    ไม่งั้น sync API ไม่ dispatch event → ดัก response ไม่ทัน

วิธีใช้ CLI:
  python3 shopee_order_api.py login                  # login หนึ่งครั้ง (บันทึก profile)
  python3 shopee_order_api.py status <URL>           # ดูข้อมูลสินค้า/สต็อก/ราคา (API)
  python3 shopee_order_api.py buy <URL> [flags]      # สั่งซื้อสินค้า (API เท่านั้น)

Flags ของ buy:
  --qty N              จำนวน (default 1)
  --model <model_id>   variant ที่ซื้อ (0/ไม่ใส่ = auto ถ้ามี variant เดียว)
  --model-name <ชื่อ>  เลือก variant ตามชื่อ (เช่น "สีดำ")
  --address <id>       ยืนยัน ID ที่อยู่ที่เลือกใน checkout
  --timeout <วิ>       รอสต็อกนานสุด (default 0 = ซื้อทันทีถ้ามีสต็อก)
  --poll <ms>          interval poll สต็อก (default 1000)
  --max-price <บาท>   เพดานราคารวม (ถ้าเกิน → ยกเลิก ไม่สั่งซื้อ)
  --dry-run            ตรวจ checkout โดยไม่ส่งคำสั่งซื้อ (อาจเปลี่ยนตะกร้า)
  --prepare-checkout   เปิดหน้า checkout ค้างไว้ให้ยืนยันบน Shopee ด้วยตัวเอง
  --dump               dump JSON (pdp_dump.json + checkout_dump.json) สำหรับ debug
  --load-media         โหลดรูป/วิดีโอตามปกติ (ค่าเริ่มต้นบล็อกเพื่อให้หน้าเร็วขึ้น)
  --headless           รันแบบไม่แสดงหน้าต่าง

ใช้แบบ import (library):
  from shopee_order_api import ShopeeOrderAPI

  api = ShopeeOrderAPI()
  api.start()
  product = api.get_product(shop_id=46638011, item_id=28923399272)   # API อ่านสินค้า
  result  = api.order("https://shopee.co.th/product/46638011/28923399272", qty=1)
  # result = {"success": bool, "method": "api"|"dry-run"|None, "order_id": ..., "price": ...}
  api.close()
"""

import argparse
import json
import os
import random
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlparse

from playwright.sync_api import Error as BrowserError, sync_playwright as start_browser

try:
    from patchright.sync_api import sync_playwright, Error as PlaywrightError
    ENGINE = "patchright"
except ImportError:
    from playwright.sync_api import sync_playwright, Error as PlaywrightError
    ENGINE = "playwright"

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
BASE = "https://shopee.co.th"
USER_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user-data")
TH = timezone(timedelta(hours=7))
PRICE_DIVISOR = 100000  # ราคา raw เป็น scaled integer ≈ 1e5 ต่อ 1 บาท

# AF headers — ค่าระดับ session reuse ได้ (ยืนยันจากการทดสอบ)
AF_KEYS = ("af-ac-enc-dat", "af-ac-enc-sz-token", "x-sap-ri", "x-sap-sec", "x-sz-sdk-version")

# รูปสินค้า (CDN ของ Shopee), วิดีโอ, ฟอนต์ — บล็อกเพื่อเร่งการโหลดหน้า (เหมือน bot4)
MEDIA_URL_RE = re.compile(
    r"^https?://[^/]*\.img\.susercontent\.com/"
    r"|^https?://[^/]*\.vod\.susercontent\.com/"
    r"|^https?://cf\.shopee\.co\.th/file/"
    r"|\.(?:png|jpe?g|gif|webp|avif|svg|ico|mp4|webm|m3u8|woff2?|ttf|otf)(?:[?#]|$)",
    re.IGNORECASE,
)

BUY_NOW_TEXTS = [
    "ซื้อสินค้า", "ซื้อเลย", "ซื้อทันที", "ซื้อตอนนี้",
    "ซื้อพร้อมโค้ด", "ซื้อพร้อมส่วนลด",
    "Buy Now", "Buy now", "Buy with Voucher",
]
ADD_TO_CART_TEXTS = ["เพิ่มไปยังรถเข็น", "เพิ่มลงรถเข็น", "Add To Cart", "Add to Cart", "Add to cart"]
EXCLUDE_CART_TEXTS = ["รถเข็น", "ตะกร้า", "Cart", "cart"]
CART_CHECKOUT_TEXTS = ["สั่งสินค้า", "ชำระเงิน", "Check Out", "Checkout"]
SUCCESS_MARKERS = ["/payment", "/order/", "payment-method", "checkout-success",
                   "order-detail", "promptpay", "qr"]


def log(msg, level="INFO"):
    ts = datetime.now(TH).strftime("%H:%M:%S.%f")[:-3]
    print(f"[{ts}] [{level:<5}] {msg}", flush=True)


def beep(n=3):
    for _ in range(n):
        print("\a", end="", flush=True)
        time.sleep(0.12)


# --------------------------------------------------------------------------- #
# In-page JS snippets
# --------------------------------------------------------------------------- #
# arg.headers = AF headers ที่ดักได้จาก request ของหน้าเว็บ (reuse) — ถ้าไม่มียัง 403
PDP_FETCH_JS = r"""
async (arg) => {
  const { shopId, itemId, headers } = arg;
  try {
    const h = Object.assign({ 'Accept': 'application/json' }, headers || {});
    const r = await fetch(`/api/v4/pdp/get_pc?shop_id=${shopId}&item_id=${itemId}`,
      { headers: h, credentials: 'include' });
    const t = await r.text();
    let d = null; try { d = JSON.parse(t); } catch (e) {}
    return { ok: r.ok, status: r.status, data: d, raw: t.slice(0, 300000) };
  } catch (e) { return { ok: false, status: 0, data: null, raw: String(e) }; }
}
"""

ADDRESS_LIST_JS = r"""
async (arg) => {
  try {
    const h = Object.assign({ 'Accept': 'application/json' }, (arg && arg.headers) || {});
    const r = await fetch('/api/v4/account/address/get_user_address_list',
      { headers: h, credentials: 'include' });
    const t = await r.text();
    let d = null; try { d = JSON.parse(t); } catch (e) {}
    return { status: r.status, data: d, raw: t.slice(0, 20000) };
  } catch (e) { return { status: 0, data: null, raw: String(e) }; }
}
"""

# ประกอบ body place_order จากข้อมูลที่ถูกดักไว้ (resp ของ checkout/get + req ที่มี anti-fraud)
# + AF headers ที่ดักได้ แล้วยิง POST /api/v4/checkout/place_order
PLACE_ORDER_JS = r"""
async (arg) => {
  const { capturedResp, capturedReq, dryRun, headers } = arg;
  let submitted = false;
  try {
    const resp = (capturedResp && typeof capturedResp === 'object') ? capturedResp : {};
    const req  = (capturedReq  && typeof capturedReq  === 'object') ? capturedReq  : {};
    if (!Array.isArray(resp.shoporders) || resp.shoporders.length !== 1 ||
        !Array.isArray(resp.shipping_orders) || !resp.shipping_orders.length) {
      return { ok: false, submitted };
    }
    const body = { ...resp };
    if (req._cft) body._cft = req._cft;
    if (req.checkout_session_id) body.checkout_session_id = req.checkout_session_id;
    if (req.device_info) body.device_info = req.device_info;
    body.promotion_data = resp.promotion_data || req.promotion_data || {};
    body.selected_payment_channel_data =
        resp.selected_payment_channel_data || req.selected_payment_channel_data || {};
    const payload = JSON.stringify(body);
    if (dryRun) {
      return { dryRun: true, submitted: false };
    }
    const h = Object.assign(
      { 'Content-Type': 'application/json', 'Accept': 'application/json' }, headers || {});
    submitted = true;
    const r = await fetch('/api/v4/checkout/place_order', {
      method: 'POST', credentials: 'include', headers: h, body: payload
    });
    const t = await r.text();
    let d = null; try { d = JSON.parse(t); } catch (e) {}
    return { ok: r.ok, status: r.status, data: d, submitted };
  } catch (e) { return { ok: false, status: 0, data: null, submitted }; }
}
"""

FIND_BUTTON_JS = r"""
(arg) => {
  const { texts, anchorTexts, excludeTexts, matchMode, pick, clickDirect } = arg;
  const norm = (s) => (s || '').normalize('NFKC').replace(/\s+/g, ' ').trim();
  const want = (texts || []).map(norm);
  const anchorsNorm = (anchorTexts || []).map(norm);
  const exclNorm = (excludeTexts || []).map(norm);

  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  const usable = (el) => !el.disabled && el.getAttribute('aria-disabled') !== 'true';
  const isExcluded = (t) => exclNorm.some((ex) => t.includes(ex));
  const isMatch = (t) => {
    if (!t || isExcluded(t)) return false;
    if (matchMode === 'prefix') {
      return want.some((x) =>
        t === x || t.startsWith(x + ' ') || t.startsWith(x + '฿') || t.startsWith(x + '(')
      );
    }
    return want.includes(t);
  };
  const isOrangeRed = (val) => {
    const m = (val || '').match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
    if (!m) return false;
    const [r, g, b] = [+m[1], +m[2], +m[3]];
    const a = m[4] === undefined ? 1 : parseFloat(m[4]);
    return a > 0.1 && r >= 190 && g <= 105 && b <= 75;
  };
  const isSelected = (el) => {
    if (el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-checked') === 'true') return true;
    const cs = getComputedStyle(el);
    return isOrangeRed(cs.borderTopColor) || isOrangeRed(cs.borderColor) || isOrangeRed(cs.color);
  };

  const all = Array.from(document.querySelectorAll('button, a, [role="button"]'));
  const matches = all.filter((el) => isMatch(norm(el.innerText)) && vis(el) && usable(el));
  if (!matches.length) return null;

  let target = null, how = '';
  if (anchorsNorm.length) {
    const anchors = all.filter((el) =>
      anchorsNorm.some((a) => norm(el.innerText).includes(a)) && vis(el)
    );
    for (const m of matches) {
      let p = m.parentElement;
      for (let d = 0; p && d < 5; d++, p = p.parentElement) {
        if (anchors.some((a) => a !== m && p.contains(a))) { target = m; how = 'anchor'; break; }
      }
      if (target) break;
    }
  }
  if (!target) {
    const top = (el) => el.getBoundingClientRect().top + window.scrollY;
    target = (pick === 'last') ? matches[matches.length - 1]
                               : matches.slice().sort((a, b) => top(a) - top(b))[0];
    how = pick === 'last' ? 'last' : 'top';
  }
  target.scrollIntoView({ block: 'center', behavior: 'instant' });
  if (clickDirect) target.click();
  const r = target.getBoundingClientRect();
  const cs = getComputedStyle(target);
  return {
    text: norm(target.innerText),
    how,
    count: matches.length,
    selected: isSelected(target),
    borderColor: cs.borderTopColor,
    color: cs.color,
    x: r.left + r.width / 2,
    y: r.top + r.height / 2,
  };
}
"""

PAGE_TEXT_JS = r"""() => (document.body ? document.body.innerText : '').normalize('NFKC').replace(/\s+/g, ' ')"""


# --------------------------------------------------------------------------- #
# Parsers / helpers
# --------------------------------------------------------------------------- #
def parse_item_id(url):
    """parse URL สินค้า → (shop_id, item_id, model_id|None)"""
    u = unquote(url or "")
    m = (re.search(r"/product/(\d+)/(\d+)", u)
         or re.search(r"-i\.(\d+)\.(\d+)", u))
    model = None
    mm = (re.search(r"[?&]models?=(\d+)", u)
          or re.search(r'"display_model_id"\s*:\s*(\d+)', u))
    if mm:
        model = mm.group(1)
    if m:
        return m.group(1), m.group(2), model
    return None, None, model


def get_item(data):
    if not isinstance(data, dict):
        return {}
    return data.get("data", {}).get("item", {}) or {}


def get_models(item):
    out = []
    for m in (item.get("models") or []):
        if isinstance(m, dict):
            out.append({
                "model_id": m.get("model_id", m.get("modelid")),
                "name": m.get("name") or m.get("display_name") or "",
                "price": m.get("price"),
                "has_stock": bool(m.get("has_stock")),
                "stock": m.get("stock"),
            })
    return out


def in_stock(item, model_id=None):
    if item.get("has_model_with_available_shopee_stock"):
        if model_id and str(model_id) != "0":
            return any(str(m["model_id"]) == str(model_id) and m["has_stock"]
                       for m in get_models(item))
        return True
    sd = item.get("stock_display") or ""
    return ("สินค้าหมด" not in sd) and bool(item.get("stock"))


def flash_info(item):
    for key in ("flash_sale", "flash_sale_preview", "flash_deal"):
        node = item.get(key)
        if isinstance(node, dict) and node:
            return {
                "present": True,
                "starts_at": node.get("start_time") or node.get("starts_at"),
                "ends_at": node.get("end_time") or node.get("ends_at"),
                "price": node.get("price"), "stock": node.get("stock"),
                "promotion_id": node.get("promotion_id"), "source": key,
            }
    return {"present": False}


def fmt_price(raw):
    if isinstance(raw, (int, float)) and raw > 0:
        return f"{raw / PRICE_DIVISOR:,.0f} ฿ (raw={raw})"
    return str(raw)


def pick_address_id(addr_data):
    try:
        addrs = (addr_data or {}).get("addresses") or []
        for a in addrs:
            if a.get("is_default") or a.get("is_main"):
                return a.get("address_id")
        if addrs:
            return addrs[0].get("address_id")
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- #
# ShopeeOrderAPI
# --------------------------------------------------------------------------- #
class ShopeeOrderAPI:
    """API สั่งซื้อสินค้า Shopee — ซื้อผ่าน place_order API เท่านั้น (ไม่มี UI fallback)

    NOTE: ทุก loop/wait ที่ต้องดัก event จาก browser ต้องใช้
    `self.page.wait_for_timeout()` เท่านั้น ห้ามใช้ `time.sleep()`
    (sync API จะไม่ dispatch event ระหว่าง sleep → ดัก response ไม่ทัน)"""

    def __init__(self, headless=False, block_media=True, user_data_dir=None, prepare_checkout=False):
        self.headless = headless
        self.block_media = block_media
        self.prepare_checkout = prepare_checkout
        self.user_data_dir = user_data_dir or USER_DATA_DIR
        self.pw = None
        self.ctx = None
        self.page = None
        self.page_loaded_at = 0.0
        self.captured = {
            "pdp": None,
            "pdp_ts": 0.0,
            "pdp_req_headers": None,
            "checkout_get": None,
            "checkout_get_req": None,
            "checkout_get_ts": 0.0,
            "checkout_get_req_headers": None,
            # AF headers ชุดใหญ่สุดที่ดักได้ (reuse ได้ — ระดับ session)
            "af_headers": None,
        }

    # ---------------- lifecycle ---------------- #
    def start(self):
        os.makedirs(self.user_data_dir, exist_ok=True)
        self.pw = (start_browser if self.prepare_checkout else sync_playwright)().start()

        if self.prepare_checkout:
            launch_kwargs = dict(headless=False, no_viewport=True)
        elif ENGINE == "patchright":
            log("Engine: patchright (stealth mode)", "OK")
            launch_kwargs = dict(headless=self.headless, no_viewport=True)
        else:
            log("Engine: playwright (แนะนำติดตั้ง patchright เพื่อลดการโดนบล็อก)", "WARN")
            launch_kwargs = dict(
                headless=self.headless,
                no_viewport=True,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )

        try:
            self.ctx = self.pw.chromium.launch_persistent_context(
                self.user_data_dir, channel="chrome", **launch_kwargs)
            log("เปิด Google Chrome จริง (channel='chrome')", "OK")
        except Exception as e:
            log(f"เปิด Chrome จริงไม่ได้ ({e}) → ใช้ Chromium แทน", "WARN")
            self.ctx = self.pw.chromium.launch_persistent_context(
                self.user_data_dir, **launch_kwargs)

        self.page = self.ctx.new_page() if self.prepare_checkout or not self.ctx.pages else self.ctx.pages[0]
        self.page.set_default_timeout(30000)
        handler = self._on_browser_response if self.prepare_checkout else self._on_response
        self.page.on("response", handler)
        if self.block_media and not self.prepare_checkout:
            # ไม่โหลดรูป/วิดีโอ/ฟอนต์ → หน้าสินค้า/ตะกร้า/checkout วาดปุ่มเร็วขึ้น
            self.ctx.route(MEDIA_URL_RE, lambda route: route.abort())
            log("ไม่โหลดรูป/วิดีโอ/ฟอนต์ (เร่งการโหลดหน้า)", "OK")
        return self

    def close(self):
        try:
            if self.ctx:
                self.ctx.close()
            if self.pw:
                self.pw.stop()
        except Exception:
            pass

    def _on_browser_response(self, response):
        url = urlparse(response.url)
        if not response.ok or url.scheme != "https" or url.netloc != urlparse(BASE).netloc:
            return
        if url.path not in ("/api/v4/pdp/get_pc", "/api/v4/checkout/get"):
            return
        try:
            data = response.json()
            if url.path == "/api/v4/pdp/get_pc" and get_item(data):
                self.captured.update(pdp=data, pdp_ts=time.time())
            elif url.path == "/api/v4/checkout/get" and isinstance(data, dict):
                self.captured.update(checkout_get=data, checkout_get_ts=time.time())
        except (BrowserError, ValueError, AttributeError):
            pass

    def _capture_af_headers(self, req):
        """เก็บ AF headers ชุดใหญ่สุดที่เจอ (ค่าระดับ session — reuse ได้)"""
        try:
            h = req.headers or {}
            af = {k: h[k] for k in AF_KEYS if k in h}
            if not af:
                return
            best = self.captured.get("af_headers") or {}
            if len(af) > len(best):
                self.captured["af_headers"] = af
                log(f"ได้ AF headers {len(af)}/{len(AF_KEYS)} keys (reuse สำหรับยิง API)", "OK")
        except Exception:
            pass

    def _on_response(self, resp):
        """ดัก PDP และ checkout/get ระดับ network — เทียบ path ตรงตัวเหมือน bot4"""
        try:
            path = urlparse(resp.url).path
            if path.startswith("/api/v4/"):
                self._capture_af_headers(resp.request)
            if path == "/api/v4/pdp/get_pc":
                try:
                    h = resp.request.headers or {}
                    af = {k: h[k] for k in AF_KEYS if k in h}
                    if af:
                        self.captured["pdp_req_headers"] = af
                except Exception:
                    pass
                try:
                    j = resp.json()
                    if isinstance(j, dict) and get_item(j):
                        self.captured["pdp"] = j
                        self.captured["pdp_ts"] = time.time()
                except Exception:
                    pass
            elif path == "/api/v4/checkout/get":
                try:
                    h = resp.request.headers or {}
                    af = {k: h[k] for k in AF_KEYS if k in h}
                    if af:
                        self.captured["checkout_get_req_headers"] = af
                except Exception:
                    pass
                post_data = resp.request.post_data
                if post_data:
                    try:
                        self.captured["checkout_get_req"] = json.loads(post_data)
                    except Exception:
                        pass
                try:
                    self.captured["checkout_get"] = resp.json()
                    self.captured["checkout_get_ts"] = time.time()
                except Exception:
                    pass
        except Exception:
            pass

    def _wait(self, ms):
        """wait ที่ไม่ block event dispatch (ใช้แทน time.sleep ใน loop หลัก)"""
        try:
            self.page.wait_for_timeout(int(ms))
        except Exception:
            time.sleep(ms / 1000.0)

    def _human_sleep(self, low=0.25, high=0.5):
        self._wait(int(random.uniform(low, high) * 1000))

    # ---------------- auth ---------------- #
    def is_logged_in(self):
        try:
            names = {c["name"] for c in self.ctx.cookies()}
            return bool(names & {"SPC_EC", "SPC_U", "SPC_ST", "shp_session_id", "shp_ws_id"})
        except Exception:
            return False

    def login(self, timeout_s=600):
        log("เปิดหน้า Shopee — กรุณา login ในหน้าต่าง browser", "STEP")
        self.page.goto(BASE + "/", wait_until="domcontentloaded")
        log(f"รอ login สำเร็จ (ตรวจ session cookie) สูงสุด {timeout_s} วิ", "STEP")
        deadline = time.time() + timeout_s
        ok = False
        while time.time() < deadline:
            if self.is_logged_in():
                log("login สำเร็จ (พบ session cookie)", "OK")
                ok = True
                break
            self._wait(2000)
        if not ok:
            log("ยังไม่พบ session cookie — login ต่อใน browser", "WARN")
        log("กด Enter เมื่อเสร็จ (profile ถูกบันทึกถาวร)", "STEP")
        try:
            input()
        except EOFError:
            self._wait(5000)
        log("บันทึก profile แล้ว", "OK")
        return ok

    # ---------------- product API ---------------- #
    def _wait_pdp_capture(self, wait_s):
        """รอดัก response PDP ที่หน้าเว็บเรียกเอง (พร้อม AF headers) สูงสุด wait_s วิ"""
        deadline = time.time() + wait_s
        while time.time() < deadline:
            if self.captured["pdp"] is not None:
                return self.captured["pdp"]
            self._wait(100)
        return self.captured["pdp"]

    def open_pdp(self, shop_id, item_id, url=None, wait_capture_s=8.0):
        """เปิดหน้าสินค้า + รอดัก PDP response (หน้าเว็บเรียก get_pc เองใน ~3 วิ พร้อม AF headers)"""
        self.captured["pdp"] = None
        self.captured["pdp_ts"] = 0.0
        url = url or f"{BASE}/product/{shop_id}/{item_id}"
        log(f"เปิดหน้าสินค้า: {url}", "STEP")
        self.page.goto(url, wait_until="domcontentloaded")
        self.page_loaded_at = time.time()
        data = self._wait_pdp_capture(wait_capture_s)
        if data is None and not self.prepare_checkout:
            log(f"ไม่ทันดัก PDP response ภายใน {wait_capture_s:.0f}s (จะ replay API ต่อ)", "WARN")
        return data

    def reload_pdp(self):
        self.captured["pdp"] = None
        self.captured["pdp_ts"] = 0.0
        log("รีโหลดหน้าสินค้า ...", "INFO")
        self.page.reload(wait_until="domcontentloaded")
        self.page_loaded_at = time.time()

    def resolve_url(self, url):
        """resolve URL (รองรับ short link) → (shop_id, item_id, model_id|None, final_url)"""
        shop_id, item_id, model = parse_item_id(url)
        if shop_id and item_id:
            return shop_id, item_id, model, url
        log("URL ไม่ตรงรูปแบบ — เปิดเพื่อ resolve short link ...", "STEP")
        self.page.goto(url, wait_until="domcontentloaded")
        deadline = time.time() + 10.0
        while time.time() < deadline:
            shop_id, item_id, model = parse_item_id(self.page.url)
            if shop_id and item_id:
                break
            self._wait(300)
        if not (shop_id and item_id):
            return None, None, None, self.page.url
        return shop_id, item_id, model, self.page.url

    def fetch_pdp_data(self, shop_id, item_id, tries=2):
        """in-page fetch API ข้อมูลสินค้า โดยใช้ AF headers ที่ดักได้ (reuse)
        → dict data หรือ None"""
        self._ensure_shopee_origin(shop_id, item_id)
        headers = dict(self.captured.get("af_headers") or {})
        last = None
        for i in range(tries):
            try:
                res = self.page.evaluate(
                    PDP_FETCH_JS,
                    {"shopId": shop_id, "itemId": item_id, "headers": headers})
            except Exception as e:
                log(f"in-page fetch PDP ยกเลิก: {e}", "WARN")
                break
            last = res
            if res.get("ok") and isinstance(res.get("data"), dict) and get_item(res["data"]):
                return res["data"]
            log(f"replay PDP api status={res.get('status')} (try {i + 1}/{tries}, "
                f"af_hdrs={len(headers)})", "WARN")
            if not headers:
                break  # ไม่มี AF headers ให้ retry ต่อไม่ได้
            self._wait(400)
        if self.captured["pdp"] is not None:
            return self.captured["pdp"]
        return None

    def fetch_pdp_item(self, shop_id, item_id, tries=2):
        """in-page fetch → dict ของ item (หรือ {})"""
        data = self.fetch_pdp_data(shop_id, item_id, tries=tries)
        return get_item(data) if data else {}

    def get_product(self, shop_id, item_id, tries=2):
        """API อ่านข้อมูลสินค้า → dict item (public API สำหรับ import)"""
        return self.fetch_pdp_item(shop_id, item_id, tries=tries)

    def list_addresses(self):
        """API รายการที่อยู่จัดส่ง (in-page fetch + AF headers) → list dict (หรือ [])"""
        self._ensure_shopee_origin()
        headers = dict(self.captured.get("af_headers") or {})
        try:
            res = self.page.evaluate(ADDRESS_LIST_JS, {"headers": headers})
        except Exception as e:
            log(f"fetch address list ไม่สำเร็จ: {e}", "ERR")
            return []
        if res.get("status") != 200:
            log(f"address list api status={res.get('status')} (af_hdrs={len(headers)})", "WARN")
        data = res.get("data") or {}
        addrs = data.get("addresses") or []
        log(f"พบ {len(addrs)} ที่อยู่จัดส่ง (api status={res.get('status')})", "INFO")
        return addrs

    def _ensure_shopee_origin(self, shop_id=None, item_id=None):
        """in-page fetch ต้องรันบนหน้า shopee.co.th (CORS) — ถ้ายังไม่เปิดหน้าไว้ ให้เปิดก่อน"""
        try:
            host = urlparse(self.page.url).netloc
        except Exception:
            host = ""
        if host.endswith("shopee.co.th"):
            return
        url = f"{BASE}/product/{shop_id}/{item_id}" if (shop_id and item_id) else BASE + "/"
        log(f"ยังไม่ได้เปิดหน้า shopee.co.th → เปิด {url} ก่อน in-page fetch", "STEP")
        self.page.goto(url, wait_until="domcontentloaded")
        self.page_loaded_at = time.time()

    def poll_until_in_stock(self, shop_id, item_id, model_id, poll_ms, timeout_s, dump=False):
        """poll API (AF headers replay) จนกว่าจะมีสต็อก (reload ทุก 3 รอบที่ API ไม่ตอบ)
        → (ok, item)"""
        log(f"จับตาสต็อกทุก {poll_ms}ms — timeout {timeout_s}วิ", "WAIT")
        start_ts = time.time()
        last_state, last_log, empty_streak = None, 0.0, 0
        while True:
            if time.time() - start_ts > timeout_s:
                log(f"timeout {timeout_s}วิ — ยังไม่มีสต็อก", "ERR")
                return False, None
            data = self.fetch_pdp_data(shop_id, item_id, tries=1)
            item = get_item(data) if data else {}
            if not item:
                empty_streak += 1
                if empty_streak >= 3:
                    empty_streak = 0
                    log("PDP ไม่ตอบ 3 รอบ → รีโหลดหน้าสินค้า (จะได้ AF headers ใหม่)", "WARN")
                    self.reload_pdp()
                    self._wait(2500)  # หน้าเว็บเรียก get_pc เองหลังรีโหลด (~3 วิ)
                    data = self.captured.get("pdp")
                    item = get_item(data) if data else {}
                else:
                    self._wait(1200)
                    continue
            empty_streak = 0
            stock = in_stock(item, model_id)
            state = (stock, item.get("stock_display"))
            if state != last_state:
                last_state = state
                self._log_state(item)
                fs = flash_info(item)
                if fs.get("present") and fs.get("starts_at"):
                    t = datetime.fromtimestamp(fs["starts_at"], TH)
                    log(f"FLASH SALE: เริ่ม {t:%Y-%m-%d %H:%M:%S} "
                        f"ราคา={fmt_price(fs.get('price'))}", "FLASH")
                if dump and data:
                    self._dump("pdp_dump.json", data)
            if stock:
                return True, item
            if time.time() - last_log > 10:
                last_log = time.time()
                log(f"ยังไม่พร้อม... (elapsed {int(time.time() - start_ts)}วิ)", "WAIT")
            self._wait(min(poll_ms, 1000))

    def _log_state(self, item):
        models = get_models(item)
        log("สถานะ: " + " | ".join(
            f"{m['model_id']}:{'✔' if m['has_stock'] else '✘'}({m['stock']})"
            for m in models[:6]) + f"  display={item.get('stock_display')!r}", "STATE")

    def _dump(self, name, obj):
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name),
                      "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=1)
            log(f"dump → {name}", "INFO")
        except Exception as e:
            log(f"dump {name} ไม่ได้: {e}", "WARN")

    # ---------------- checkout / order API ---------------- #
    def wait_checkout_get(self, after_ts=0.0, timeout_ms=20000):
        """รอ response ของ POST /api/v4/checkout/get (หลัง after_ts) → {"resp":..,"req":..}"""
        log(f"รอหน้าเว็บรัน checkout/get (ดัก network) ... สูงสุด {timeout_ms}ms", "API")
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            resp = self.captured.get("checkout_get")
            req = self.captured.get("checkout_get_req")
            if isinstance(resp, dict) and self.captured.get("checkout_get_ts", 0.0) >= after_ts:
                fields = (resp.get("shoporders"), resp.get("shipping_orders"), resp.get("checkout_price_data"))
                has_fields = all(value is not None for value in fields) if self.prepare_checkout else any(
                    value is not None for value in fields)
                if has_fields:
                    log("ได้ response checkout/get แล้ว", "OK")
                    return {"resp": resp, "req": req or {}}
            self._wait(100)
        log("timeout รอ checkout/get", "WARN")
        return None

    def api_place_order(self, captured, address_id=None, dry_run=False):
        """คืน (ok, res) โดย dry-run ตรวจการเตรียมข้อมูลโดยไม่ส่งคำสั่งซื้อ"""
        selected_address = self.checkout_address_id(captured)
        if selected_address is None or (address_id is not None and str(address_id) != selected_address):
            return False, {"order_state": "not_submitted"}
        # AF headers: ใช้จาก request checkout/get ของหน้าเว็บ (สดที่สุด) ถ้าไม่มีใช้ชุดใหญ่สุด
        headers = dict(self.captured.get("checkout_get_req_headers")
                       or self.captured.get("af_headers") or {})
        log("เตรียมข้อมูลสำหรับ dry-run" if dry_run else "กำลังส่งคำสั่งซื้อ", "API")
        try:
            res = self.page.evaluate(PLACE_ORDER_JS, {
                "capturedResp": captured.get("resp"),
                "capturedReq": captured.get("req"),
                "dryRun": dry_run,
                "headers": headers,
            })
        except PlaywrightError:
            res = None
        res = res if isinstance(res, dict) else {}
        if dry_run:
            return res.get("dryRun") is True and res.get("submitted") is False, res

        data = res.get("data")
        nested_data = data.get("data") if isinstance(data, dict) else None
        has_error = self._api_has_error(data) or self._api_has_error(nested_data)
        status = res.get("status")
        order_id = self.extract_order_id(data)
        if res.get("submitted") is False:
            state = "not_submitted"
        elif res.get("ok") is True and status in (200, 201) and order_id and not has_error:
            state = "confirmed"
        elif (has_error and not order_id and isinstance(status, int)
              and (200 <= status < 300 or 400 <= status < 500) and status != 408):
            state = "rejected"
        else:
            state = "unknown"
        log(f"place_order HTTP={status} order_state={state}", "OK" if state == "confirmed" else "ERR")
        return state == "confirmed", {**res, "order_state": state}

    @staticmethod
    def _api_has_error(data):
        return isinstance(data, dict) and (
            data.get("success") is False
            or any(data.get(key) not in (None, 0, "0", "") for key in ("error", "error_code"))
        )

    @staticmethod
    def extract_order_id(data):
        if not isinstance(data, dict):
            return ""
        for section in (data, data.get("data"), data.get("payment")):
            value = section.get("order_id") if isinstance(section, dict) else None
            if type(value) is int and value > 0:
                return str(value)
            if isinstance(value, str) and re.fullmatch(r"[0-9]*[1-9][0-9]*", value.strip()):
                return value.strip()
        return ""

    def checkout_total_baht(self, captured):
        """อ่านยอดชำระ (บาท) จาก checkout/get โดยใช้ Decimal ในการเทียบราคา"""
        resp = (captured or {}).get("resp")
        cpd = resp.get("checkout_price_data") if isinstance(resp, dict) else None
        raw = cpd.get("total_payable") if isinstance(cpd, dict) else None
        if type(raw) not in (int, float):
            return None
        amount = Decimal(str(raw))
        return amount / PRICE_DIVISOR if amount.is_finite() and amount >= 0 else None

    def checkout_address_id(self, captured):
        """คืน ID ที่อยู่เดียวกันในทุกรายการจัดส่งของ checkout"""
        resp = (captured or {}).get("resp")
        shipping = resp.get("shipping_orders") if isinstance(resp, dict) else None
        if not isinstance(shipping, list) or not shipping:
            return None
        ids = set()
        for shipment in shipping:
            address = shipment.get("buyer_address_data") if isinstance(shipment, dict) else None
            value = address.get("addressid", address.get("address_id")) if isinstance(address, dict) else None
            address_id = str(value).lstrip("0")
            if not address_id.isascii() or not address_id.isdecimal():
                return None
            ids.add(address_id)
        return ids.pop() if len(ids) == 1 else None

    def verify_checkout_data(self, captured, shop_id, item_id, model_id, qty=1):
        """ยืนยันว่ามีร้านและรายการเดียว โดยสินค้า รุ่น และจำนวนตรงตามที่ขอ"""
        resp = (captured or {}).get("resp")
        if not isinstance(resp, dict) or self._api_has_error(resp):
            return False
        shoporders = resp.get("shoporders")
        if not isinstance(shoporders, list) or len(shoporders) != 1 or not isinstance(shoporders[0], dict):
            return False
        shoporder = shoporders[0]
        items = shoporder.get("items")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            return False
        item = items[0]
        shop = shoporder.get("shop")
        shop = shop if isinstance(shop, dict) else {}
        checkout_shop = shoporder.get("shopid", shoporder.get("shop_id", shop.get("shopid", shop.get("shop_id"))))
        item_shop = item.get("shopid", item.get("shop_id"))
        if checkout_shop is None:
            checkout_shop = item_shop
        return (str(checkout_shop) == str(shop_id)
                and (item_shop is None or str(item_shop) == str(shop_id))
                and str(item.get("itemid", item.get("item_id"))) == str(item_id)
                and str(item.get("modelid", item.get("model_id"))) == str(model_id)
                and str(item.get("quantity", item.get("amount"))) == str(qty))

    # ---------------- UI actions (เตรียมข้อมูลให้ API เท่านั้น) ---------------- #
    def _click_found(self, texts, anchor_texts=None, pick="top", label="",
                     exclude_texts=None, match_mode="exact"):
        try:
            found = self.page.evaluate(FIND_BUTTON_JS, {
                "texts": texts,
                "anchorTexts": anchor_texts or [],
                "excludeTexts": exclude_texts or [],
                "matchMode": match_mode,
                "pick": pick,
            })
        except Exception as e:
            log(f"หาปุ่ม {label} ไม่ได้: {e}", "WARN")
            return False
        if not found:
            return False
        try:
            x = found["x"] + random.uniform(-4, 4)
            y = found["y"] + random.uniform(-2, 2)
            self.page.mouse.move(x, y, steps=random.randint(6, 12))
            self.page.wait_for_timeout(random.randint(60, 140))
            self.page.mouse.click(x, y)
        except Exception as e:
            log(f"คลิกปุ่ม {label} ไม่สำเร็จ: {e}", "WARN")
            return False
        log(f"กดแล้ว: '{found['text']}' (เลือกแบบ {found['how']}, "
            f"ปุ่มที่ตรง {found['count']} ปุ่ม)", "OK")
        return True

    def select_model_ui(self, model_name):
        """เลือก variant ตามชื่อ (เรียกเฉพาะเมื่อมีหลาย variant และต้องเลือก)"""
        if not model_name:
            return True
        name = re.sub(r"\s+", " ", model_name).strip()
        arg = {"texts": [name], "anchorTexts": [], "excludeTexts": [],
               "matchMode": "exact", "pick": "top"}
        for attempt in range(1, 4):
            try:
                found = self.page.evaluate(FIND_BUTTON_JS, arg)
            except Exception as e:
                log(f"หาปุ่ม variant '{name}' ไม่ได้: {e}", "ERR")
                return False
            if not found:
                log(f"ไม่พบปุ่ม variant '{name}' ที่กดได้", "ERR")
                return False
            if found.get("selected"):
                log(f"variant '{name}' ถูกเลือกอยู่แล้ว — พร้อมกดซื้อ", "OK")
                return True
            if attempt <= 2:
                x = found["x"] + random.uniform(-4, 4)
                y = found["y"] + random.uniform(-2, 2)
                self.page.mouse.move(x, y, steps=random.randint(6, 10))
                self.page.wait_for_timeout(random.randint(50, 120))
                self.page.mouse.click(x, y)
                log(f"คลิกเลือก variant '{name}' (รอบที่ {attempt})", "UI")
            else:
                self.page.evaluate(FIND_BUTTON_JS, {**arg, "clickDirect": True})
                log(f"คลิกเลือก variant '{name}' แบบ direct (รอบสุดท้าย)", "UI")
            # เช็กว่าเลือกติดแล้วทุก 25ms (สูงสุด 350ms) — เร็วกว่าการ sleep เต็ม (เหมือน bot4)
            vt = time.time()
            while time.time() - vt < 0.35:
                self._wait(25)
                try:
                    check = self.page.evaluate(FIND_BUTTON_JS, arg)
                except Exception:
                    check = None
                if check and check.get("selected"):
                    log(f"ยืนยันเลือก variant '{name}' สำเร็จ!", "OK")
                    self._human_sleep(0.2, 0.4)
                    return True
            log(f"variant '{name}' ยังไม่ขึ้นสถานะถูกเลือก — ลองใหม่", "WARN")
        log(f"เลือก variant '{name}' ไม่สำเร็จหลังลอง 3 รอบ", "ERR")
        return False

    def set_quantity_ui(self, qty):
        if qty == 1:
            return True
        for sel in ('input[name="quantity"]', 'input[type="number"]'):
            try:
                inp = self.page.locator(sel).first
                if inp.count() and inp.is_visible():
                    inp.fill(str(qty))
                    inp.press("Tab")
                    if inp.input_value() == str(qty):
                        return True
            except PlaywrightError:
                continue
        return False

    def click_buy_now_fast(self, deadline_s=15.0):
        """กด Buy Now — ลองซ้ำทุก 100ms, รีโหลด 1 ครั้งถ้าปุ่มยังไม่ขึ้นนานเกิน 1.5s (เหมือน bot4)"""
        log("กด Buy Now ทันทีที่ปุ่มกดได้ ...", "FIRE")
        start = time.time()
        reloaded = False
        while time.time() - start < deadline_s:
            if self._click_found(
                BUY_NOW_TEXTS,
                anchor_texts=ADD_TO_CART_TEXTS,
                pick="top",
                label="Buy Now",
                exclude_texts=EXCLUDE_CART_TEXTS,
                match_mode="prefix",
            ):
                return True
            elapsed = time.time() - start
            if not reloaded and elapsed > 1.5 and (time.time() - self.page_loaded_at) > 3.0:
                log("ปุ่ม Buy Now ยังไม่พร้อม → รีโหลดหน้าสินค้า 1 ครั้ง", "WARN")
                self.reload_pdp()
                reloaded = True
                self._wait(1500)
            self._wait(100)
        log(f"กด Buy Now ไม่ได้ภายใน {deadline_s}s", "ERR")
        return False

    def wait_checkout(self, timeout_ms=30000):
        """หลังกด Buy Now → /cart → กด 'สั่งสินค้า' ทันทีที่ปุ่มขึ้น (fast, ไม่รอ count)
        → รอย้ายไปหน้า checkout"""
        deadline = time.time() + timeout_ms / 1000
        cart_clicked = False
        last_click = 0.0
        while time.time() < deadline:
            path = urlparse(self.page.url).path

            if "/verify/" in path:
                log(f"โดน Shopee Risk Control บล็อก! url={self.page.url}", "ERR")
                return False

            if any(m in path for m in ("checkout", "buy-now")):
                log(f"ถึงหน้า checkout ({path})", "OK")
                return True

            if "/cart" in path:
                if not cart_clicked:
                    if self._click_found(
                        CART_CHECKOUT_TEXTS,
                        pick="last",
                        label="Cart Checkout",
                        exclude_texts=EXCLUDE_CART_TEXTS,
                        match_mode="prefix",
                    ):
                        cart_clicked = True
                        last_click = time.time()
                        self._wait(300)
                        continue
                elif time.time() - last_click > 0.8:
                    # กดไปแล้วแต่หน้ายังไม่ไป → ลองกดซ้ำ (ถ้าปุ่มยังอยู่)
                    self._click_found(
                        CART_CHECKOUT_TEXTS,
                        pick="last",
                        label="Cart Checkout (ซ้ำ)",
                        exclude_texts=EXCLUDE_CART_TEXTS,
                        match_mode="prefix",
                    )
                    last_click = time.time()
                self._wait(50)
                continue
            self._wait(20)
        log(f"timeout รอหน้า checkout ({timeout_ms}ms)", "ERR")
        return False

    def checkout_cart_row(self, cart_page, shop_id, item_id, model_name, qty):
        """เลือกสินค้าที่มีอยู่ในตะกร้า คืน False เมื่อยืนยันว่าไม่มีสินค้านี้"""
        cart_url = rf"^{re.escape(BASE)}/cart(?:[/?#]|$)"
        cart_page.wait_for_url(re.compile(cart_url), wait_until="domcontentloaded", timeout=12000)
        footer = cart_page.get_by_role("button", name=re.compile(r"^สั่งสินค้า(?:\s*\(\d+\))?$"))
        empty = cart_page.get_by_text(re.compile(r"(?:รถเข็น|ตะกร้า).*(?:ว่าง|ไม่มีสินค้า)|Your shopping cart is empty", re.I))
        footer.or_(empty).first.wait_for(state="visible", timeout=10000)
        links = cart_page.locator(f'a[href*="/product/{shop_id}/{item_id}"], a[href*="-i.{shop_id}.{item_id}"]')
        links = links.filter(has_text=re.compile(r"\S"))
        anchors = [link for link in links.all()
                   if parse_item_id(link.get_attribute("href"))[:2] == (shop_id, item_id)]
        if not anchors:
            return False

        rows = [link.locator('xpath=ancestor::*[.//input[@type="number" or @type="text"]'
                             ' and .//input[@type="checkbox"]][1]')
                for link in anchors]
        if model_name:
            rows = [row for row in rows if row.count() == 1 and row.evaluate("""(node, model) => {
                const clean = (text) => text.normalize('NFKC').replace(/\\s+/g, ' ').trim()
                    .replace(/^ตัวเลือกสินค้า\\s*:\\s*/, '');
                const expected = clean(model);
                const labels = node.innerText.split('\\n');
                for (const button of node.querySelectorAll('button, [role=button]')) {
                    labels.push(button.innerText, button.getAttribute('aria-label'), button.getAttribute('title'));
                }
                return labels.some((label) => label && clean(label) === expected);
            }""", model_name)]
        if len(rows) != 1 or rows[0].count() != 1:
            raise ValueError("พบสินค้าในตะกร้า แต่ยืนยันรุ่นที่จะใช้ไม่ได้")

        row = rows[0]
        selected = row.locator('input[type="checkbox"]')
        quantity = row.locator('input[type="number"], input[type="text"]')
        if selected.count() != 1 or quantity.count() != 1:
            raise ValueError("ยืนยันช่องจำนวนหรือช่องเลือกรายการในตะกร้าไม่ได้")
        current_qty = quantity.input_value()
        if not re.fullmatch(r"[0-9]+", current_qty):
            raise ValueError("อ่านจำนวนของสินค้าในตะกร้าไม่ได้")
        summary = re.compile(r"รวม\s*\((\d+)\s*สินค้า\)")
        current = summary.search(cart_page.locator("body").inner_text())
        if not current or int(current[1]) != int(selected.is_checked()):
            raise ValueError("มีสินค้าอื่นถูกเลือกในตะกร้า กรุณาตรวจรายการก่อน")
        if current_qty != str(qty):
            def cart_update(response):
                return response.url.split("?", 1)[0] == BASE + "/api/v4/cart/update"

            with cart_page.expect_response(cart_update, timeout=8000) as update:
                quantity.fill(str(qty))
                quantity.press("Tab")
            response = update.value
            if not response.ok:
                raise ValueError("ปรับจำนวนในตะกร้าไม่ได้")
            updated = response.json()
            if not isinstance(updated, dict) or self._api_has_error(updated) or quantity.input_value() != str(qty):
                raise ValueError("ปรับจำนวนในตะกร้าไม่ได้")
        if not selected.is_checked():
            if not selected.is_enabled():
                raise ValueError("Shopee ยังไม่เปิดให้เลือกรายการนี้")
            selected.evaluate("input => (input.labels[0] || input).click()", timeout=4000)
        cart_page.get_by_text(re.compile(r"^รวม\s*\(1\s*สินค้า\)")).first.wait_for(timeout=5000)
        log(f"ใช้สินค้าจากตะกร้าเดิม จำนวน {qty} ชิ้น", "OK")
        return True

    def open_browser_checkout(self, from_cart=False):
        """เปิด checkout ด้วยปุ่มบนหน้าสินค้าและหน้าตะกร้า แล้วหยุด"""
        origin = re.escape(BASE)
        cart = re.compile(rf"^{origin}/cart(?:[/?#]|$)")
        checkout = re.compile(rf"^{origin}/(?:checkout|buy-now)(?:[/?#]|$)")
        try:
            if not from_cart:
                buy = re.compile(r"^(?:" + "|".join(map(re.escape, BUY_NOW_TEXTS)) + r")$", re.I)
                self.page.get_by_role("button", name=buy).click(timeout=15000)
                self.page.wait_for_url(re.compile(f"{cart.pattern}|{checkout.pattern}"),
                                       wait_until="domcontentloaded", timeout=20000)
            if cart.match(self.page.url):
                label = re.compile(r"^(?:" + "|".join(map(re.escape, CART_CHECKOUT_TEXTS))
                                   + r")(?:\s*\(\d+\))?$", re.I)
                self.page.get_by_role("button", name=label).click(timeout=15000)
                self.page.wait_for_url(checkout, wait_until="domcontentloaded", timeout=20000)
            return bool(checkout.match(self.page.url))
        except BrowserError:
            return False

    def detect_success(self, timeout_ms=30000):
        """ตรวจหน้าเว็บว่ายืนยัน order แล้วหรือยัง (ใช้เสริมผลจาก API) → dict"""
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            url = self.page.url
            for marker in SUCCESS_MARKERS:
                if marker in url:
                    return {"success": True, "url": url,
                            "order_id": self._extract_order_id_from_page()}
            self._wait(300)
        return {"success": False, "url": self.page.url, "order_id": ""}

    def _extract_order_id_from_page(self):
        try:
            txt = self.page.evaluate("() => document.body ? document.body.innerText : ''")
            m = re.search(r"(\d{15,})", txt)
            return m.group(1) if m else ""
        except Exception:
            return ""

    # ---------------- main: สั่งซื้อ (API เท่านั้น) ---------------- #
    def order(self, url, qty=1, model_id="0", model_name="", poll_ms=1000,
              timeout_s=0, dry_run=False, address_id=None,
              max_price=0.0, dump=False):
        """สั่งซื้อสินค้าผ่าน place_order API — คืน dict:
        {"success": bool, "method": "api"|"dry-run"|"browser-checkout"|None, "order_id": str,
         "order_state": str, "price": float|None, "error": str|None, "url": str}"""
        started = time.monotonic()
        result = {"success": False, "method": None, "order_id": "",
                  "order_state": "not_submitted", "price": None, "error": None, "url": url}
        if self.prepare_checkout and dry_run:
            result["error"] = "เลือก --prepare-checkout หรือ --dry-run อย่างใดอย่างหนึ่ง"
            return result
        if self.prepare_checkout and not str(url).startswith(BASE + "/"):
            result["error"] = "กรุณาใช้ลิงก์สินค้าจาก shopee.co.th"
            return result
        if type(qty) is not int or qty < 1:
            result["error"] = "จำนวนต้องเป็นจำนวนเต็มตั้งแต่ 1 ขึ้นไป"
            return result
        try:
            price_limit = Decimal(str(max_price))
        except InvalidOperation:
            price_limit = Decimal("NaN")
        if not price_limit.is_finite() or price_limit < 0:
            result["error"] = "เพดานราคาต้องเป็นตัวเลขตั้งแต่ 0 ขึ้นไป (0 = ไม่กำหนดเพดาน)"
            return result

        # 1) resolve URL (รองรับ short link)
        shop_id, item_id, url_model, final_url = self.resolve_url(url)
        if not (shop_id and item_id):
            result["error"] = f"parse URL ไม่ได้ (final_url={final_url})"
            log(result["error"], "ERR")
            return result
        result["url"] = final_url
        log(f"เป้าหมาย: shop_id={shop_id} item_id={item_id}", "STEP")

        if not self.is_logged_in():
            result["error"] = "ยังไม่ login — รัน 'login' ก่อน"
            log(result["error"], "ERR")
            return result

        cart_page = None
        if self.prepare_checkout:
            cart_page = self.ctx.new_page()
            cart_page.set_default_timeout(6000)
            cart_page.goto(BASE + "/cart", wait_until="commit", timeout=10000)

        # 2) เปิดหน้าสินค้า + อ่านข้อมูล
        #    ลำดับ: ดัก request ของหน้าเว็บ (มี AF headers ครบ) → replay in-page fetch
        #    → รีโหลดแล้วดักซ้ำ → replay ซ้ำ
        data = self.open_pdp(shop_id, item_id, final_url)
        item = get_item(data) if data else {}
        if not item and not self.prepare_checkout:
            log("ไม่ได้ข้อมูลจากการดัก network → replay in-page fetch (AF headers)", "WARN")
            item = self.fetch_pdp_item(shop_id, item_id, tries=3)
        if not item and not self.prepare_checkout:
            log("ยังไม่มีข้อมูล → รีโหลดหน้าแล้วดัก request ของหน้าเว็บอีกครั้ง", "WARN")
            self.reload_pdp()
            data = self._wait_pdp_capture(10.0)
            item = get_item(data) if data else {}
            if not item:
                item = self.fetch_pdp_item(shop_id, item_id, tries=3)
        if not item:
            result["error"] = "ดึงข้อมูลสินค้าไม่ได้ (API ไม่ตอบ — อาจโดน risk control)"
            log(result["error"], "ERR")
            return result

        title = item.get("title") or item.get("name") or ""
        log(f"สินค้า: {title[:100]}", "INFO")
        if item.get("price"):
            log(f"ราคาปัจจุบัน: {fmt_price(item.get('price'))}", "INFO")
        fs = flash_info(item)
        if fs.get("present") and fs.get("starts_at"):
            fs_dt = datetime.fromtimestamp(fs["starts_at"], TH)
            log(f"ตรวจพบ Flash Sale ({fs.get('source')}): เริ่ม {fs_dt:%Y-%m-%d %H:%M:%S} "
                f"ราคา={fmt_price(fs.get('price'))}", "FLASH")
        if dump and data:
            self._dump("pdp_dump.json", data)

        # 3) ระบุ ID ของรุ่นก่อนเช็กสต็อกและตรวจ checkout
        model_id = str(model_id) if model_id not in ("0", 0, "", None) else (url_model or "")
        models = get_models(item)
        if models:
            log("variants: " + ", ".join(
                f"{m['model_id']}={m['name']!r} ({'มี' if m['has_stock'] else 'หมด'})"
                for m in models[:12]), "INFO")
        cart_model_name = ""
        if models or model_id or model_name:
            requested_name = " ".join(unicodedata.normalize("NFKC", model_name).split())
            matches = [model for model in models
                       if (not model_id or str(model["model_id"]) == model_id)
                       and (not requested_name or " ".join(unicodedata.normalize("NFKC", model["name"]).split())
                            == requested_name)]
            if len(matches) != 1 or matches[0]["model_id"] is None or (len(models) > 1 and not matches[0]["name"]):
                result["error"] = "ระบุรุ่นสินค้าไม่ได้ กรุณาตรวจ --model และ --model-name ให้ตรงกัน"
                log(result["error"], "ERR")
                return result
            model_id = str(matches[0]["model_id"])
            cart_model_name = matches[0]["name"]
            model_name = cart_model_name if len(models) > 1 else ""
        else:
            model_id = "0"

        # 4) ตรวจสต็อกของรุ่นที่เลือกก่อนเปิด checkout
        was_in_stock = bool(in_stock(item, model_id))
        if self.prepare_checkout and not was_in_stock:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                self._wait(min(max(poll_ms, 1000), (deadline - time.monotonic()) * 1000))
                if time.monotonic() >= deadline:
                    break
                self.reload_pdp()
                item = get_item(self._wait_pdp_capture(min(8, max(0, deadline - time.monotonic()))))
                if not item or in_stock(item, model_id):
                    break
            if not item or not in_stock(item, model_id):
                result["error"] = "ยังยืนยันสต็อกของรุ่นที่เลือกไม่ได้"
                return result
            was_in_stock = True
        if not was_in_stock:
            self._log_state(item)
            if timeout_s <= 0:
                result["error"] = "สินค้าไม่มีสต็อก (และไม่ได้ตั้ง --timeout)"
                log(result["error"], "ERR")
                return result
            ok, item = self.poll_until_in_stock(
                shop_id, item_id, model_id, poll_ms, timeout_s, dump)
            if not ok:
                result["error"] = "ไม่มีสต็อก (หรือ timeout)"
                return result
            # สต็อกเข้า → รีโหลดหน้าเพื่อเอาสถานะปุ่มซื้อใหม่ (หน้าเก่าอาจโชว์สินค้าหมดอยู่)
            log("รีโหลดหน้าสินค้าเพื่อเอาสถานะปุ่มซื้อใหม่ ...", "FIRE")
            self.reload_pdp()
            self._wait(3500)  # หน้าใหม่เรียก get_pc เอง (~3 วิ) + ได้ AF headers ใหม่
            fresh = self.fetch_pdp_item(shop_id, item_id, tries=2)
            if fresh:
                item = fresh

        log("มีสต็อกแล้ว กำลังเปิด checkout" if self.prepare_checkout else "★ มีสต็อก! เริ่มสั่งซื้อ ★", "FIRE")
        beep()

        # 5) เตรียมยิง: ล้างข้อมูล checkout เก่า, เลือก variant (ถ้ามีหลาย variant), จำนวน
        self.captured["checkout_get"] = None
        self.captured["checkout_get_ts"] = 0.0
        self.captured["checkout_get_req"] = None

        from_cart = False
        if cart_page is not None:
            try:
                from_cart = self.checkout_cart_row(cart_page, shop_id, item_id, cart_model_name, qty)
            except (ValueError, BrowserError) as exc:
                result["error"] = str(exc) if isinstance(exc, ValueError) else "ตรวจหรือปรับรายการเดิมในตะกร้าไม่ได้"
                log(result["error"], "FAIL")
                if isinstance(exc, BrowserError):
                    log(str(exc).splitlines()[0], "WARN")
                cart_page.close()
                return result
            if from_cart:
                self.page.close()
                self.page = cart_page
                self.page.on("response", self._on_browser_response)
            else:
                cart_page.close()
        if not from_cart:
            if model_name and not self.select_model_ui(model_name):
                result["error"] = "เลือก variant ไม่ได้ — ไม่สั่งซื้อ"
                log(result["error"], "FAIL")
                return result
            if not self.set_quantity_ui(qty):
                result["error"] = "ตั้งจำนวนสินค้าไม่ได้"
                log(result["error"], "FAIL")
                return result
            if not self.prepare_checkout:
                self._human_sleep(0.25, 0.45)

        # 6) Buy Now → /cart → /checkout
        buy_ts = time.time()
        reached_checkout = (self.open_browser_checkout(from_cart=from_cart) if self.prepare_checkout
                            else self.click_buy_now_fast() and self.wait_checkout())
        if not reached_checkout:
            result["error"] = "ไม่ถึงหน้า checkout — ไม่สั่งซื้อ"
            log(result["error"], "FAIL")
            return result
        if self.prepare_checkout:
            log(f"ถึงหน้า checkout ใน {time.monotonic() - started:.2f} วินาที", "OK")

        # 7) รอข้อมูล checkout/get (anti-fraud + ราคา + AF headers) — หน้าเว็บรันเอง
        captured = self.wait_checkout_get(after_ts=buy_ts, timeout_ms=20000)
        if captured and dump:
            self._dump("checkout_dump.json", captured)
        if not captured:
            result["error"] = "ดัก checkout/get ไม่ได้ — ไม่มีข้อมูลสำหรับยิง API"
            log(result["error"], "ERR")
            return result

        # 8) ตรวจความถูกต้องจากข้อมูล API (เร็วกว่าอ่าน DOM)
        if not self.verify_checkout_data(captured, shop_id, item_id, model_id, qty):
            result["error"] = "ยืนยันร้าน สินค้า รุ่น หรือจำนวนใน checkout ไม่ได้"
            log(result["error"], "FAIL")
            return result

        selected_address = self.checkout_address_id(captured)
        if selected_address is None or (address_id is not None and str(address_id) != selected_address):
            result["error"] = "ยืนยันที่อยู่จัดส่งใน checkout ไม่ได้ กรุณาตรวจที่อยู่ที่เลือกใน Shopee"
            log(result["error"], "FAIL")
            return result

        total = self.checkout_total_baht(captured)
        result["price"] = float(total) if total is not None else None
        if total is None and (price_limit or self.prepare_checkout):
            result["error"] = "อ่านยอดชำระจริงจาก checkout ไม่ได้"
            log(result["error"], "ERR")
            return result
        if price_limit:
            log(f"ราคารวมหน้า checkout = ฿{total:,.2f} (เพดาน ฿{price_limit:,.2f})", "INFO")
            if total > price_limit:
                result["error"] = f"ราคาเกินเพดาน ฿{price_limit:,.2f} — ไม่สั่งซื้อ"
                log(result["error"], "ERR")
                return result

        if self.prepare_checkout:
            self.page.bring_to_front()
            result.update(success=True, method="browser-checkout", url=self.page.url)
            log(f"Checkout พร้อมแล้ว ยอดชำระ ฿{total:,.2f}", "DONE")
            return result

        ok, response = self.api_place_order(captured, selected_address, dry_run=dry_run)
        if dry_run:
            if not ok:
                result["error"] = "Dry-run เตรียมข้อมูล checkout ไม่สำเร็จ"
                log(result["error"], "FAIL")
                return result
            log("DRY-RUN: ตรวจ checkout และเตรียมข้อมูลสำเร็จ โดยไม่ได้ส่งคำสั่งซื้อ", "DONE")
            beep(2)
            result.update(success=True, method="dry-run")
            return result

        state = response["order_state"]
        result["order_state"] = state
        if ok:
            order_id = self.extract_order_id(response.get("data"))
            result.update(success=True, method="api", order_id=order_id)
            beep(4)
            price_str = f" ราคารวม=฿{total:,.2f}" if total is not None else ""
            log(f"ยืนยันออเดอร์ order_id={order_id}{price_str}", "DONE")
            # หน้าเว็บจะพาไปหน้าชำระเงินเอง — ดึง URL มาประกอบผล
            self._wait(2000)
            result["url"] = self.page.url
            return result

        result["error"] = {
            "not_submitted": "เตรียมข้อมูลไม่สำเร็จ ยังไม่ได้ส่งคำสั่งซื้อ",
            "rejected": "Shopee ตอบกลับด้วยข้อผิดพลาดในการสั่งซื้อ",
            "unknown": "ยังยืนยันผลออเดอร์ไม่ได้ กรุณาตรวจประวัติคำสั่งซื้อใน Shopee ก่อนสั่งซ้ำ",
        }[state]
        log(result["error"], "FAIL")
        return result


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(
        description="Shopee TH — โปรแกรม API สั่งซื้อสินค้า (ซื้อผ่าน API เท่านั้น)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    lp = sub.add_parser("login", help="login หนึ่งครั้ง (profile ถูกบันทึกถาวร)")
    lp.add_argument("--headless", action="store_true")

    sp = sub.add_parser("status", help="ดูข้อมูลสินค้า/สต็อก/ราคา (เรียก API ไม่ซื้อ)")
    sp.add_argument("url")
    sp.add_argument("--headless", action="store_true")

    b = sub.add_parser("buy", help="สั่งซื้อสินค้า (place_order API เท่านั้น)")
    b.add_argument("url")
    b.add_argument("--qty", type=int, default=1)
    b.add_argument("--model", type=str, default="0", help="model_id (0 = auto)")
    b.add_argument("--model-name", type=str, default="")
    b.add_argument("--address", type=int, help="ยืนยัน ID ที่อยู่ที่เลือกใน checkout")
    b.add_argument("--poll", type=int, default=1000, help="interval poll สต็อก (ms)")
    b.add_argument("--timeout", type=int, default=0,
                   help="รอสต็อกนานสุด (วิ) — 0 = ซื้อทันทีถ้ามีสต็อก")
    b.add_argument("--max-price", default="0", help="เพดานยอดชำระ (บาท, 0 = ไม่กำหนดเพดาน)")
    mode = b.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="ตรวจ checkout โดยไม่ส่งคำสั่งซื้อ (อาจเปลี่ยนตะกร้า)")
    mode.add_argument("--prepare-checkout", action="store_true",
                      help="เตรียม checkout แล้วเปิด Chrome ค้างรอให้ยืนยันบน Shopee")
    b.add_argument("--dump", action="store_true", help="dump JSON สำหรับ debug")
    b.add_argument("--load-media", action="store_true",
                   help="โหลดรูป/วิดีโอตามปกติ (ค่าเริ่มต้นบล็อกเพื่อให้หน้าเร็วขึ้น)")
    b.add_argument("--headless", action="store_true")

    a = ap.parse_args()
    prepare_checkout = getattr(a, "prepare_checkout", False)
    if prepare_checkout and a.headless:
        b.error("--prepare-checkout ต้องเปิด Chrome แบบเห็นหน้าต่าง")
    api = ShopeeOrderAPI(headless=getattr(a, "headless", False),
                         block_media=not getattr(a, "load_media", False),
                         prepare_checkout=prepare_checkout)
    exit_code = 1
    try:
        api.start()
        if a.cmd == "login":
            exit_code = 0 if api.login() else 1

        elif a.cmd == "status":
            shop_id, item_id, _, final_url = api.resolve_url(a.url)
            if not (shop_id and item_id):
                log(f"parse URL ไม่ได้ (final_url={final_url})", "ERR")
            elif not api.is_logged_in():
                log("ยังไม่ login — รัน 'login' ก่อน", "ERR")
            else:
                # ดัก request ของหน้าเว็บ (ได้ AF headers ครบ) + replay เป็น fallback
                api.open_pdp(shop_id, item_id, final_url, wait_capture_s=8.0)
                item = get_item(api.captured.get("pdp") or {})
                if not item:
                    item = api.fetch_pdp_item(shop_id, item_id, tries=3)
                if not item:
                    log("เรียก API ข้อมูลสินค้าไม่ได้", "ERR")
                else:
                    out = {
                        "title": item.get("title"),
                        "price": item.get("price"),
                        "price_baht": (item.get("price") or 0) / PRICE_DIVISOR
                                       if isinstance(item.get("price"), (int, float)) else None,
                        "stock_display": item.get("stock_display"),
                        "has_stock": in_stock(item),
                        "models": get_models(item),
                        "flash_sale": flash_info(item),
                    }
                    print(json.dumps(out, ensure_ascii=False, indent=2))
                    exit_code = 0 if out["has_stock"] else 1

        else:  # buy
            res = api.order(
                a.url, qty=a.qty, model_id=a.model, model_name=a.model_name,
                poll_ms=a.poll, timeout_s=a.timeout, dry_run=a.dry_run,
                address_id=a.address, max_price=a.max_price, dump=a.dump)
            print("\n=== ผลลัพธ์ (JSON) ===")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            exit_code = 0 if res["success"] else 1
            if prepare_checkout and res["success"]:
                log("ตรวจยอดบน Shopee แล้วกด ‘สั่งสินค้า’ บนเว็บได้เลย ปิด Chrome หรือกด Ctrl+C เพื่อจบ", "INFO")
                try:
                    api.ctx.wait_for_event("close", timeout=0)
                except KeyboardInterrupt:
                    pass
    except (PlaywrightError, BrowserError) as e:
        log(f"เบราว์เซอร์ถูกปิดหรือขัดข้อง: {e}", "WARN")
        exit_code = 1
    finally:
        if api.page and not api.page.is_closed():
            api._wait(1000)
        api.close()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
