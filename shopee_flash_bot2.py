#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shopee Flash-Sale / Restock Snipe Bot — Patchright Stealth Edition
==================================================================
- ใช้ patchright อัตโนมัติ (ถ้าติดตั้งไว้) เพื่อปิดช่องโหว่ CDP ที่ Shopee ตรวจจับ
- ไม่แก้ window.fetch และดักข้อมูล PDP / checkout/get ผ่าน network listener ฝั่ง Python
- เช็คสถานะ variant จากสีกรอบ/ตัวอักษรส้มแดงจริง พร้อมคลิกซ้ำจนกว่าจะถูกเลือก
- รอหน้า /cart โหลดและติ๊กสินค้าครบ (รวม > 0 ชิ้น) ก่อนกด "สั่งสินค้า" แค่ครั้งเดียว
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
from urllib.parse import unquote, urlparse

try:
    from patchright.sync_api import sync_playwright, Error as PlaywrightError
    ENGINE = "patchright"
except ImportError:
    from playwright.sync_api import sync_playwright, Error as PlaywrightError
    ENGINE = "playwright"

# --------------------------------------------------------------------------- #
BASE = "https://shopee.co.th"
USER_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user-data")
TH = timezone(timedelta(hours=7))
PRICE_DIVISOR = 100000

BUY_NOW_TEXTS = [
    "ซื้อสินค้า", "ซื้อเลย", "ซื้อทันที", "ซื้อตอนนี้",
    "ซื้อพร้อมโค้ด", "ซื้อพร้อมส่วนลด",
    "Buy Now", "Buy now", "Buy with Voucher",
]
ADD_TO_CART_TEXTS = ["เพิ่มไปยังรถเข็น", "เพิ่มลงรถเข็น", "Add To Cart", "Add to Cart", "Add to cart"]
EXCLUDE_CART_TEXTS = ["รถเข็น", "ตะกร้า", "Cart", "cart"]
CART_CHECKOUT_TEXTS = ["สั่งสินค้า", "ชำระเงิน", "Check Out", "Checkout"]
PLACE_ORDER_TEXTS = [
    "สั่งสินค้า", "ยืนยันการสั่งซื้อ", "สั่งซื้อเลย",
    "Place Order", "Order Now", "ยืนยันและชำระเงิน", "Confirm Order",
]
SUCCESS_MARKERS = ["/payment", "/order/", "payment-method", "checkout-success", "order-detail"]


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
PDP_FETCH_JS = r"""
async (arg) => {
  const { shopId, itemId } = arg;
  try {
    const r = await fetch(`/api/v4/pdp/get_pc?shop_id=${shopId}&item_id=${itemId}`,
      { headers: { 'Accept': 'application/json' }, credentials: 'include' });
    const t = await r.text();
    let d = null; try { d = JSON.parse(t); } catch (e) {}
    return { ok: r.ok, status: r.status, data: d, raw: t.slice(0, 300000) };
  } catch (e) { return { ok: false, status: 0, data: null, raw: String(e) }; }
}
"""

ADDRESS_LIST_JS = r"""
async () => {
  try {
    const r = await fetch('/api/v4/account/address/get_user_address_list',
      { headers: { 'Accept': 'application/json' }, credentials: 'include' });
    const t = await r.text();
    let d = null; try { d = JSON.parse(t); } catch (e) {}
    return { status: r.status, data: d, raw: t.slice(0, 20000) };
  } catch (e) { return { status: 0, data: null, raw: String(e) }; }
}
"""

PLACE_ORDER_JS = r"""
async (arg) => {
  const { addressId, capturedResp, capturedReq, dryRun } = arg;
  try {
    const resp = (capturedResp && typeof capturedResp === 'object') ? capturedResp : {};
    const req  = (capturedReq  && typeof capturedReq  === 'object') ? capturedReq  : {};
    const body = { ...resp };
    if (req._cft) body._cft = req._cft;
    if (req.checkout_session_id) body.checkout_session_id = req.checkout_session_id;
    if (req.device_info) body.device_info = req.device_info;
    body.promotion_data = resp.promotion_data || req.promotion_data || {};
    body.selected_payment_channel_data =
        resp.selected_payment_channel_data || req.selected_payment_channel_data || {};
    if (Array.isArray(resp.shoporders) && resp.shoporders.length) {
      body.shoporders = resp.shoporders;
    } else if (Array.isArray(req.shoporders)) {
      body.shoporders = req.shoporders;
    }
    const so = Array.isArray(resp.shipping_orders) ? resp.shipping_orders
             : (Array.isArray(req.shipping_orders) ? req.shipping_orders : []);
    body.shipping_orders = so.map((s) => ({
      ...s,
      buyer_address_data: {
        address_type: 0,
        addressid: (addressId != null) ? addressId
                 : (s.buyer_address_data && s.buyer_address_data.addressid)
      }
    }));
    if (dryRun) {
      return { dryRun: true, bodyKeys: Object.keys(body),
               hasCft: !!body._cft, hasDfp: !!(body.device_info && body.device_info.device_sz_fingerprint),
               session: body.checkout_session_id, shoporders: (body.shoporders||[]).length };
    }
    const r = await fetch('/api/v4/checkout/place_order', {
      method: 'POST', credentials: 'include',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify(body)
    });
    const t = await r.text();
    let d = null; try { d = JSON.parse(t); } catch (e) {}
    return { ok: r.ok, status: r.status, data: d, raw: t.slice(0, 60000) };
  } catch (e) { return { ok: false, status: 0, data: null, raw: String(e) }; }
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

# ตรวจว่าหน้า /cart โหลดและติ๊กเลือกสินค้าแล้วกี่ชิ้น ("รวม (1 สินค้า)")
CART_SELECTED_COUNT_JS = r"""
() => {
  const t = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ');
  const m = t.match(/รวม\s*\((\d+)\s*สินค้า\)/) || t.match(/Total\s*\((\d+)\s*item/i);
  return m ? parseInt(m[1], 10) : -1;
}
"""

PAGE_TEXT_JS = r"""() => (document.body ? document.body.innerText : '').normalize('NFKC').replace(/\s+/g, ' ')"""


# --------------------------------------------------------------------------- #
# Parsers
# --------------------------------------------------------------------------- #
def parse_item_id(url):
    u = unquote(url)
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
                "model_id": m.get("model_id") or m.get("modelid"),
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
class ShopeeBot:
    def __init__(self, headless=False):
        self.headless = headless
        self.pw = None
        self.ctx = None
        self.page = None
        self.captured = {
            "pdp": None,
            "pdp_ts": 0.0,
            "checkout_get": None,
            "checkout_get_req": None,
        }

    def _on_response(self, resp):
        """ดัก PDP และ checkout/get ระดับ network (ไม่แก้ window.fetch)"""
        try:
            url = resp.url
            if "/api/v4/pdp/get_pc" in url:
                try:
                    j = resp.json()
                    if isinstance(j, dict) and get_item(j):
                        self.captured["pdp"] = j
                        self.captured["pdp_ts"] = time.time()
                except Exception:
                    pass
            elif "/api/v4/checkout/get" in url:
                post_data = resp.request.post_data
                if post_data:
                    try:
                        self.captured["checkout_get_req"] = json.loads(post_data)
                    except Exception:
                        pass
                try:
                    self.captured["checkout_get"] = resp.json()
                except Exception:
                    pass
        except Exception:
            pass

    def _human_sleep(self, low=0.4, high=0.85):
        self.page.wait_for_timeout(int(random.uniform(low, high) * 1000))

    # ---------------- lifecycle ---------------- #
    def start(self):
        os.makedirs(USER_DATA_DIR, exist_ok=True)
        self.pw = sync_playwright().start()

        if ENGINE == "patchright":
            log("Engine: patchright (stealth mode)", "OK")
            launch_kwargs = dict(
                headless=self.headless,
                no_viewport=True,
            )
        else:
            log("Engine: playwright ปกติ — แนะนำติดตั้ง patchright เพื่อลดการโดนบล็อก", "WARN")
            launch_kwargs = dict(
                headless=self.headless,
                no_viewport=True,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )

        try:
            self.ctx = self.pw.chromium.launch_persistent_context(
                USER_DATA_DIR, channel="chrome", **launch_kwargs
            )
            log("เปิด Google Chrome จริง (channel='chrome')", "OK")
        except Exception as e:
            log(f"เปิด Chrome จริงไม่ได้ ({e}) → ใช้ Chromium แทน", "WARN")
            self.ctx = self.pw.chromium.launch_persistent_context(
                USER_DATA_DIR, **launch_kwargs
            )

        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.set_default_timeout(30000)
        self.page.on("response", self._on_response)
        return self

    def close(self):
        try:
            if self.ctx:
                self.ctx.close()
            if self.pw:
                self.pw.stop()
        except Exception:
            pass

    def is_logged_in(self):
        try:
            names = {c["name"] for c in self.ctx.cookies()}
            return bool(names & {"SPC_EC", "SPC_U", "SPC_ST", "shp_session_id", "shp_ws_id"})
        except Exception:
            return False

    # ---------------- login ---------------- #
    def login(self):
        log("เปิดหน้า Shopee — กรุณา login ในหน้าต่าง browser", "STEP")
        self.page.goto(BASE + "/", wait_until="domcontentloaded")
        log("รอ login สำเร็จ (ตรวจ session cookie) สูงสุด 10 นาที", "STEP")
        deadline = time.time() + 600
        ok = False
        while time.time() < deadline:
            if self.is_logged_in():
                log("login สำเร็จ (พบ session cookie)", "OK")
                ok = True
                break
            time.sleep(2)
        if not ok:
            log("ยังไม่พบ session cookie — login ต่อใน browser", "WARN")
        log("กด Enter เมื่อเสร็จ (profile ถูกบันทึก)", "STEP")
        try:
            input()
        except EOFError:
            time.sleep(5)
        log("บันทึก profile แล้ว — รัน buy ได้เลย", "OK")
        return ok

    # ---------------- PDP ---------------- #
    def open_pdp(self, shop_id, item_id, url=None):
        self.captured["pdp"] = None
        self.captured["pdp_ts"] = 0.0
        url = url or f"{BASE}/product/{shop_id}/{item_id}"
        log(f"เปิด PDP: {url}", "STEP")
        self.page.goto(url, wait_until="domcontentloaded")
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if self.captured["pdp"] is not None:
                self.page.wait_for_timeout(400)
                return
            self.page.wait_for_timeout(150)

    def fetch_pdp(self, shop_id, item_id, tries=2, prefer_captured=False):
        if prefer_captured and self.captured["pdp"] is not None:
            return self.captured["pdp"]
        last = None
        for _ in range(tries):
            try:
                res = self.page.evaluate(PDP_FETCH_JS, {"shopId": shop_id, "itemId": item_id})
            except Exception as e:
                log(f"in-page fetch ยกเลิก: {e}", "WARN")
                break
            last = res
            if res.get("ok") and isinstance(res.get("data"), dict) and get_item(res["data"]):
                return res["data"]
            time.sleep(0.5)
        if self.captured["pdp"] is not None:
            return self.captured["pdp"]
        if last:
            log(f"PDP api status={last.get('status')}", "WARN")
        return None

    # ---------------- wait ---------------- #
    def wait_until_in_stock(self, shop_id, item_id, model_id, url,
                            poll_ms, timeout_s, dump=False, initial_data=None):
        if initial_data:
            item = get_item(initial_data)
            if item and in_stock(item, model_id):
                models = get_models(item)
                log("สถานะ: " + " | ".join(
                    f"{m['model_id']}:{'✔' if m['has_stock'] else '✘'}({m['stock']})"
                    for m in models[:6]) + f"  display={item.get('stock_display')!r}", "STATE")
                return True, item

        log(f"จับตาสต็อกทุก {poll_ms}ms — timeout {timeout_s}s", "WAIT")
        start_ts = time.time()
        last_state, last_log, last_degraded = None, 0, 0
        empty_streak = 0
        while True:
            if time.time() - start_ts > timeout_s:
                log(f"timeout {timeout_s}s — ยังไม่มีสต็อก", "ERR")
                return False, None
            data = self.fetch_pdp(shop_id, item_id, tries=1)
            item = get_item(data) if data else {}
            if not item:
                empty_streak += 1
                if empty_streak >= 3:
                    empty_streak = 0
                    log("รีเฟรชหน้า PDP เพื่ออัปเดตสต็อก ...", "WAIT")
                    self.open_pdp(shop_id, item_id, url)
                    data = self.captured.get("pdp")
                    item = get_item(data) if data else {}
                else:
                    if time.time() - last_degraded > 5:
                        last_degraded = time.time()
                        log("PDP ยังไม่ตอบ — รอและลองใหม่", "WARN")
                    time.sleep(1.5)
                    continue
            empty_streak = 0
            if not item:
                continue
            stock = in_stock(item, model_id)
            fs = flash_info(item)
            state = (stock, fs.get("present"), item.get("stock_display"))
            if state != last_state:
                last_state = state
                models = get_models(item)
                log("สถานะ: " + " | ".join(
                    f"{m['model_id']}:{'✔' if m['has_stock'] else '✘'}({m['stock']})"
                    for m in models[:6]) + f"  display={item.get('stock_display')!r}", "STATE")
                if fs.get("present") and fs.get("starts_at"):
                    t = datetime.fromtimestamp(fs["starts_at"], TH)
                    log(f"FLASH: เริ่ม {t:%Y-%m-%d %H:%M:%S} ราคา={fmt_price(fs.get('price'))}", "FLASH")
                if dump and data:
                    with open("pdp_dump.json", "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=1)
            if stock:
                return True, item
            if time.time() - last_log > 10:
                last_log = time.time()
                log(f"ยังไม่พร้อม... (elapsed {int(time.time() - start_ts)}s)", "WAIT")
            self.page.wait_for_timeout(min(poll_ms, 1000))

    # ---------------- API purchase ---------------- #
    def get_address_id(self):
        res = self.page.evaluate(ADDRESS_LIST_JS)
        aid = pick_address_id(res.get("data"))
        log(f"address_id={aid} (status={res.get('status')})",
            "OK" if aid else "WARN")
        return aid

    def wait_checkout_get(self, timeout_ms=10000):
        log(f"รอหน้าเว็บรัน checkout/get (ดัก network) ... สูงสุด {timeout_ms}ms", "API")
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            resp = self.captured.get("checkout_get")
            req = self.captured.get("checkout_get_req")
            if isinstance(resp, dict) and (resp.get("shoporders") is not None
                                           or resp.get("shipping_orders") is not None
                                           or resp.get("checkout_price_data") is not None):
                log("ได้ response checkout/get (ข้อมูลครบ) แล้ว", "OK")
                return {"resp": resp, "req": req or {}}
            self.page.wait_for_timeout(200)
        log("timeout รอ checkout/get", "WARN")
        return None

    def api_place_order(self, captured, address_id, dry_run=False):
        log("ประกอบ body place_order + ยิง API ...", "API")
        res = self.page.evaluate(PLACE_ORDER_JS,
                                 {"addressId": address_id,
                                  "capturedResp": (captured or {}).get("resp"),
                                  "capturedReq": (captured or {}).get("req"),
                                  "dryRun": dry_run})
        if dry_run:
            log(f"DRY-RUN: hasCft={res.get('hasCft')} hasDfp={res.get('hasDfp')} "
                f"session={str(res.get('session'))[:20]} shoporders={res.get('shoporders')}", "WARN")
            return True, res
        ok = res.get("ok") and res.get("status") in (200, 201)
        data = res.get("data") or {}
        order_id = data.get("order_id") or (data.get("data") or {}).get("order_id")
        log(f"place_order status={res.get('status')} ok={ok} order_id={order_id} "
            f"error={data.get('error')} raw={(res.get('raw') or '')[:200]}",
            "OK" if ok else "ERR")
        return ok, res

    # ---------------- UI actions ---------------- #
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

    def click_buy_now(self):
        log("กด Buy Now (ซื้อสินค้าทันที) ...", "UI")
        if self._click_found(
            BUY_NOW_TEXTS,
            anchor_texts=ADD_TO_CART_TEXTS,
            pick="top",
            label="Buy Now",
            exclude_texts=EXCLUDE_CART_TEXTS,
            match_mode="prefix",
        ):
            return True
        log("ไม่พบปุ่ม Buy Now ที่กดได้", "ERR")
        return False

    def verify_checkout(self, title, model_name):
        need = []
        t = unicodedata.normalize("NFKC", re.sub(r"\s+", " ", title or "").strip())
        if t:
            need.append(("ชื่อสินค้า", t[:20]))
        if model_name:
            mn = unicodedata.normalize("NFKC", re.sub(r"\s+", " ", model_name).strip())
            need.append(("variant", mn))
        if not need:
            log("ไม่รู้ชื่อสินค้า — ตรวจหน้า checkout ไม่ได้ (ไม่สั่งซื้อเพื่อความปลอดภัย)", "ERR")
            return False
        deadline = time.time() + 10
        missing = need
        while time.time() < deadline:
            try:
                text = self.page.evaluate(PAGE_TEXT_JS)
            except Exception:
                text = ""
            missing = [(k, v) for k, v in need if v not in text]
            if not missing:
                log("หน้า checkout ตรงกับสินค้าที่ตั้งใจซื้อ: "
                    + ", ".join(f"{k}='{v}'" for k, v in need), "OK")
                return True
            self.page.wait_for_timeout(300)
        log("หน้า checkout ไม่ตรงกับสินค้าที่ตั้งใจซื้อ — ไม่พบ "
            + ", ".join(f"{k}='{v}'" for k, v in missing) + " → ยกเลิก ไม่กดสั่งซื้อ", "ERR")
        return False

    def wait_checkout(self, timeout_ms=30000):
        deadline = time.time() + timeout_ms / 1000
        cart_seen_at = None
        cart_clicked = False
        while time.time() < deadline:
            url = self.page.url
            path = urlparse(url).path

            if "/verify/" in path:
                log(f"โดน Shopee Risk Control บล็อก! url={url}", "ERR")
                log("วิธีแก้: ลบโฟลเดอร์ user-data แล้วรัน login ใหม่ด้วย patchright", "WARN")
                return False

            if any(m in path for m in ("checkout", "buy-now")):
                self.page.wait_for_timeout(1200)
                return True

            # หน้า /cart: รอจนตะกร้าโหลดและเลือกสินค้าแล้ว (>= 1 ชิ้น) ค่อยกด "สั่งสินค้า" แค่ 1 ครั้ง
            if "/cart" in path and not cart_clicked:
                if cart_seen_at is None:
                    cart_seen_at = time.time()
                    log("เข้าหน้า /cart — รอตะกร้าโหลดและติ๊กสินค้า ...", "WAIT")
                try:
                    selected_cnt = self.page.evaluate(CART_SELECTED_COUNT_JS)
                except Exception:
                    selected_cnt = -1
                elapsed = time.time() - cart_seen_at
                if selected_cnt > 0 or elapsed > 4.0:
                    log(f"ตะกร้าพร้อม (เลือก {selected_cnt} สินค้า, รอไป {elapsed:.1f}s) → กดสั่งสินค้า", "UI")
                    self._human_sleep(0.45, 0.75)
                    if self._click_found(
                        CART_CHECKOUT_TEXTS,
                        pick="last",
                        label="Cart Checkout",
                        exclude_texts=EXCLUDE_CART_TEXTS,
                        match_mode="prefix",
                    ):
                        cart_clicked = True
                        self.page.wait_for_timeout(500)
                        continue
            self.page.wait_for_timeout(200)
        return False

    def click_place_order(self, dry_run=False):
        if dry_run:
            log("DRY-RUN: ข้ามการกด Place Order", "WARN")
            return True
        log("กด Place Order (UI) ...", "UI")
        deadline = time.time() + 8
        while time.time() < deadline:
            if self._click_found(PLACE_ORDER_TEXTS, None, "last", "Place Order"):
                return True
            self.page.wait_for_timeout(200)
        log("ไม่พบปุ่ม Place Order ที่กดได้", "ERR")
        return False

    def detect_success(self, timeout_ms=30000):
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            url = self.page.url
            for marker in SUCCESS_MARKERS:
                if marker in url:
                    return f"success url={url} order_id={self._extract_order_id()}"
            self.page.wait_for_timeout(300)
        return f"uncertain url={self.page.url}"

    def _extract_order_id(self):
        try:
            txt = self.page.evaluate("() => document.body ? document.body.innerText : ''")
            m = re.search(r"(\d{15,})", txt)
            return m.group(1) if m else ""
        except Exception:
            return ""

    # ---------------- main ---------------- #
    def buy(self, url, qty, model_id, model_name, poll_ms, dry_run, dump, timeout_s,
            use_api=True):
        shop_id, item_id, url_model = parse_item_id(url)
        if model_id in ("0", 0, None):
            model_id = ""
        if url_model and not model_id:
            model_id = url_model
        if not shop_id or not item_id:
            log(f"parse URL ไม่สำเร็จ: {url}", "ERR")
            return False

        if not self.is_logged_in():
            log("ยังไม่ได้ login! รัน `login` ก่อน", "WARN")

        self.open_pdp(shop_id, item_id, url)
        data = self.fetch_pdp(shop_id, item_id, prefer_captured=True)
        item = get_item(data) if data else {}
        title = item.get("title") or item.get("name") or ""
        log(f"สินค้า: {title[:100]}", "INFO")
        if item.get("price"):
            log(f"ราคา: {fmt_price(item.get('price'))}", "INFO")
        models = get_models(item)
        if models:
            log("variants: " + ", ".join(
                f"{m['model_id']}={m['name']!r}" for m in models[:10]), "INFO")
        if not model_id and len(models) == 1:
            model_id = str(models[0]["model_id"])
            log(f"variant เดียว → model_id={model_id}", "OK")
        if model_id and not model_name and len(models) > 1:
            for m in models:
                if str(m["model_id"]) == str(model_id) and m["name"]:
                    model_name = m["name"]
                    log(f"model_id={model_id} → variant '{model_name}'", "OK")
                    break
        if len(models) > 1 and not model_name:
            log("สินค้ามีหลาย variant แต่ไม่รู้ว่าจะซื้อตัวไหน — ใส่ --model หรือ --model-name", "ERR")
            return False
        if dump and data:
            with open("pdp_dump.json", "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            log("dump → pdp_dump.json", "OK")
        if not model_id:
            log("ไม่ทราบ model_id — ใช้ 0 (ถ้าสินค้าหลาย variant ต้อง --model)", "WARN")
            model_id = model_id or "0"

        ok, item = self.wait_until_in_stock(
            shop_id, item_id, model_id, url, poll_ms, timeout_s, dump, initial_data=data)
        if not ok:
            return False

        log("★ มีสต็อก! เริ่มยิงซื้อ ★", "FIRE")
        beep()

        self.captured["checkout_get"] = None
        self.captured["checkout_get_req"] = None

        cur_shop, cur_item, _ = parse_item_id(self.page.url)
        if str(cur_shop) != str(shop_id) or str(cur_item) != str(item_id):
            self.open_pdp(shop_id, item_id, url)

        if not self.select_model_ui(model_id, model_name):
            log("FAIL: เลือก variant ไม่ได้ — ไม่กดซื้อ", "FAIL")
            return False
        self.set_quantity_ui(qty)
        self._human_sleep(0.45, 0.8)

        clicked = self.click_buy_now()
        if not clicked:
            for _ in range(4):
                self.page.wait_for_timeout(400)
                if self.click_buy_now():
                    clicked = True
                    break
        if not clicked:
            log("FAIL: กด Buy Now ไม่ได้", "FAIL")
            return False
        if not self.wait_checkout():
            log("FAIL: ไม่ถึงหน้า checkout", "FAIL")
            return False

        if not self.verify_checkout(title, model_name):
            log("FAIL: สินค้าในหน้า checkout ไม่ตรง — ไม่สั่งซื้อ", "FAIL")
            return False

        if dry_run:
            captured = self.wait_checkout_get(timeout_ms=5000)
            if captured:
                log("DRY-RUN ผ่านถึงหน้า checkout และดัก checkout/get สำเร็จ! (ไม่สั่งซื้อจริง)", "DONE")
            else:
                log("DRY-RUN ผ่านถึงหน้า checkout สำเร็จ! (UI fallback พร้อมทำงาน)", "DONE")
            beep(2)
            self.page.wait_for_timeout(3000)
            return True

        if use_api and ENGINE != "patchright":
            captured = self.wait_checkout_get(timeout_ms=8000)
            if captured:
                aid = self.get_address_id()
                ok_api, res = self.api_place_order(captured, aid, dry_run=False)
                if ok_api:
                    oid = self._order_id_from(res)
                    if oid:
                        beep(4)
                        log(f"ผล (API): สำเร็จ order_id={oid}", "DONE")
                        return True
                    res_str = self.detect_success(timeout_ms=20000)
                    beep(4)
                    log("ผล (API): " + res_str, "DONE")
                    return "success" in res_str
                log("API place_order ไม่ผ่าน — ย้อนไป UI fallback", "WARN")

        if self.click_place_order(dry_run=False):
            res_str = self.detect_success()
            beep(4)
            log("ผล (UI): " + res_str, "DONE")
            return "success" in res_str

        log("FAIL: ไม่สามารถสั่งซื้อได้", "FAIL")
        return False

    def _order_id_from(self, res):
        try:
            data = (res or {}).get("data") or {}
            return (data.get("order_id")
                    or (data.get("data") or {}).get("order_id")
                    or (data.get("payment") or {}).get("order_id")
                    or "")
        except Exception:
            return ""

    def select_model_ui(self, model_id, model_name):
        if not model_name:
            return True
        name = re.sub(r"\s+", " ", model_name).strip()
        arg = {
            "texts": [name],
            "anchorTexts": [],
            "excludeTexts": [],
            "matchMode": "exact",
            "pick": "top",
        }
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
                log(f"คลิกเลือก variant '{name}' แบบ direct (รอบที่ {attempt})", "UI")

            self.page.wait_for_timeout(450)

            check = self.page.evaluate(FIND_BUTTON_JS, arg)
            if check and check.get("selected"):
                log(f"ยืนยันเลือก variant '{name}' สำเร็จ!", "OK")
                self._human_sleep(0.25, 0.45)
                return True
            log(f"variant '{name}' ยังไม่ขึ้นสถานะถูกเลือก (border={check.get('borderColor') if check else None}) — ลองใหม่", "WARN")

        log(f"เลือก variant '{name}' ไม่สำเร็จหลังลอง 3 รอบ", "ERR")
        return False

    def set_quantity_ui(self, qty):
        if qty <= 1:
            return
        for sel in ('input[name="quantity"]', 'input[type="number"]'):
            try:
                inp = self.page.locator(sel).first
                if inp.count() and inp.is_visible():
                    inp.fill(str(qty))
                    inp.press("Tab")
                    return
            except Exception:
                continue


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Shopee TH Flash-Sale snipe bot")
    sub = ap.add_subparsers(dest="cmd", required=True)

    lp = sub.add_parser("login", help="login หนึ่งครั้ง (profile ถูกบันทึก)")
    lp.add_argument("--headless", action="store_true")

    b = sub.add_parser("buy", help="จับตาสินค้าแล้วยิงซื้อเมื่อมีสต็อก")
    b.add_argument("url")
    b.add_argument("--qty", type=int, default=1)
    b.add_argument("--model", type=str, default="0")
    b.add_argument("--model-name", type=str, default="")
    b.add_argument("--poll", type=int, default=500)
    b.add_argument("--timeout", type=int, default=6 * 3600)
    b.add_argument("--no-api", action="store_true", help="ใช้เฉพาะ UI (ไม่ยิง API)")
    b.add_argument("--dry-run", action="store_true")
    b.add_argument("--dump", action="store_true")
    b.add_argument("--headless", action="store_true")

    a = ap.parse_args()
    bot = ShopeeBot(headless=getattr(a, "headless", False))
    bot.start()
    try:
        if a.cmd == "login":
            bot.login()
            return
        url = a.url
        if not parse_item_id(url)[0]:
            log("resolve short link ...", "STEP")
            bot.open_pdp(None, None, url)
            bot.page.wait_for_timeout(2500)
            url = bot.page.url
        ok = bot.buy(url, a.qty, a.model, a.model_name, a.poll, a.dry_run,
                     a.dump, a.timeout, use_api=not a.no_api)
        sys.exit(0 if ok else 1)
    except PlaywrightError as e:
        log(f"เบราว์เซอร์ถูกปิดหรือขัดข้อง: {e}", "WARN")
        sys.exit(1)
    finally:
        time.sleep(1)
        bot.close()


if __name__ == "__main__":
    main()