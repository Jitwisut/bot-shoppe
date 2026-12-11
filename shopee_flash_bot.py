#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shopee Flash-Sale / Restock Snipe Bot — สายยิง API (Hybrid In-Browser)
======================================================================
shopee.co.th  |  Playwright + in-page fetch (Security SDK เติม anti-fraud ให้เอง)

หลักการสำคัญ (ทำไมผ่าน anti-fraud)
-----------------------------------
Security SDK ของ Shopee จะ monkey-patch `window.fetch` บนหน้าเว็บไว้แล้ว
ทันทีที่ bot สั่ง fetch() ผ่าน page.evaluate() จากในหน้าเว็บ ตัว SDK จะ
คำนวณและแปะ header ลับ (af-ac-enc-dat, x-sap-sec, x-csrftoken) +
device_sz_fingerprint ให้โดยอัตโนมัติ → request ผ่าน risk control เสมอ

Flow ยิง API (ไม่พึ่ง UI click)
-------------------------------
  1. เปิด PDP (browser จริง, session ถูก trust)
  2. POLL  GET /api/v4/pdp/get_pc   → รอจน has_stock == true (flash เริ่ม/สินค้าเข้า)
  3. (fire) POST /api/v4/server_cart/buy_now/{item}/{model}?shopid=  → ใส่ตะกร้า
  4. ไปหน้า /checkout  → หน้าเว็บรัน POST /api/v4/checkout/get เอง
       • fetch interceptor ของ bot ดัก response เก็บไว้ (window.__SHOPEE__)
  5. POST /api/v4/checkout/place_order
       • body = response ของ checkout/get (shoporders, shipping_orders,
         checkout_price_data, order_update_info, promotion_data, payment)
         + buyer_address_data (addressid)
       • ยิงจากในหน้าเว็บ → SDK เติม anti-fraud ให้
  6. อ่าน response (order_id) → สำเร็จ

Fallback: ถ้าขั้น API ไหนล้มเหลว จะย้อนไปใช้ UI click (Buy Now → Place Order)

Usage
-----
  python3 shopee_flash_bot.py login
  python3 shopee_flash_bot.py buy "https://shopee.co.th/product/46638011/28923399272" --qty 1
  python3 shopee_flash_bot.py buy "<url>" --dry-run --dump
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import unquote, urlparse

from playwright.sync_api import sync_playwright

# --------------------------------------------------------------------------- #
BASE = "https://shopee.co.th"
PDP_API = "/api/v4/pdp/get_pc"
USER_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user-data")
TH = timezone(timedelta(hours=7))
PRICE_DIVISOR = 100000  # raw price / 1e5 ≈ บาท

# ข้อความปุ่มต้อง "ตรงทั้งคำ" (ไม่ใช่แค่มีคำนี้อยู่) กันไปกดปุ่มของสินค้าอื่น
BUY_NOW_TEXTS = ["ซื้อสินค้า", "ซื้อเลย", "Buy Now", "Buy now"]
# ปุ่มที่อยู่คู่กับ Buy Now ของสินค้าหลัก — ใช้ระบุว่าปุ่มไหนเป็นของสินค้าหลัก
ADD_TO_CART_TEXTS = ["เพิ่มไปยังรถเข็น", "เพิ่มลงรถเข็น", "Add To Cart", "Add to Cart", "Add to cart"]
PLACE_ORDER_TEXTS = ["สั่งสินค้า", "ยืนยันการสั่งซื้อ", "สั่งซื้อเลย", "Place Order", "Order Now",
                     "ยืนยันและชำระเงิน", "Confirm Order"]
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
# ติดตั้งก่อนหน้าเว็บโหลด (addInitScript): ดัก window.fetch เพื่อ
#  (a) ให้ Security SDK ของหน้าเว็บแปะ anti-fraud header (wrap ภายหลังเรา)
#  (b) บันทึก response ของ endpoint สำคัญ ไว้ที่ window.__SHOPEE__
INSTALL_INTERCEPTOR_JS = r"""
(() => {
  if (window.__SHOPEE_HOOKED__) return;
  window.__SHOPEE_HOOKED__ = true;
  window.__SHOPEE__ = {
    checkout_get: null,       // RESPONSE ของ /checkout/get (ข้อมูลราคาที่ server คำนวณ)
    checkout_get_req: null,   // REQUEST body ของ /checkout/get (มี _cft, device_info, session)
    place_order: null,
    pdp: null,
    buy_now: null,
    logs: []
  };
  const orig = window.fetch;
  const interesting = (u) => {
    try { u = String(u); } catch (e) { return false; }
    return u.includes('/checkout/get') || u.includes('/place_order')
        || u.includes('/pdp/get_pc') || u.includes('/buy_now')
        || u.includes('/server_cart') || u.includes('/web/subcart');
  };
  window.fetch = function (input, init) {
    const url = (typeof input === 'string') ? input : (input && input.url) || '';
    // ดัก REQUEST body (เพื่อเอา anti-fraud: _cft, device_info, checkout_session_id)
    try {
      if (init && init.body && typeof init.body === 'string') {
        if (url.includes('/checkout/get')) {
          try { window.__SHOPEE__.checkout_get_req = JSON.parse(init.body); } catch (e) {}
        }
      }
    } catch (e) {}
    const p = orig.apply(this, arguments);
    if (interesting(url)) {
      p.then((resp) => {
        try {
          const clone = resp.clone();
          clone.text().then((t) => {
            window.__SHOPEE__.logs.push({ url, status: resp.status, at: Date.now() });
            let j = null; try { j = JSON.parse(t); } catch (e) {}
            if (url.includes('/checkout/get')) window.__SHOPEE__.checkout_get = j || t;
            if (url.includes('/place_order')) window.__SHOPEE__.place_order = j || t;
            if (url.includes('/pdp/get_pc')) window.__SHOPEE__.pdp = j || t;
            if (url.includes('/buy_now') || url.includes('/server_cart') || url.includes('/web/subcart'))
              window.__SHOPEE__.buy_now = j || t;
          }).catch(() => {});
        } catch (e) {}
      }).catch(() => {});
    }
    return p;
  };
})();
"""

# เรียก PDP API จากในหน้าเว็บ (ผ่าน session + anti-fraud)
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

# ใส่ตะกร้า (buy now) จากในหน้าเว็บ
BUY_NOW_API_JS = r"""
async (arg) => {
  const { itemId, modelId, shopId, qty } = arg;
  const url = `/api/v4/server_cart/buy_now/${itemId}/${modelId}?shopid=${shopId}&fields=quantity&quantity=${qty}`;
  try {
    const r = await fetch(url, {
      method: 'POST', credentials: 'include',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify({ quantity: qty })
    });
    const t = await r.text();
    let d = null; try { d = JSON.parse(t); } catch (e) {}
    return { ok: r.ok, status: r.status, data: d, raw: t.slice(0, 30000) };
  } catch (e) { return { ok: false, status: 0, data: null, raw: String(e) }; }
}
"""

# ดึงที่อยู่ (เพื่อเลือก addressid)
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

# ประกอบ body place_order:
#   - anti-fraud จาก REQUEST ของ checkout/get (_cft, device_info, checkout_session_id)
#   - ข้อมูลสินค้า/ราคา/จัดส่ง จาก RESPONSE ของ checkout/get
# แล้วยิง POST /api/v4/checkout/place_order (SDK เติม header ให้เอง)
PLACE_ORDER_JS = r"""
async (arg) => {
  const { addressId, capturedResp, capturedReq, dryRun } = arg;
  try {
    const resp = (capturedResp && typeof capturedResp === 'object') ? capturedResp : {};
    const req  = (capturedReq  && typeof capturedReq  === 'object') ? capturedReq  : {};
    // เริ่มต้นจาก response (ข้อมูลคำนวณจาก server)
    const body = { ...resp };
    // เติม anti-fraud จาก request ของ checkout/get (ค่า device/session level, reuse ได้)
    if (req._cft) body._cft = req._cft;
    if (req.checkout_session_id) body.checkout_session_id = req.checkout_session_id;
    if (req.device_info) body.device_info = req.device_info;
    // promotion_data / payment: ใช้ของ response ถ้ามี ไม่งั้นจาก request
    body.promotion_data = resp.promotion_data || req.promotion_data || {};
    body.selected_payment_channel_data =
        resp.selected_payment_channel_data || req.selected_payment_channel_data || {};
    // shoporders: response ถ้ามี ไม่งั้น request
    if (Array.isArray(resp.shoporders) && resp.shoporders.length) {
      body.shoporders = resp.shoporders;
    } else if (Array.isArray(req.shoporders)) {
      body.shoporders = req.shoporders;
    }
    // shipping_orders: บังคับ buyer_address_data (addressid)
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

# อ่านสิ่งที่ interceptor ดักได้ (ทั้ง request + response)
READ_CAPTURED_JS = r"""
() => {
  const S = window.__SHOPEE__ || {};
  return {
    checkout_get: S.checkout_get,
    checkout_get_req: S.checkout_get_req,
    place_order: S.place_order,
    pdp: S.pdp,
    buy_now: S.buy_now,
    logs: (S.logs || []).slice(-10)
  };
}
"""

# หาปุ่มที่ข้อความ "ตรงทั้งคำ" + มองเห็น + กดได้ แล้วติด data-bot-target ให้คลิก
#   anchorTexts: ถ้าให้มา จะเลือกปุ่มที่อยู่ในกล่องเดียวกับปุ่ม anchor
#                (เช่น Buy Now ที่อยู่คู่กับ "เพิ่มไปยังรถเข็น" ของสินค้าหลัก)
#   pick: 'top' = ปุ่มที่อยู่บนสุดของหน้า, 'last' = ปุ่มสุดท้าย
FIND_BUTTON_JS = r"""
(arg) => {
  const { texts, anchorTexts, pick } = arg;
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  const usable = (el) => !el.disabled && el.getAttribute('aria-disabled') !== 'true';
  document.querySelectorAll('[data-bot-target]').forEach((e) => e.removeAttribute('data-bot-target'));
  const all = Array.from(document.querySelectorAll('button, a, [role="button"]'));
  const matches = all.filter((el) => texts.includes(norm(el.innerText)) && vis(el) && usable(el));
  if (!matches.length) return null;
  let target = null, how = '';
  if (anchorTexts && anchorTexts.length) {
    const anchors = all.filter((el) => anchorTexts.includes(norm(el.innerText)) && vis(el));
    for (const m of matches) {
      let p = m.parentElement;
      for (let d = 0; p && d < 4; d++, p = p.parentElement) {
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
  target.setAttribute('data-bot-target', '1');
  return { text: norm(target.innerText), how, count: matches.length };
}
"""

# ข้อความทั้งหน้า (ใช้ตรวจหน้า checkout ว่าเป็นสินค้า/variant ที่ถูกต้อง)
PAGE_TEXT_JS = r"""() => (document.body ? document.body.innerText : '').replace(/\s+/g, ' ')"""


# --------------------------------------------------------------------------- #
# Parsers
# --------------------------------------------------------------------------- #
def parse_item_id(url):
    """(shop_id, item_id, model_id|None) จาก URL สินค้า รองรับ 2 แบบ:
         https://shopee.co.th/product/<shop>/<item>
         https://shopee.co.th/<ชื่อสินค้า>-i.<shop>.<item>?extraParams={"display_model_id":...}
    """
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
        if model_id and str(model_id) != "0":  # "0" = ไม่ระบุ variant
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
    """เลือก addressid จาก get_user_address_list (default/แรกสุด)"""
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

    # ---------------- lifecycle ---------------- #
    def start(self):
        os.makedirs(USER_DATA_DIR, exist_ok=True)
        self.pw = sync_playwright().start()
        self.ctx = self.pw.chromium.launch_persistent_context(
            USER_DATA_DIR,
            headless=self.headless,
            viewport={"width": 1366, "height": 900},
            locale="th",
            user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            args=["--disable-blink-features=AutomationControlled"],
        )
        # ดัก fetch ทุกหน้า (ต้องเรียกก่อนสร้าง/ใช้ page)
        try:
            self.ctx.add_init_script(INSTALL_INTERCEPTOR_JS)
            log("ติดตั้ง fetch interceptor (ดัก anti-fraud + capture response)", "OK")
        except Exception as e:
            log(f"install interceptor fail: {e}", "WARN")
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.set_default_timeout(30000)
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
            return any(c["name"] in ("shp_session_id", "shp_ws_id")
                       for c in self.ctx.cookies())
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
        url = url or f"{BASE}/product/{shop_id}/{item_id}"
        log(f"เปิด PDP: {url}", "STEP")
        self.page.goto(url, wait_until="domcontentloaded")
        self.page.wait_for_timeout(1500)

    def fetch_pdp(self, shop_id, item_id, tries=3):
        last = None
        for _ in range(tries):
            try:
                res = self.page.evaluate(PDP_FETCH_JS, {"shopId": shop_id, "itemId": item_id})
            except Exception as e:
                log(f"in-page fetch ยกเลิก: {e}", "WARN")
                break
            last = res
            if res.get("ok") and isinstance(res.get("data"), dict):
                return res["data"]
            time.sleep(0.5)
        if last:
            log(f"PDP api status={last.get('status')} (อาจต้อง login)", "WARN")
        return None

    # ---------------- wait ---------------- #
    def wait_until_in_stock(self, shop_id, item_id, model_id, url,
                            poll_ms, timeout_s, dump=False):
        log(f"จับตาสต็อกทุก {poll_ms}ms — timeout {timeout_s}s", "WAIT")
        start_ts = time.time()
        last_state, last_log, last_degraded = None, 0, 0
        while True:
            if time.time() - start_ts > timeout_s:
                log(f"timeout {timeout_s}s — ยังไม่มีสต็อก", "ERR")
                return False, None
            data = self.fetch_pdp(shop_id, item_id, tries=1)
            if data is None:
                # API call ล้มเหลวทั้งหมด — ถ้าหลุดจาก shopee ให้กลับไปหน้า PDP
                if "shopee.co.th" not in self.page.url:
                    log("หลุดจาก shopee — กลับไปหน้า PDP", "WARN")
                    self.open_pdp(shop_id, item_id, url)
                elif time.time() - last_degraded > 5:
                    last_degraded = time.time()
                    log("PDP API ไม่ตอบ — รอและลองใหม่", "WARN")
                time.sleep(max(poll_ms / 1000, 1.0))
                continue
            item = get_item(data)
            if not item:
                # API ตอบแต่ item ว่าง — มักเกิดจาก risk control; back-off อย่าเปิดถี่
                if time.time() - last_degraded > 5:
                    last_degraded = time.time()
                    log("PDP ข้อมูลว่าง (อาจโดน risk control — แนะนำ login) — back off", "WARN")
                time.sleep(1.5)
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
                if dump:
                    with open("pdp_dump.json", "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=1)
            if stock:
                return True, item
            if time.time() - last_log > 10:
                last_log = time.time()
                log(f"ยังไม่พร้อม... (elapsed {int(time.time() - start_ts)}s)", "WAIT")
            self.page.wait_for_timeout(min(poll_ms, 1000))

    # ---------------- API purchase ---------------- #
    def api_add_to_cart(self, shop_id, item_id, model_id, qty):
        log(f"ยิง buy_now API (ใส่ตะกร้า) item={item_id} model={model_id} qty={qty}", "API")
        res = self.page.evaluate(BUY_NOW_API_JS,
                                 {"itemId": item_id, "modelId": model_id,
                                  "shopId": shop_id, "qty": qty})
        ok = res.get("ok") and res.get("status") in (200, 201)
        log(f"buy_now status={res.get('status')} ok={ok} "
            f"err={(res.get('data') or {}).get('error')} raw={(res.get('raw') or '')[:150]}",
            "OK" if ok else "WARN")
        return ok, res

    def get_address_id(self):
        res = self.page.evaluate(ADDRESS_LIST_JS)
        aid = pick_address_id(res.get("data"))
        log(f"address_id={aid} (status={res.get('status')})",
            "OK" if aid else "WARN")
        return aid

    def wait_checkout_get(self, timeout_ms=20000):
        """รอฟrontend รัน /checkout/get แล้วคืน {resp, req} (resp=ข้อมูล, req=anti-fraud)"""
        log(f"รอหน้าเว็บรัน checkout/get (ดัก req+resp) ... สูงสุด {timeout_ms}ms", "API")
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            cap = self.page.evaluate(READ_CAPTURED_JS)
            resp = cap.get("checkout_get")
            req = cap.get("checkout_get_req")
            # ต้องการอย่างน้อย response (ถ้าเป็น error object ถือว่ายังไม่ได้ข้อมูลจริง)
            if isinstance(resp, dict) and (resp.get("shoporders") is not None
                                           or resp.get("shipping_orders") is not None
                                           or resp.get("checkout_price_data") is not None):
                log("ได้ response checkout/get (ข้อมูลครบ) แล้ว", "OK")
                return {"resp": resp, "req": req or {}}
            if resp is not None and time.time() > deadline - 3000:
                # ได้ response แต่เป็น error — คืนให้ลองต่อ
                return {"resp": resp, "req": req or {}}
            self.page.wait_for_timeout(200)
        log("timeout รอด้าน checkout/get", "ERR")
        return None

    def api_place_order(self, captured, address_id, dry_run=False):
        log("ประกอบ body place_order (anti-fraud จาก req + ข้อมูลจาก resp) + ยิง API ...", "API")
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

    # ---------------- UI fallback ---------------- #
    def _click_found(self, texts, anchor_texts=None, pick="top", label=""):
        """หาปุ่มที่ข้อความตรงทั้งคำ (FIND_BUTTON_JS) แล้วคลิก; คืน True ถ้าคลิกได้"""
        try:
            found = self.page.evaluate(FIND_BUTTON_JS, {
                "texts": texts, "anchorTexts": anchor_texts or [], "pick": pick})
        except Exception as e:
            log(f"หาปุ่ม {label} ไม่ได้: {e}", "WARN")
            return False
        if not found:
            return False
        try:
            loc = self.page.locator('[data-bot-target="1"]').first
            loc.scroll_into_view_if_needed(timeout=3000)
            loc.click(timeout=3000)
        except Exception as e:
            log(f"คลิกปุ่ม {label} ไม่สำเร็จ: {e}", "WARN")
            return False
        log(f"กดแล้ว: '{found['text']}' (เลือกแบบ {found['how']}, "
            f"ปุ่มที่ตรง {found['count']} ปุ่ม)", "OK")
        return True

    def click_buy_now(self):
        log("กด Buy Now (UI) ...", "UI")
        # เลือกเฉพาะปุ่มที่อยู่คู่กับ "เพิ่มไปยังรถเข็น" ของสินค้าหลัก
        # ถ้าหาคู่ไม่เจอ → ใช้ปุ่มที่อยู่บนสุดของหน้า (ไม่ใช่ปุ่มสุดท้ายในส่วนสินค้าแนะนำ)
        if self._click_found(BUY_NOW_TEXTS, ADD_TO_CART_TEXTS, "top", "Buy Now"):
            return True
        log("ไม่พบปุ่ม Buy Now ที่กดได้", "ERR")
        return False

    def verify_checkout(self, title, model_name):
        """ตรวจหน้า checkout ว่ามีชื่อสินค้า (และ variant) ที่ตั้งใจซื้อ — ไม่ตรงห้ามสั่ง"""
        need = []
        t = re.sub(r"\s+", " ", title or "").strip()
        if t:
            need.append(("ชื่อสินค้า", t[:20]))
        if model_name:
            need.append(("variant", re.sub(r"\s+", " ", model_name).strip()))
        if not need:
            log("ไม่รู้ชื่อสินค้า — ตรวจหน้า checkout ไม่ได้ (ไม่สั่งซื้อเพื่อความปลอดภัย)", "ERR")
            return False
        deadline = time.time() + 8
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

    def wait_checkout(self, timeout_ms=25000):
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            # ดูแค่ path (ไม่รวม ?next=...checkout ของหน้า login)
            path = urlparse(self.page.url).path
            if any(m in path for m in ("checkout", "buy-now")):
                self.page.wait_for_timeout(1500)
                return True
            self.page.wait_for_timeout(200)
        return False

    def click_place_order(self, dry_run=False):
        if dry_run:
            log("DRY-RUN: ข้ามการกด Place Order", "WARN")
            return True
        log("กด Place Order (UI) ...", "UI")
        # ปุ่มยืนยันอาจยังกดไม่ได้ตอนหน้ากำลังคำนวณราคา — รอสูงสุด ~8 วินาที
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
            model_id = ""  # "0" = auto
        if url_model and not model_id:
            model_id = url_model
        if not shop_id or not item_id:
            log(f"parse URL ไม่สำเร็จ: {url}", "ERR")
            return False

        if not self.is_logged_in():
            log("ยังไม่ได้ login! รัน `login` ก่อน (session ถูก risk control trust)", "ERR")

        self.open_pdp(shop_id, item_id, url)
        data = self.fetch_pdp(shop_id, item_id)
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
        # รู้ model_id แต่ไม่ได้ใส่ --model-name → ใช้ชื่อ variant จาก API (เพื่อคลิก + ตรวจ checkout)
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
            shop_id, item_id, model_id, url, poll_ms, timeout_s, dump)
        if not ok:
            return False

        log("★ มีสต็อก! เริ่มยิงซื้อ ★", "FIRE")
        beep()

        # pre-stage: อยู่หน้า PDP + เลือก variant + จำนวน
        if "/product/" not in self.page.url:
            self.open_pdp(shop_id, item_id, url)
        if not self.select_model_ui(model_id, model_name):
            log("FAIL: เลือก variant ไม่ได้ — ไม่กดซื้อ", "FAIL")
            return False
        self.set_quantity_ui(qty)

        # FIRE: กด Buy Now (UI) — หน้าเว็บจะใส่ตะกร้า (subcart เข้ารหัส) + ไปหน้า checkout
        #       แล้วรัน /checkout/get เอง (interceptor ของเราดัก req+resp ไว้)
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

        # ตรวจว่าหน้า checkout เป็นสินค้า/variant ที่ตั้งใจซื้อ ก่อนสั่งซื้อทุกทาง (API + UI)
        if not self.verify_checkout(title, model_name):
            log("FAIL: สินค้าในหน้า checkout ไม่ตรง — ไม่สั่งซื้อ (ปิดหน้าต่างได้เลย)", "FAIL")
            return False

        # ---------- ยิง API place_order (เร็ว) ---------- #
        if use_api:
            captured = self.wait_checkout_get(timeout_ms=8000)
            if captured:
                aid = self.get_address_id()
                ok_api, res = self.api_place_order(captured, aid, dry_run=dry_run)
                if ok_api or dry_run:
                    oid = self._order_id_from(res)
                    if oid:
                        beep(4)
                        log(f"ผล (API): สำเร็จ order_id={oid}", "DONE")
                        return True
                    res_str = self.detect_success(timeout_ms=20000)
                    beep(4)
                    log("ผล (API): " + res_str, "DONE")
                    return ("success" in res_str) or dry_run
                log("API place_order ไม่ผ่าน — ย้อนไป UI fallback", "WARN")
            else:
                log("ไม่ได้ capture checkout/get — ย้อนไป UI fallback", "WARN")

        # ---------- UI fallback: กด Place Order ---------- #
        if self.click_place_order(dry_run=dry_run):
            res_str = self.detect_success()
            beep(4)
            log("ผล (UI): " + res_str, "DONE")
            return ("success" in res_str) or dry_run

        log("FAIL: ไม่สามารถสั่งซื้อได้ (ทั้ง API + UI)", "FAIL")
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

    # UI helpers (fallback)
    def select_model_ui(self, model_id, model_name):
        """คลิก variant ที่ชื่อตรงทั้งคำ (กัน 'Black' ไปโดน 'Black Edition'); คืน False ถ้าไม่เจอ"""
        if not model_name:
            return True
        name = re.sub(r"\s+", " ", model_name).strip()
        if self._click_found([name], None, "top", f"variant '{name}'"):
            self.page.wait_for_timeout(300)
            return True
        log(f"ไม่พบปุ่ม variant '{name}' ที่กดได้", "ERR")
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
    ap = argparse.ArgumentParser(description="Shopee TH Flash-Sale snipe bot (สายยิง API)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    lp = sub.add_parser("login", help="login หนึ่งครั้ง (profile ถูกบันทึก)")
    lp.add_argument("--headless", action="store_true")

    b = sub.add_parser("buy", help="จับตาสินค้าแล้วยิง API ซื้อเมื่อมีสต็อก")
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
        if not re.search(r"/product/\d+/\d+", url):
            log("resolve short link ...", "STEP")
            bot.open_pdp(None, None, url)
            bot.page.wait_for_timeout(2500)
            url = bot.page.url
        ok = bot.buy(url, a.qty, a.model, a.model_name, a.poll, a.dry_run,
                     a.dump, a.timeout, use_api=not a.no_api)
        sys.exit(0 if ok else 1)
    finally:
        time.sleep(1)
        bot.close()


if __name__ == "__main__":
    main()
