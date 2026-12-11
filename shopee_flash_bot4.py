#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shopee Flash-Sale Snipe Bot — Patchright Stealth + Time.is/NTP Sync
===================================================================
- รองรับลิงก์สั้น (เช่น https://s.shopee.co.th/4Vf1h4rDOA) เปิดหน้าค้างไว้รอ Flash Sale
- ซิงก์เวลาระดับมิลลิวินาทีผ่าน NTP Atomic Clock (มาตรฐานเดียวกับ time.is)
- รองรับ --at "HH:MM:SS" / --at auto / --lead-ms / --reload / --max-price / --payment qr

v4 (เร่งความเร็วช่วง กดซื้อ → ตะกร้า → checkout → สั่งซื้อ):
- รอปุ่มด้วย MutationObserver ในหน้าเว็บ (1 round-trip ต่อปุ่ม) แทน poll จาก Python ทุก 50ms
  → กดได้ภายในไม่กี่ ms หลังปุ่มพร้อม; คลิกครั้งเดียว ไม่ลากเมาส์หลายสเต็ป
- ตัวรอปุ่มผูกกับ path ของหน้า: เปลี่ยนหน้าแล้วยกเลิกทันที (กันกด 'สั่งสินค้า' ผิดหน้า)
- ตะกร้า: รอ cart/get และ cart/update ที่ค้างอยู่ก่อนกด 'สั่งสินค้า' แทนการหน่วงตายตัว
- ชำระเงิน QR: ตัด sleep ตายตัว (600ms x2 + 250-450ms) → รอจนเลือกติด + รอ checkout/get ใหม่
- ตรวจสินค้า/ราคา: poll ถี่ขึ้น (25/20ms แทน 80/150ms), จับ /api/v4/checkout/get แบบ path ตรงตัว
- ก่อนกด Place Order: รอให้ได้ response checkout/get ก่อน (สูงสุด 1 วิ)
- สรุปเวลาแต่ละช่วงท้ายรัน: [TIMING]

v4.1:
- [TIMING] นับตั้งแต่ "ถึงเวลายิง" (โหมด --at) หรือ "เจอของเข้า" (โหมดรอสต็อก) — รวมช่วงรีโหลดหน้าสินค้าด้วย
- ถูกดีดจาก checkout กลับตะกร้า (ก่อนกด Place Order) → กลับไปกด 'สั่งสินค้า' ใหม่ สูงสุด MAX_CART_TRIES รอบ
  (ไม่ลองใหม่ถ้ากด Place Order ไปแล้ว) — ล้างสถานะตะกร้า/ข้อมูล checkout รอบก่อนทุกครั้ง
- [DIAG] เปิดเฉพาะเมื่อใส่ --diag (ตัวอ่าน body ของ API ระหว่างทางทำให้ลูปหลักช้าลง)
- ปุ่ม Place Order ที่หาไว้ล่วงหน้า: ตรวจว่าพิกัดยังเป็นปุ่มเดิมก่อนคลิก ไม่ตรง = หาปุ่มใหม่
"""

import argparse
import email.utils
import json
import os
import random
import re
import socket
import struct
import sys
import time
import unicodedata
import urllib.request
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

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
# รูปสินค้า (CDN ของ Shopee: *.img.susercontent.com, cf.shopee.co.th/file/), วิดีโอ, ฟอนต์
MEDIA_EXTENSIONS = ("png", "jpg", "jpeg", "gif", "webp", "avif", "svg", "ico",
                    "mp4", "webm", "m3u8", "woff", "woff2", "ttf", "otf")
MEDIA_URL_PATTERNS = [
    "*://*.img.susercontent.com/*",
    "*://*.vod.susercontent.com/*",
    "*://cf.shopee.co.th/file/*",
] + [f"*.{ext}{suffix}" for ext in MEDIA_EXTENSIONS for suffix in ("", "?*", "#*")]
MEDIA_URL_RE = re.compile(
    r"^https?://[^/]*\.img\.susercontent\.com/"
    r"|^https?://[^/]*\.vod\.susercontent\.com/"
    r"|^https?://cf\.shopee\.co\.th/file/"
    rf"|\.(?:{'|'.join(MEDIA_EXTENSIONS)})(?:[?#]|$)",
    re.IGNORECASE,
)
NTP_DELTA = 2208988800  # 1900-01-01 -> 1970-01-01
NTP_SERVERS = ("time.google.com", "time.cloudflare.com", "th.pool.ntp.org", "time.nist.gov")

# ปุ่ม "ซื้อโดยใช้โค้ด" (ใช้โค้ดส่วนลดอัตโนมัติ) — กดก่อนเสมอถ้ามี
# จับแบบ "มีคำนี้อยู่" เพราะปุ่มมักมีราคาต่อท้าย/นำหน้า เช่น "ซื้อโดยใช้โค้ด ฿199"
BUY_WITH_CODE_TEXTS = [
    "ซื้อโดยใช้โค้ด", "ซื้อด้วยโค้ด", "ซื้อพร้อมโค้ด", "ซื้อพร้อมส่วนลด",
    "Buy with Voucher", "Buy With Voucher", "Buy with voucher",
]
BUY_NOW_TEXTS = [
    "ซื้อสินค้า", "ซื้อเลย", "ซื้อทันที", "ซื้อตอนนี้",
    "Buy Now", "Buy now",
]
# รอปุ่ม "ซื้อโดยใช้โค้ด" ขึ้นก่อนกี่ ms ก่อนยอมกด "ซื้อสินค้า" ธรรมดาแทน
# (นับจากตอนที่ปุ่ม "ซื้อสินค้า" โผล่ และใช้เฉพาะตอนหน้าเพิ่งเปิด/รีโหลด)
CODE_BUTTON_GRACE_MS = 0   # ไม่รอปุ่ม "ซื้อโดยใช้โค้ด" — เจอปุ่มซื้อปุ่มไหนก่อนกดทันที (ถ้าขึ้นพร้อมกันยังเลือกปุ่มโค้ดก่อน)
ADD_TO_CART_TEXTS = ["เพิ่มไปยังรถเข็น", "เพิ่มลงรถเข็น", "Add To Cart", "Add to Cart", "Add to cart"]
EXCLUDE_CART_TEXTS = ["รถเข็น", "ตะกร้า", "Cart", "cart"]
CART_CHECKOUT_TEXTS = ["สั่งสินค้า", "ชำระเงิน", "Check Out", "Checkout"]
CART_PAGE_PATHS = ("/cart", "/cart/")
CART_GET_PATH = "/api/v4/cart/get"
CART_UPDATE_PATH = "/api/v4/cart/update"
CHECKOUT_DATA_PATH = "/api/v4/checkout/get"
DIAG_HTTP_ONLY_PATHS = {
    "/api/v4/cart/mini",
    "/api/v4/checkout/get_quick",
    "/api/v4/account/address/get_user_address_list",
    "/api/v4/account/address/get_logistic_address_list",
}
CART_QUIET_S = 0.1
# เผื่อหน้า itemKeys ที่โหลดตะกร้าแล้วโดยไม่ส่ง cart/update
CART_ITEM_KEYS_GRACE_S = 0.8
# ถูกดีดจาก checkout กลับตะกร้า (ก่อนกด Place Order) → กลับไปกด 'สั่งสินค้า' ใหม่ได้กี่รอบ (นับรอบแรกด้วย)
MAX_CART_TRIES = 4
RETRY_CART_DELAY_MS = 250      # รอบซ้ำ: รออย่างน้อยเท่านี้หลังกลับถึงตะกร้า ก่อนกด 'สั่งสินค้า'
RETRY_CART_TIMEOUT_MS = 10000  # รอบซ้ำ: รอให้ถึงหน้า checkout นานสุด
CART_REFETCH_GRACE_S = 0.4     # รอบซ้ำ: ตะกร้าไม่ขอ cart/get ใหม่ภายในเวลานี้ → ตัดสินจากจำนวนที่ติ๊กบนหน้า
BOUNCE_MSG_WAIT_S = 0.3        # รอบที่ยังลองใหม่ได้: รออ่านข้อความแจ้งเตือนสั้น ๆ (รอบสุดท้ายรอ 1.5 วิ)
QR_PAYMENT_TEXTS = ["QR พร้อมเพย์", "QR PromptPay", "พร้อมเพย์", "PromptPay"]
PLACE_ORDER_TEXTS = [
    "สั่งสินค้า", "ยืนยันการสั่งซื้อ", "สั่งซื้อเลย",
    "Place Order", "Order Now", "ยืนยันและชำระเงิน", "Confirm Order",
]
PLACE_ORDER_PROBE = {"texts": PLACE_ORDER_TEXTS, "anchorTexts": [], "excludeTexts": [],
                     "matchMode": "exact", "pick": "last"}
SUCCESS_MARKERS = ["/payment", "/order/", "payment-method", "checkout-success", "order-detail", "promptpay", "qr"]
QR_PAGE_TEXT_MARKERS = ["สแกน QR", "บันทึก QR", "QR พร้อมเพย์", "PromptPay", "ชำระเงินภายใน"]


# ค่าชดเชยเวลาจาก NTP — log จะแสดงเวลาจริง (เวลาเดียวกับที่ใช้ยิง) ไม่ใช่นาฬิกาเครื่อง
CLOCK_OFFSET = 0.0


def log(msg, level="INFO"):
    ts = datetime.fromtimestamp(time.time() + CLOCK_OFFSET, TH).strftime("%H:%M:%S.%f")[:-3]
    print(f"[{ts}] [{level:<5}] {msg}", flush=True)


def beep(n=3):
    # ไม่ sleep — เดิม sleep 0.12 วิ x n ทำให้ช่วงยิงซื้อช้าไป ~0.36 วิ
    print("\a" * n, end="", flush=True)


# --------------------------------------------------------------------------- #
# Time.is / NTP Atomic Clock Sync (Pure Python, ms precision)
# --------------------------------------------------------------------------- #
def _query_ntp_once(host, timeout=1.5):
    """SNTP RFC 4330 — คืน (offset_sec, rtt_sec) โดย synced_time = time.time() + offset_sec"""
    pkt = b"\x1b" + 47 * b"\x00"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        t1 = time.time()
        s.sendto(pkt, (host, 123))
        data, _ = s.recvfrom(48)
        t4 = time.time()
    if len(data) < 48:
        raise ValueError("short NTP packet")
    words = struct.unpack("!12I", data)
    t2 = (words[8] - NTP_DELTA) + words[9] / (2**32)
    t3 = (words[10] - NTP_DELTA) + words[11] / (2**32)
    rtt = (t4 - t1) - (t3 - t2)
    offset = ((t2 - t1) + (t3 - t4)) / 2.0
    return offset, rtt


def sync_clock_offset(manual_offset_ms=None, samples=8, label="ซิงก์เวลาตรงกับ"):
    """ซิงก์เวลาระดับ ms ผ่าน NTP (มาตรฐานเดียวกับ time.is) พร้อม fallback HTTPS"""
    if manual_offset_ms is not None:
        off = manual_offset_ms / 1000.0
        log(f"ใช้ค่าชดเชยเวลาที่กำหนดเอง: {manual_offset_ms:+.1f} ms", "TIME")
        return off

    best = None  # (rtt, offset, host)
    for host in NTP_SERVERS:
        # ยิงหลายครั้งแล้วเลือกครั้งที่ RTT ต่ำสุด (เน็ตหน่วงน้อยสุด = คลาดเคลื่อนน้อยสุด)
        for _ in range(samples):
            try:
                off, rtt = _query_ntp_once(host)
                if rtt >= 0 and (best is None or rtt < best[0]):
                    best = (rtt, off, host)
            except Exception:
                break
        if best and best[0] < 0.08:  # RTT < 80ms แม่นยำมากแล้ว
            break

    if best:
        rtt, off, host = best
        synced_dt = datetime.fromtimestamp(time.time() + off, TH)
        relation = "ช้ากว่า" if off > 0 else "เร็วกว่า"
        log(
            f"{label} {host} (มาตรฐาน time.is): "
            f"เครื่องคุณ{relation} {abs(off) * 1000:.1f} ms (RTT={rtt * 1000:.1f} ms) "
            f"| เวลาจริงตอนนี้ {synced_dt:%H:%M:%S.%f}"[:-3],
            "TIME",
        )
        return off

    # Fallback หากเครือข่ายบล็อก UDP 123 → ใช้ HTTP Date header จาก Shopee
    try:
        req = urllib.request.Request(BASE, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
        t1 = time.time()
        with urllib.request.urlopen(req, timeout=3) as resp:
            t2 = time.time()
            date_hdr = resp.headers.get("Date")
        if date_hdr:
            srv_ts = email.utils.parsedate_to_datetime(date_hdr).timestamp()
            off = srv_ts - (t1 + t2) / 2.0
            log(f"UDP 123 ถูกบล็อก → ซิงก์ผ่าน HTTP Date (หยาบ ±500ms): offset={off * 1000:+.0f} ms", "WARN")
            return off
    except Exception:
        pass

    log("ซิงก์เวลาไม่สำเร็จ → ใช้เวลาเครื่องปกติ (สามารถระบุ --offset-ms จาก time.is เองได้)", "WARN")
    return 0.0


def parse_target_time(at_str, synced_now_ts):
    """แปลง 'HH:MM:SS', 'HH:MM:SS.fff', หรือ 'YYYY-MM-DD HH:MM:SS' (เวลาไทย) เป็น Unix timestamp"""
    s = at_str.strip()
    now_dt = datetime.fromtimestamp(synced_now_ts, TH)

    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=TH)
            return dt.timestamp()
        except ValueError:
            pass

    for fmt in ("%H:%M:%S.%f", "%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(s, fmt)
            dt = now_dt.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=t.microsecond)
            if dt.timestamp() <= synced_now_ts - 1.0:
                dt += timedelta(days=1)
            return dt.timestamp()
        except ValueError:
            pass

    raise ValueError(f"รูปแบบเวลาไม่ถูกต้อง: '{at_str}' (ใช้เช่น 12:00:00 หรือ 2026-12-11 12:00:00)")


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
  // ปุ่มที่ "ดูจาง/กดไม่ได้" (เช่น สินค้าหมด) Shopee มักไม่ใส่ disabled จริง แต่ใช้ class/CSS
  const usable = (el) => {
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
    const cls = (el.getAttribute('class') || '') + ' ' + ((el.parentElement && el.parentElement.getAttribute('class')) || '');
    if (/disabled/i.test(cls)) return false;
    const cs = getComputedStyle(el);
    if (cs.cursor === 'not-allowed' || cs.pointerEvents === 'none') return false;
    if (parseFloat(cs.opacity) < 0.6) return false;
    return true;
  };
  const isExcluded = (t) => exclNorm.some((ex) => t.includes(ex));
  const isMatch = (t) => {
    if (!t || isExcluded(t)) return false;
    if (matchMode === 'contains') return want.some((x) => t.includes(x));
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

  const all = Array.from(document.querySelectorAll('button, a, [role="button"], [role="radio"], [role="tab"]'));
  const matches = all.filter((el) => isMatch(norm(el.innerText)) && vis(el) && usable(el));
  if (!matches.length) return null;

  let target = null, how = '';
  if (anchorsNorm.length) {
    const anchors = all.filter((el) =>
      anchorsNorm.some((a) => norm(el.innerText).includes(a)) && vis(el)
    );
    // เลือกปุ่มที่ "ใกล้" ปุ่ม anchor ที่สุด (กล่องร่วมที่เล็กที่สุด) ไม่ใช่ปุ่มแรกที่เจอ
    // — ปุ่มของสินค้าแนะนำจะเจอ anchor ก็ต่อเมื่อไต่ขึ้นไปถึงกล่องใหญ่ ๆ เท่านั้น
    let bestDepth = Infinity;
    for (const m of matches) {
      let p = m.parentElement;
      for (let d = 0; p && d < 5 && d < bestDepth; d++, p = p.parentElement) {
        if (anchors.some((a) => a !== m && !a.contains(m) && p.contains(a))) {
          bestDepth = d; target = m; how = 'anchor'; break;
        }
      }
    }
    // requireAnchor: ต้องอยู่ในกล่องเดียวกับ anchor ในระยะใกล้ (≤ 2 ชั้น)
    if (target && arg.requireAnchor && bestDepth > 2) { target = null; how = ''; }
    // requireAnchor: ต้องอยู่แถวเดียวกับปุ่ม anchor (ห่างแนวตั้งไม่เกิน 200px)
    // ปุ่มของสินค้าแนะนำอยู่ไกลลงไปด้านล่าง จึงไม่ผ่าน
    if (target && arg.requireAnchor) {
      const ty = target.getBoundingClientRect().top;
      const near = anchors.some((a) => Math.abs(a.getBoundingClientRect().top - ty) < 200);
      if (!near) { target = null; how = ''; }
    }
  }
  // requireAnchor: ต้องอยู่คู่กับปุ่ม anchor เท่านั้น (กันไปกดปุ่มของสินค้าแนะนำ)
  if (!target && arg.requireAnchor) return null;
  if (!target) {
    const top = (el) => el.getBoundingClientRect().top + window.scrollY;
    target = (pick === 'last') ? matches[matches.length - 1]
                               : matches.slice().sort((a, b) => top(a) - top(b))[0];
    how = pick === 'last' ? 'last' : 'top';
  }
  document.querySelectorAll('[data-bot-target]').forEach((e) => e.removeAttribute('data-bot-target'));
  target.setAttribute('data-bot-target', '1');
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

FIND_PAYMENT_CHANGE_JS = r"""
() => {
  // หาปุ่ม 'เปลี่ยน' ของ "วิธีการชำระเงิน" เท่านั้น — ห้ามโดนปุ่ม 'เปลี่ยน' ของที่อยู่จัดส่ง
  // เลือกปุ่มที่อยู่แถวเดียวกับหัวข้อ (ห่างแนวตั้ง ≤ 80px) และต้องใกล้หัวข้อชำระเงินมากกว่าหัวข้อที่อยู่
  // คืน { header:false } = ส่วนชำระเงินยังไม่ขึ้น / { header:true, x:null } = มีหัวข้อแต่ไม่มีปุ่มเปลี่ยน
  const norm = (s) => (s || '').normalize('NFKC').replace(/\s+/g, ' ').trim();
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  const PAY = [norm('วิธีการชำระเงิน'), 'Payment Method'];
  const ADDR = [norm('ที่อยู่ในการจัดส่ง'), norm('ที่อยู่สำหรับจัดส่ง'), 'Delivery Address'];
  const CHG = [norm('เปลี่ยน'), 'Change', 'CHANGE'];
  const docY = (el) => { const r = el.getBoundingClientRect(); return r.top + r.height / 2 + window.scrollY; };
  const els = Array.from(document.querySelectorAll('div, span, h2, h3, button, a, [role="button"]'));
  const heads = els.filter((el) => PAY.includes(norm(el.innerText)) && vis(el));
  if (!heads.length) return { header: false };
  const addrs = els.filter((el) => {
    const t = norm(el.innerText);
    return ADDR.some((a) => t === a || (t.startsWith(a) && t.length <= a.length + 3)) && vis(el);
  });
  // ปุ่ม 'เปลี่ยน' ชั้นในสุด (ไม่นับกล่องที่ห่อปุ่มเดียวกัน)
  const chgs = els.filter((el) => {
    const t = norm(el.innerText);
    return CHG.includes(t) && vis(el) && !Array.from(el.children).some((c) => norm(c.innerText) === t);
  });
  let best = null, bestDy = Infinity;
  for (const h of heads) {
    const hy = docY(h);
    for (const c of chgs) {
      const cy = docY(c);
      const dy = Math.abs(cy - hy);
      if (dy > 80) continue;
      if (addrs.some((a) => Math.abs(docY(a) - cy) < dy)) continue;  // ใกล้หัวข้อที่อยู่มากกว่า → ข้าม
      if (dy < bestDy) { bestDy = dy; best = c; }
    }
  }
  if (!best) return { header: true, x: null };
  let r = best.getBoundingClientRect();
  if (r.top < 0 || r.bottom > window.innerHeight) {
    best.scrollIntoView({ block: 'center', behavior: 'instant' });
    r = best.getBoundingClientRect();
  }
  return { header: true, text: norm(best.innerText), x: r.left + r.width / 2, y: r.top + r.height / 2,
           dy: Math.round(bestDy) };
}
"""

CART_SELECTED_COUNT_JS = r"""
() => {
  const t = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ');
  const m = t.match(/รวม\s*\((\d+)\s*สินค้า\)/) || t.match(/Total\s*\((\d+)\s*item/i);
  return m ? parseInt(m[1], 10) : -1;
}
"""

PAGE_TEXT_JS = r"""() => (document.body ? document.body.innerText : '').normalize('NFKC').replace(/\s+/g, ' ')"""

# ตรงกลางพิกัดยังเป็นปุ่มที่ทำเครื่องหมายไว้ (ไม่ถูกบัง/ไม่ขยับ/ไม่ถูกวาดใหม่)
HIT_TEST_JS = r"""([x, y]) => { const e = document.elementFromPoint(x, y);
  return !!(e && e.closest('[data-bot-target]')); }"""

# รอปุ่ม "ในหน้าเว็บ" จนกว่าจะพร้อมกด แล้วคืนพิกัด (1 round-trip แทน poll จาก Python ทุก 50ms)
# - ใช้ MutationObserver เป็นตัวกระตุ้นหลัก + setInterval 25ms สำรอง (Chrome ที่ patchright/playwright
#   เปิดมีสวิตช์ --disable-background-timer-throttling อยู่แล้ว → timer ไม่ถูกหน่วงแม้หน้าต่างถูกบัง)
# - กฎการเลือกปุ่มเหมือน FIND_BUTTON_JS ทุกอย่าง (exact/prefix/contains, anchor, requireAnchor,
#   pick top/last, usable) แต่กรองเบื้องต้นด้วย textContent (ไม่บังคับ layout) ก่อนอ่าน innerText
# - probes = รายการตามลำดับความสำคัญ; graceMs = ถ้าเจอเฉพาะ probe สุดท้าย (เช่น 'ซื้อสินค้า')
#   ให้รอ probe ก่อนหน้า (เช่น 'ซื้อโดยใช้โค้ด') อีก graceMs ก่อนยอมใช้ probe สุดท้าย
# - cart = ตรวจจำนวนที่ติ๊กในตะกร้าก่อนยอมให้กด (เกิน maxSelected = abort)
# - ผูกกับ location.pathname ตอนเริ่ม: path เปลี่ยน = คืน {abort:'path'} ทันที ไม่คลิกอะไรเอง
# - ตรวจ elementFromPoint ว่าตรงกลางปุ่มไม่ถูกบัง/ไม่ขยับ ก่อนคืนพิกัด
WAIT_BUTTON_JS = r"""
async (arg) => {
  const probes = arg.probes || [];
  const graceMs = arg.graceMs || 0;
  const timeoutMs = arg.timeoutMs || 1000;
  const cart = arg.cart || null;
  const mustSelected = arg.mustSelected || null;  // ชื่อ variant ที่ต้องถูกเลือกอยู่ก่อนยอมให้กด
  // path ที่ฝั่ง Python คิดว่าอยู่: ถ้าเบราว์เซอร์เปลี่ยนหน้าไปแล้ว (เช่น ถูกดีดกลับตะกร้า) ให้ abort ทันที
  // ไม่ใช่นั่งรอปุ่มบนหน้าใหม่จนหมดเวลา — เทียบแบบถอดรหัส %XX ทั้งสองฝั่ง (path สินค้าเป็นภาษาไทยได้)
  const decodePath = (p) => { try { return decodeURIComponent(p); } catch (e) { return p; } };
  const startPath = (arg.startPath != null) ? arg.startPath : decodePath(location.pathname);
  const t0 = performance.now();
  let plainSeen = (arg.plainSeenAgoMs == null) ? null : (t0 - arg.plainSeenAgoMs);

  const norm = (s) => (s || '').normalize('NFKC').replace(/\s+/g, ' ').trim();
  const squash = (s) => (s || '').normalize('NFKC').replace(/\s+/g, '').toLowerCase();
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  const usable = (el) => {
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
    const cls = (el.getAttribute('class') || '') + ' ' + ((el.parentElement && el.parentElement.getAttribute('class')) || '');
    if (/disabled/i.test(cls)) return false;
    const cs = getComputedStyle(el);
    if (cs.cursor === 'not-allowed' || cs.pointerEvents === 'none') return false;
    if (parseFloat(cs.opacity) < 0.6) return false;
    return true;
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
  const SEL = 'button, a, [role="button"], [role="radio"], [role="tab"]';

  const prep = (p) => {
    const want = (p.texts || []).map(norm);
    return {
      p,
      want,
      wantSq: want.map(squash),
      anchors: (p.anchorTexts || []).map(norm),
      anchorsSq: (p.anchorTexts || []).map(norm).map(squash),
      excl: (p.excludeTexts || []).map(norm),
    };
  };
  const prepared = probes.map(prep);
  const mustQ = mustSelected
    ? prep({ texts: [mustSelected], anchorTexts: [], excludeTexts: [], matchMode: 'exact', pick: 'top' })
    : null;

  const findOne = (q, all) => {
    const { p, want, wantSq, anchors, anchorsSq, excl } = q;
    const isExcluded = (t) => excl.some((ex) => t.includes(ex));
    const isMatch = (t) => {
      if (!t || isExcluded(t)) return false;
      if (p.matchMode === 'contains') return want.some((x) => t.includes(x));
      if (p.matchMode === 'prefix') {
        return want.some((x) =>
          t === x || t.startsWith(x + ' ') || t.startsWith(x + '฿') || t.startsWith(x + '(')
        );
      }
      return want.includes(t);
    };
    // กรองเบื้องต้นด้วย textContent (ไม่บังคับ layout) — ผ่านแล้วค่อยเช็ก innerText แบบเดิม
    const cand = all.filter((el) => {
      const tc = squash(el.textContent);
      return tc && wantSq.some((w) => tc.includes(w));
    });
    if (!cand.length) return null;
    const matches = cand.filter((el) => isMatch(norm(el.innerText)) && vis(el) && usable(el));
    if (!matches.length) return null;

    let target = null, how = '';
    if (anchors.length) {
      const anchorEls = all.filter((el) => {
        const tc = squash(el.textContent);
        return tc && anchorsSq.some((a) => tc.includes(a)) &&
               anchors.some((a) => norm(el.innerText).includes(a)) && vis(el);
      });
      let bestDepth = Infinity;
      for (const m of matches) {
        let par = m.parentElement;
        for (let d = 0; par && d < 5 && d < bestDepth; d++, par = par.parentElement) {
          if (anchorEls.some((a) => a !== m && !a.contains(m) && par.contains(a))) {
            bestDepth = d; target = m; how = 'anchor'; break;
          }
        }
      }
      if (target && p.requireAnchor && bestDepth > 2) { target = null; how = ''; }
      if (target && p.requireAnchor) {
        const ty = target.getBoundingClientRect().top;
        const near = anchorEls.some((a) => Math.abs(a.getBoundingClientRect().top - ty) < 200);
        if (!near) { target = null; how = ''; }
      }
    }
    if (!target && p.requireAnchor) return null;
    if (!target) {
      const top = (el) => el.getBoundingClientRect().top + window.scrollY;
      target = (p.pick === 'last') ? matches[matches.length - 1]
                                   : matches.slice().sort((a, b) => top(a) - top(b))[0];
      how = p.pick === 'last' ? 'last' : 'top';
    }
    return { el: target, how, count: matches.length };
  };

  const cartCount = () => {
    const t = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ');
    const m = t.match(/รวม\s*\((\d+)\s*สินค้า\)/) || t.match(/Total\s*\((\d+)\s*item/i);
    return m ? parseInt(m[1], 10) : -1;
  };

  const attempt = () => {
    if (decodePath(location.pathname) !== startPath) return { abort: 'path', path: location.pathname };
    const all = Array.from(document.querySelectorAll(SEL));
    let chosen = null, which = -1;
    for (let i = 0; i < prepared.length; i++) {
      const r = findOne(prepared[i], all);
      if (r) { chosen = r; which = i; break; }
    }
    if (!chosen) return null;
    if (mustQ) {
      const v = findOne(mustQ, all);
      if (!v || !isSelected(v.el)) return null;  // รุ่นหลุด/ยังไม่ถูกเลือก → ไม่กด
    }
    if (graceMs > 0 && prepared.length > 1 && which === prepared.length - 1) {
      if (plainSeen === null) plainSeen = performance.now();
      if (performance.now() - plainSeen < graceMs) return null;
    }
    let cnt = null;
    if (cart) {
      cnt = cartCount();
      if (cnt > cart.maxSelected) return { abort: 'cart_overflow', count: cnt };
      const elapsed = (cart.elapsedMs || 0) + (performance.now() - t0);
      // กันกดปุ่ม 'สั่งสินค้า' ของหน้า checkout (ข้อความเดียวกัน) ตอนหน้าเปลี่ยน/ซ้อนกัน
      const bodyT = document.body ? document.body.innerText : '';
      if (/ยอดชำระเงินทั้งหมด|Total Payment/.test(bodyT)) return null;  // (footer ทุกหน้ามี 'วิธีการชำระเงิน' — ใช้ไม่ได้)
      // ต้องอ่านจำนวนที่ติ๊กได้ ≥1 เสมอ (เลิก fallback 'อ่านไม่ได้เกิน 1 วิแล้วกด')
      if (!(cart.fast || cnt >= 1)) return null;
    }
    const el = chosen.el;
    let r = el.getBoundingClientRect();
    if (r.top < 0 || r.left < 0 || r.bottom > window.innerHeight || r.right > window.innerWidth) {
      el.scrollIntoView({ block: 'center', behavior: 'instant' });
      r = el.getBoundingClientRect();
    }
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    const hit = document.elementFromPoint(x, y);
    if (!hit || !(hit === el || el.contains(hit))) return null;  // ถูกบัง/กำลังขยับ → รอรอบถัดไป
    document.querySelectorAll('[data-bot-target]').forEach((e) => e.removeAttribute('data-bot-target'));
    el.setAttribute('data-bot-target', '1');
    const cs = getComputedStyle(el);
    return {
      text: norm(el.innerText), how: chosen.how, count: chosen.count, probe: which,
      selected: isSelected(el), x, y, path: location.pathname, href: location.href, cartCount: cnt,
      waitedMs: Math.round(performance.now() - t0),
    };
  };

  let first = null;
  try { first = attempt(); } catch (e) {}
  if (first) {
    if (first.cartCount >= 1 && arg.clickCartAt && location.pathname === '/cart' && !/[?&]itemKeys=/.test(location.search)) {
      const target = document.querySelector('[data-bot-target]');
      if (target && typeof target.click === 'function') {
        target.click();
        first.clickedInPage = true;
      }
    }
    return first;
  }

  return await new Promise((resolve) => {
    let done = false, pending = false, mo = null, iv = null, to = null, lastCheck = 0;
    const finish = (v) => {
      if (done) return;
      done = true;
      if (mo) mo.disconnect();
      clearInterval(iv); clearTimeout(to);
      resolve(v);
    };
    const check = () => {
      pending = false;
      if (done) return;
      lastCheck = performance.now();
      let v = null;
      try { v = attempt(); } catch (e) {}
      if (v) finish(v);
    };
    const root = document.documentElement || document;
    try {
      // หน้า Shopee เปลี่ยน DOM ถี่มากตอนโหลด → เช็กไม่เกินทุก ~8ms (ไม่แย่ง CPU หน้าเว็บ)
      mo = new MutationObserver(() => {
        if (pending) return;
        pending = true;
        setTimeout(check, Math.max(0, 8 - (performance.now() - lastCheck)));
      });
      mo.observe(root, {
        childList: true, subtree: true, characterData: true, attributes: true,
        attributeFilter: ['class', 'style', 'disabled', 'aria-disabled', 'aria-checked', 'aria-pressed'],
      });
    } catch (e) {}
    iv = setInterval(check, 25);
    to = setTimeout(() => finish({
      timeout: true,
      plainSeenMs: plainSeen === null ? null : performance.now() - plainSeen,
    }), timeoutMs);
  });
}
"""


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
    # ใช้ has_stock ของแต่ละรุ่นเป็นหลัก — has_model_with_available_shopee_stock หมายถึงสต็อก
    # ในคลัง Shopee เท่านั้น (ร้านทั่วไปเป็น false) และ Shopee มักซ่อนจำนวน stock (= None)
    # เดิมจึงตัดสินว่า "ยังไม่พร้อม" ตลอด ทั้งที่รุ่นนั้นมีของ
    models = get_models(item)
    if model_id and str(model_id) != "0":
        for m in models:
            if str(m["model_id"]) == str(model_id):
                return m["has_stock"]
    elif any(m["has_stock"] for m in models):
        return True
    if item.get("has_model_with_available_shopee_stock"):
        return not (model_id and str(model_id) != "0")  # ระบุรุ่นแต่ไม่เจอรุ่นนั้น = ไม่นับว่ามี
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
                "price": node.get("price"),
                "stock": node.get("stock"),
                "promotion_id": node.get("promotion_id"),
                "source": key,
            }
    return {"present": False}


def fmt_price(raw):
    if isinstance(raw, (int, float)) and raw > 0:
        return f"{raw / PRICE_DIVISOR:,.0f} ฿ (raw={raw})"
    return str(raw)


# --------------------------------------------------------------------------- #
class ShopeeBot:
    def __init__(self, headless=False, time_offset=0.0, block_media=True):
        self.headless = headless
        self.block_media = block_media
        self.time_offset = time_offset
        self.pw = None
        self.ctx = None
        self.page = None
        self.page_loaded_at = 0.0
        self.pdp_req_ts = None  # เวลาที่เปิด/รีโหลดหน้าสินค้าล่าสุด
        self.captured = {
            "pdp": None,
            "pdp_ts": 0.0,
            "checkout_get": None,
            "checkout_get_ts": 0.0,
        }
        self.marks = {}  # เวลาแต่ละช่วง สำหรับสรุป [TIMING]
        self._cart_pending = {}
        self._update_inflight = set()   # cart/update ที่ยังไม่จบ (ทุกหน้า) — ใช้หน่วง checkout/get
        self._cart_latest = {}
        self._cart_results = {}
        self._cart_activity_at = 0.0
        self._cart_clean_seen_at = None
        self._cart_reset_at = None      # เวลาที่ถูกดีดจาก checkout กลับตะกร้า (monotonic)
        self._main_path = ""            # path ล่าสุดของหน้าหลัก (ใช้จับการถูกดีดกลับตะกร้า)
        self._checkout_round_at = 0.0   # รอบซ้ำ: ไม่รับ checkout/get ที่ส่งก่อนเวลานี้ (time.time())
        self._bounce_msg_wait_s = 1.5
        self._place_click_tried = False
        self._diag = False
        self.bounces = 0
        self.fire_label = ""
        self.safe_cart = True           # False = --quick-cart (ทดลอง: เด้งกลับตะกร้าทุกรอบบน Shopee จริง)

    def synced_now(self):
        return time.time() + self.time_offset

    def _mark(self, name):
        self.marks.setdefault(name, time.time())

    def _set_fire(self, ts, label):
        """จุดเริ่มนับเวลาใน [TIMING] (time.time()): ถึงเวลายิง หรือ เจอของเข้า"""
        self.marks["fire"] = ts
        self.fire_label = label

    def _bind_page(self, pg):
        """ผูกตัวดักทุกอย่างที่ flow หลังกดซื้อใช้ (ตะกร้า/checkout/กันเด้ง) เข้ากับแท็บ pg"""
        pg.on("framenavigated", self._on_main_nav)
        pg.on("request", self._cart_request_started)
        pg.on("requestfailed", self._cart_request_done)
        pg.on("response", self._on_response)
        pg.route(re.compile(r"/api/v4/checkout/get(?:\?|$)"), self._gate_checkout_get)

    def _on_main_nav(self, frame):
        """จับการถูกดีดจากหน้า checkout กลับตะกร้า แล้วล้างสถานะตะกร้ารอบก่อนทันที
        (ทำใน event เพื่อไม่ให้ผล cart/get รอบเก่าทำให้กด 'สั่งสินค้า' เร็วเกินในรอบใหม่)"""
        try:
            if frame != self.page.main_frame:
                return
            path = urlparse(frame.url).path
        except Exception:
            return
        prev, self._main_path = self._main_path, path
        if path in CART_PAGE_PATHS and ("checkout" in prev or "buy-now" in prev):
            now = time.monotonic()
            self._cart_pending.clear()
            self._cart_latest.clear()
            self._cart_results.clear()
            self._cart_clean_seen_at = None
            self._cart_activity_at = now
            self._cart_reset_at = now

    def _gate_checkout_get(self, route):
        """หน่วง checkout/get ไว้จน cart/update ที่ค้างอยู่เสร็จ (สูงสุด 1.2 วิ) แล้วปล่อยต่อโดยไม่แก้อะไร
        — ถ้า checkout/get ถึง server ก่อนบันทึกการเลือกเสร็จ Shopee จะดีดกลับตะกร้า"""
        t0 = time.monotonic()
        try:
            while (self._update_inflight
                   and time.monotonic() - t0 < 1.2):
                self.page.wait_for_timeout(2)
        except Exception:
            pass
        waited = (time.monotonic() - t0) * 1000
        if waited >= 2:
            log(f"หน่วง checkout/get {waited:.0f} ms รอ cart/update เสร็จ (กันเด้งกลับตะกร้า)", "NET")
        try:
            route.continue_()
        except Exception:
            pass

    def _bounced_to_cart(self):
        try:
            return urlparse(self.page.url).path in CART_PAGE_PATHS
        except Exception:
            return False

    def _stale_checkout_request(self, request):
        """รอบซ้ำหลังถูกดีดกลับตะกร้า: ไม่รับ checkout/get ที่หน้าเก่าส่งไว้ก่อนเริ่มรอบใหม่"""
        since = self._checkout_round_at
        if not since:
            return False
        try:
            st = request.timing.get("startTime", -1)
        except Exception:
            return False
        return bool(st and st > 0 and st / 1000.0 < since)

    def _cart_request_started(self, request):
        path = urlparse(request.url).path
        if path == CART_UPDATE_PATH:
            # ติดตามทุกหน้า: SPA อาจรายงาน request นี้หลัง URL เปลี่ยนเป็น /checkout แล้ว
            self._update_inflight.add(request)
        if (path not in (CART_GET_PATH, CART_UPDATE_PATH)
                or urlparse(self.page.url).path not in CART_PAGE_PATHS):
            return
        self._cart_pending[request] = path
        self._cart_latest[path] = request
        self._cart_results.pop(path, None)

    def _cart_request_done(self, request, response=None):
        self._update_inflight.discard(request)
        path = self._cart_pending.get(request)
        if path is None:
            return
        ok = False
        detail = "อ่านผลไม่ได้"
        try:
            if response is not None:
                detail = f"HTTP {response.status}"
                if (200 <= response.status < 300 and self._cart_pending.get(request) == CART_UPDATE_PATH
                        and not getattr(self, "_diag", False)):
                    ok, detail = True, "ok (HTTP 2xx)"  # ไม่อ่าน body — ประหยัด ~40 ms (error จริงจะถูกจับที่ checkout)
                elif 200 <= response.status < 300:
                    data = response.json()
                    if isinstance(data, dict):
                        error = data.get("error")
                        ok = error in (None, 0, "0", "")
                        message = data.get("error_msg") or data.get("msg") or ""
                        detail = "ok" if ok else f"error={error} {message!s:.120}"
        except (PlaywrightError, ValueError):
            pass
        if self._cart_pending.pop(request, None) is None:
            return
        if self._cart_latest.get(path) is request:
            self._cart_results[path] = ok
        self._cart_activity_at = time.monotonic()
        if getattr(self, "_diag", False) and response is not None:
            self._diag_log(f"API {path} → {detail}")

    def _cart_ready(self):
        url = urlparse(self.page.url)
        if url.path not in CART_PAGE_PATHS:
            return False
        now = time.monotonic()
        has_item_keys = "itemKeys" in parse_qs(url.query, keep_blank_values=True)
        if has_item_keys:
            self._cart_clean_seen_at = None
        elif self._cart_clean_seen_at is None:
            self._cart_clean_seen_at = now
        if not self.safe_cart:
            # โหมดเร็ว (ค่าเริ่มต้น): ตะกร้าโหลดแล้ว (cart/get ok) ก็กดได้ — ลำดับ cart/update → checkout/get
            # ถูกคุมด้วย _gate_checkout_get แทน (หน่วง checkout/get จน cart/update ที่ค้างเสร็จ)
            if self._cart_results.get(CART_GET_PATH):
                return True
            reset_at = self._cart_reset_at
            return bool(reset_at is not None and CART_GET_PATH not in self._cart_latest
                        and now - max(reset_at, self._cart_activity_at) >= CART_REFETCH_GRACE_S)
        update_ok = self._cart_results.get(CART_UPDATE_PATH)
        if self._cart_pending or update_ok is False:
            return False
        if not self._cart_results.get(CART_GET_PATH):
            # ถูกดีดกลับตะกร้าแล้วหน้าไม่ขอ cart/get ใหม่ → ให้ตัดสินจากจำนวนที่ติ๊กบนหน้าแทน
            # (WAIT_BUTTON_JS ยังบังคับติ๊ก ≥1 และไม่เกิน --qty) เมื่อหน้านิ่งครบ CART_REFETCH_GRACE_S
            reset_at = self._cart_reset_at
            return bool(reset_at is not None and CART_GET_PATH not in self._cart_latest
                        and now - max(reset_at, self._cart_activity_at) >= CART_REFETCH_GRACE_S)
        if update_ok and not has_item_keys:
            return True  # บันทึกการเลือกสำเร็จ และเว็บออกจากขั้นตอน itemKeys แล้ว
        quiet_s = CART_ITEM_KEYS_GRACE_S if has_item_keys and update_ok is None else CART_QUIET_S
        stable_since = max(self._cart_activity_at, self._cart_clean_seen_at or 0.0)
        return now - stable_since >= quiet_s

    def _on_response(self, resp):
        try:
            # เทียบ path ตรงตัว — กันจับ /checkout/get_quick หรือ endpoint อื่นที่ขึ้นต้นเหมือนกัน
            path = urlparse(resp.url).path
            if path in (CART_GET_PATH, CART_UPDATE_PATH):
                self._cart_request_done(resp.request, response=resp)
            elif path == "/api/v4/pdp/get_pc":
                try:
                    j = resp.json()
                    if isinstance(j, dict) and get_item(j):
                        self.captured["pdp"] = j
                        self.captured["pdp_ts"] = time.time()
                except Exception:
                    pass
            elif path == CHECKOUT_DATA_PATH:
                if self._stale_checkout_request(resp.request):
                    return
                try:
                    j = resp.json()
                    self.captured["checkout_get"] = j
                    self.captured["checkout_get_ts"] = time.time()
                    if isinstance(j, dict) and j.get("error") not in (None, 0, "0", ""):
                        log(f"checkout/get ตอบ error={j.get('error')} "
                            f"{(j.get('error_msg') or j.get('msg') or '')!s:.120} (HTTP {resp.status})", "WARN")
                    elif getattr(self, "_diag", False):
                        self._diag_log(f"API {path} → HTTP {resp.status}")
                except Exception:
                    if getattr(self, "_diag", False):
                        self._diag_log(f"API {path} → HTTP {resp.status} (อ่าน body ไม่ได้)")
        except Exception:
            pass

    def checkout_lines(self):
        """รายการสินค้าใน checkout จาก response checkout/get ที่ดักได้: [(itemid, modelid, qty), ...]
        คืน None ถ้า API ตอบ error หรืออ่านโครงสร้างไม่ได้"""
        cg = self.captured.get("checkout_get")
        if not isinstance(cg, dict) or cg.get("error") not in (None, 0, "0", ""):
            return None
        sos = cg.get("shoporders")
        if not isinstance(sos, list) or not sos:
            return None
        lines = []
        for so in sos:
            items = so.get("items") if isinstance(so, dict) else None
            if not isinstance(items, list):
                return None
            for it in items:
                if not isinstance(it, dict):
                    return None
                lines.append((str(it.get("itemid") or it.get("item_id") or ""),
                              str(it.get("modelid") or it.get("model_id") or ""),
                              it.get("quantity") or it.get("amount") or 0))
        return lines or None

    def _human_sleep(self, low=0.25, high=0.5):
        self.page.wait_for_timeout(int(random.uniform(low, high) * 1000))

    def _mouse_click(self, x, y, fast=False):
        if fast:
            # คลิกเดียวจบ: mouse.click ขยับเมาส์ไปจุดนั้นเองอยู่แล้ว (ไม่ต้องลากหลายสเต็ป)
            self.page.mouse.click(x, y)
            return
        x = x + random.uniform(-3, 3)
        y = y + random.uniform(-2, 2)
        steps = random.randint(6, 10)
        self.page.mouse.move(x, y, steps=steps)
        self.page.wait_for_timeout(random.randint(40, 90))
        self.page.mouse.click(x, y)

    def _wait_click(self, probes, timeout_ms, expect_path, label="", grace_ms=0,
                    plain_seen_ago_ms=None, cart=None, must_selected=None, click=True, can_click=None,
                    click_ready_cart=False):
        """รอปุ่มในหน้าเว็บ (WAIT_BUTTON_JS) แล้วคลิกครั้งเดียว
        คืน (status, info): status = clicked | ready | defer | timeout | abort | nav | error
        - expect_path(path) ต้องเป็นจริงทั้งก่อนและหลังรอ ไม่งั้นไม่คลิก (กันกดผิดหน้า)"""
        cur_url = self.page.url
        if not expect_path(urlparse(cur_url).path):
            return "nav", None
        try:
            res = self.page.evaluate(WAIT_BUTTON_JS, {
                "startPath": unquote(urlsplit(cur_url).path),
                "probes": probes, "timeoutMs": int(timeout_ms), "graceMs": int(grace_ms),
                "plainSeenAgoMs": plain_seen_ago_ms, "cart": cart,
                "mustSelected": re.sub(r"\s+", " ", must_selected).strip() if must_selected else None,
                # ใช้เฉพาะการตรวจปุ่มรอบแรกหลังตะกร้าบันทึกสำเร็จ
                "clickCartAt": self.page.url if click_ready_cart else None,
            })
        except PlaywrightError:
            return "nav", None  # หน้าเปลี่ยน/รีโหลดระหว่างรอ (execution context ถูกทำลาย)
        if not res:
            return "error", None
        if res.get("timeout"):
            return "timeout", res
        if res.get("abort"):
            return "abort", res
        if res.get("clickedInPage"):
            log(f"กดแล้ว: '{res['text']}' (ตรวจและคลิกในหน้าตะกร้า, หาปุ่ม {res['waitedMs']} ms)", "OK")
            return "clicked", res
        # เช็ก path ซ้ำฝั่ง Python ก่อนคลิก — ถ้าหน้าเปลี่ยนไปแล้ว ห้ามคลิก
        if not expect_path(urlparse(self.page.url).path):
            return "nav", res
        if not click:
            return "ready", res
        if can_click is not None and not can_click():
            return "defer", res
        try:
            self.page.mouse.click(res["x"], res["y"])
        except PlaywrightError as e:
            log(f"คลิกปุ่ม {label} ไม่สำเร็จ: {e}", "WARN")
            return "error", res
        log(f"กดแล้ว: '{res['text']}' (เลือกแบบ {res['how']}, ปุ่มที่ตรง {res['count']} ปุ่ม, "
            f"หาปุ่ม {res.get('waitedMs', 0)} ms)", "OK")
        return "clicked", res

    # ---------------- lifecycle ---------------- #
    def start(self):
        os.makedirs(USER_DATA_DIR, exist_ok=True)
        self.pw = sync_playwright().start()

        if ENGINE == "patchright":
            log("Engine: patchright (stealth mode)", "OK")
            launch_kwargs = dict(headless=self.headless, no_viewport=True)
        else:
            log("Engine: playwright ปกติ — แนะนำติดตั้ง patchright", "WARN")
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
        self._bind_page(self.page)
        if self.block_media:
            # บล็อกใน Chrome เพื่อให้สคริปต์/สไตล์ยังใช้ HTTP cache ได้
            try:
                self.media_cdp = self.ctx.new_cdp_session(self.page)
                self.media_cdp.send("Network.enable")
                self.media_cdp.send("Network.setBlockedURLs", {"urls": MEDIA_URL_PATTERNS})
                log("ไม่โหลดรูป/วิดีโอ/ฟอนต์ และเปิดใช้ HTTP cache ตามปกติ — ปิดได้ด้วย --load-media", "OK")
            except PlaywrightError:
                self.ctx.route(MEDIA_URL_RE, lambda route: route.abort())
                log("ไม่โหลดรูป/วิดีโอ/ฟอนต์ — ปิดได้ด้วย --load-media", "OK")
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

    # ---------------- PDP & Short-link ---------------- #
    def resolve_and_open_pdp(self, url):
        """เปิดลิงก์ (รวมถึงลิงก์สั้น s.shopee.co.th) ครั้งเดียวแล้วรอจนถึงหน้า PDP + ดักข้อมูลสินค้า"""
        self.captured["pdp"] = None
        self.captured["pdp_ts"] = 0.0
        log(f"เปิดหน้าสินค้า: {url}", "STEP")
        # wait_until="commit": ไม่รอ DOM โหลดเสร็จ — ไปต่อทันทีที่ได้ข้อมูลสินค้าจาก API
        # (ขั้นถัดไปจะ poll หาปุ่มเองทุก 50ms แล้วกดทันทีที่ปุ่มขึ้น)
        self.page.goto(url, wait_until="commit")
        self.page_loaded_at = time.time()

        # รอ redirect จาก s.shopee.co.th ไปหน้าสินค้าจริง + รอ /api/v4/pdp/get_pc
        deadline = time.time() + 12.0
        while time.time() < deadline:
            cur = self.page.url
            if "/verify/" in urlparse(cur).path:
                log(f"ติดหน้า verify ระหว่างเปิดสินค้า: {cur}", "WARN")
                break
            shop_id, item_id, _ = parse_item_id(cur)
            if shop_id and item_id and self.captured["pdp"] is not None:
                return cur
            self.page.wait_for_timeout(50)
        return self.page.url

    def reload_pdp(self):
        self.captured["pdp"] = None
        self.captured["pdp_ts"] = 0.0
        log("รีโหลดหน้า PDP รับราคา/สต็อก Flash Sale ...", "FIRE")
        # wait_until="commit": กลับมาทันทีที่ server เริ่มส่งหน้าใหม่ ไม่รอ DOM โหลดเสร็จ
        # (ลูปถัดไปจะ poll หาปุ่มเองทุก 50ms แล้วกดทันทีที่ปุ่มขึ้น)
        try:
            # ติดป้ายหน้าเก่า — จะได้รู้ว่าหน้าใหม่มาแทนแล้วหรือยัง (กันกดปุ่มบนหน้าเก่าที่กำลังถูกแทนที่)
            self.page.evaluate("() => { window.__botOldDoc = 1; }")
        except PlaywrightError:
            pass
        self._reload_pending = True
        self.page.reload(wait_until="commit")
        self.page_loaded_at = time.time()

    def wait_stock_after_reload(self, model_id, timeout_s=900.0):
        """หลังรีโหลดตอนถึงเวลา: ดูสต็อกจากข้อมูลสินค้าที่หน้าใหม่เพิ่งได้ ถ้ายังหมด → รีโหลดซ้ำทันที (ไม่กดปุ่มจาง)
        วนจนเห็นว่ามีของ หรือครบ timeout_s"""
        t0 = time.time()
        n = 0
        while True:
            item = get_item(self.captured.get("pdp"))
            if item and in_stock(item, model_id or "0"):
                if n:
                    log(f"★ ของเข้าแล้ว หลังรีโหลดซ้ำ {n} ครั้ง ({time.time() - t0:.1f} วิ) — กดซื้อ ★", "FIRE")
                return True
            if time.time() - t0 > timeout_s:
                log(f"FAIL: รีโหลดซ้ำ {n} ครั้งใน {timeout_s:.0f} วิ ยังขึ้นว่าสินค้าหมด — ไม่กดซื้อ", "FAIL")
                return False
            n += 1
            if n == 1 or n % 10 == 0:
                log(f"ข้อมูลล่าสุดยังขึ้นว่าสินค้าหมด → รีโหลดซ้ำทันที (ครั้งที่ {n})", "WARN")
            self.reload_pdp() if n <= 1 else self._quiet_reload_pdp()
            if not self.wait_new_doc(timeout_s=15.0):
                continue

    def _quiet_reload_pdp(self):
        self.captured["pdp"] = None
        self.captured["pdp_ts"] = 0.0
        try:
            self.page.evaluate("() => { window.__botOldDoc = 1; }")
        except PlaywrightError:
            pass
        self._reload_pending = True
        try:
            self.page.reload(wait_until="commit")
        except PlaywrightError:
            pass
        self.page_loaded_at = time.time()

    def _is_old_doc(self):
        """True = หน้ายังไม่พร้อมให้กด: หน้าเก่ายังอยู่ หรือหน้าใหม่ยังไม่ได้ข้อมูลสินค้า
        (วัดจริง: หน้าใหม่โชว์ปุ่ม 'ซื้อสินค้า' ก่อนสคริปต์พร้อม ~2 วิ — คลิกช่วงนั้นหายเงียบ)"""
        if getattr(self, "_reload_pending", False) and self.captured.get("pdp") is None:
            return True
        try:
            return bool(self.page.evaluate("() => !!window.__botOldDoc"))
        except PlaywrightError:
            return True  # กำลังเปลี่ยนหน้า

    def wait_new_doc(self, timeout_s=10.0):
        """รอจนหน้าใหม่ (หลัง reload_pdp) มาแทนหน้าเก่าจริง ๆ"""
        if not getattr(self, "_reload_pending", False):
            return True
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            if not self._is_old_doc():
                self._reload_pending = False
                waited = int((time.time() - t0) * 1000)
                if waited >= 20:
                    log(f"รอหน้าใหม่โหลดข้อมูลสินค้า {waited} ms ก่อนกดซื้อ (กันคลิกหาย)", "NET")
                return True
            self.page.wait_for_timeout(10)
        log("หน้าใหม่ยังไม่มาแทนหน้าเก่าหลังรีโหลด — ไม่กดบนหน้าเก่า", "ERR")
        return False

    def fetch_pdp(self, shop_id, item_id, tries=2, prefer_captured=False):
        if prefer_captured and self.captured["pdp"] is not None:
            return self.captured["pdp"]
        for _ in range(tries):
            try:
                res = self.page.evaluate(PDP_FETCH_JS, {"shopId": shop_id, "itemId": item_id})
                if res.get("ok") and isinstance(res.get("data"), dict) and get_item(res["data"]):
                    return res["data"]
            except Exception:
                break
            time.sleep(0.4)
        return self.captured["pdp"]

    # ---------------- Countdown (Time.is / NTP Sync) ---------------- #
    def wait_until_flash_time(self, target_ts, lead_ms=0, use_code=None, fire_msg=None):
        """เปิดหน้าสินค้าค้างไว้แล้วนับถอยหลังจนถึงเวลา Flash Sale (ความแม่นระดับ ms)"""
        fire_ts = target_ts - (lead_ms / 1000.0)
        target_dt = datetime.fromtimestamp(target_ts, TH)
        fire_dt = datetime.fromtimestamp(fire_ts, TH)
        log(
            f"เปิดหน้าสินค้าค้างไว้รอ Flash Sale เวลา {target_dt:%Y-%m-%d %H:%M:%S.%f}"[:-3]
            + f" (ยิงจริง {fire_dt:%H:%M:%S.%f}"[:-3]
            + f" | lead={lead_ms}ms)",
            "WAIT",
        )
        log("ระหว่างรอ คุณสามารถตรวจ/เลือกรุ่นหรือโค้ดบนหน้าเบราว์เซอร์ได้ตามปกติ", "INFO")

        last_print_sec = None
        resynced = False
        self.armed = None
        self.armed_ready = False
        arm_enabled = use_code is not None
        armed_once = False
        verified = False
        while True:
            rem = fire_ts - self.synced_now()
            if rem <= 0:
                break

            # ซิงก์เวลาซ้ำ ~20 วิก่อนยิง (นาฬิกาเครื่องอาจเลื่อนระหว่างรอนาน ๆ)
            if not resynced and rem <= 20 and getattr(self, "auto_resync", True):
                resynced = True
                old = self.time_offset
                new = sync_clock_offset(None, samples=8, label="ซิงก์ซ้ำก่อนยิง:")
                if new != 0.0:
                    global CLOCK_OFFSET
                    self.time_offset = new
                    CLOCK_OFFSET = new
                    log(f"ปรับเวลาเพิ่ม {(new - old) * 1000:+.1f} ms จากตอนเริ่มรัน", "TIME")
                continue

            # ~3 วิก่อนยิง: หาปุ่มแล้ววางเมาส์ค้างไว้
            if arm_enabled and not armed_once and rem <= 3.0:
                armed_once = True
                a = self.arm_buy_button(use_code=use_code)
                if a:
                    log(f"วางเมาส์รอบนปุ่ม '{a['found']['text']}' แล้ว — ถึงเวลาจะคลิกทันที", "UI")
                else:
                    log("ยังหาปุ่มซื้อไม่เจอ — ถึงเวลาจะหาแล้วกดตามปกติ", "WARN")
                continue

            # ~0.25 วิก่อนยิง: เช็กซ้ำว่าใต้เมาส์ยังเป็นปุ่มเดิม (ถ้าไม่ใช่ เล็งใหม่)
            if arm_enabled and armed_once and not verified and rem <= 0.25:
                verified = True
                ok = self.armed_still_valid()
                if not ok:
                    ok = bool(self.arm_buy_button(use_code=use_code)) and self.armed_still_valid()
                self.armed_ready = ok
                continue

            # ช่วงสุดท้าย (< 0.5 วินาที): sleep ทีละ 1ms จนเหลือ 5ms
            # แล้ววนเช็กเวลาแบบไม่หลับ (busy-wait) → ยิงคลาดเคลื่อน < 0.1 ms ทุกครั้ง
            if rem <= 0.5:
                if rem > 0.005:
                    time.sleep(0.001)
                    continue
                while fire_ts - self.synced_now() > 0:
                    pass
                break

            sec_left = int(rem)
            should_log = (
                (sec_left <= 15 and sec_left != last_print_sec)
                or (15 < sec_left <= 60 and sec_left % 5 == 0 and sec_left != last_print_sec)
                or (sec_left > 60 and sec_left % 15 == 0 and sec_left != last_print_sec)
            )
            if should_log:
                last_print_sec = sec_left
                now_dt = datetime.fromtimestamp(self.synced_now(), TH)
                mm, ss = divmod(sec_left, 60)
                hh, mm = divmod(mm, 60)
                rem_str = f"{hh:02d}:{mm:02d}:{ss:02d}" if hh else f"{mm:02d}:{ss:02d}"
                log(f"นับถอยหลังเหลือ {rem_str} (เวลาจริง {now_dt:%H:%M:%S})", "TIME")

            # ใช้ wait_for_timeout สั้น ๆ เพื่อให้หน้าเบราว์เซอร์ยังโต้ตอบได้ไม่ค้าง
            sleep_ms = min(250, max(30, int((rem - 0.45) * 1000)))
            self.page.wait_for_timeout(sleep_ms)

        actual_dt = datetime.fromtimestamp(self.synced_now(), TH)
        if fire_msg:
            log(f"{fire_msg} ({actual_dt:%H:%M:%S.%f}"[:-3] + ")", "FIRE")
        else:
            log(f"★ ถึงเวลาแล้ว! ({actual_dt:%H:%M:%S.%f}"[:-3] + ") ยิงซื้อทันที ★", "FIRE")
            beep(2)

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
        last_state, last_log = None, 0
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
                    self.reload_pdp()
                    self.page.wait_for_timeout(1200)
                    data = self.captured.get("pdp")
                    item = get_item(data) if data else {}
                else:
                    time.sleep(1.2)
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
                if dump and data:
                    with open("pdp_dump.json", "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=1)
            if stock:
                return True, item
            if time.time() - last_log > 10:
                last_log = time.time()
                log(f"ยังไม่พร้อม... (elapsed {int(time.time() - start_ts)}s)", "WAIT")
            self.page.wait_for_timeout(min(poll_ms, 1000))

    # ---------------- UI actions ---------------- #
    def _click_found(self, texts, anchor_texts=None, pick="top", label="",
                     exclude_texts=None, match_mode="exact", fast=False,
                     require_anchor=False):
        try:
            found = self.page.evaluate(FIND_BUTTON_JS, {
                "texts": texts,
                "anchorTexts": anchor_texts or [],
                "excludeTexts": exclude_texts or [],
                "matchMode": match_mode,
                "pick": pick,
                "requireAnchor": require_anchor,
            })
        except Exception:
            # หน้ากำลังโหลด/เปลี่ยนหน้า (execution context ถูกทำลาย) — ผู้เรียกจะลองใหม่เอง
            return False
        if not found:
            return False
        try:
            x = found["x"] + random.uniform(-3, 3)
            y = found["y"] + random.uniform(-2, 2)
            self.page.mouse.move(x, y, steps=random.randint(2, 4) if fast else random.randint(6, 10))
            if not fast:
                self.page.wait_for_timeout(random.randint(40, 90))
            # หน้ายังโหลดอยู่ → layout อาจขยับหลังวัดตำแหน่ง: เช็กว่าใต้เมาส์ยังเป็นปุ่มเดิม
            # ถ้าไม่ใช่ ไม่กด (กันกดโดนปุ่มอื่น) แล้วให้ผู้เรียกลองใหม่รอบถัดไป
            still_there = self.page.evaluate(
                "([x, y]) => { const e = document.elementFromPoint(x, y);"
                " return !!(e && e.closest('[data-bot-target]')); }", [x, y])
            if not still_there:
                return False
            self.page.mouse.click(x, y)
        except Exception as e:
            log(f"คลิกปุ่ม {label} ไม่สำเร็จ: {e}", "WARN")
            return False
        log(f"กดแล้ว: '{found['text']}' (เลือกแบบ {found['how']}, "
            f"ปุ่มที่ตรง {found['count']} ปุ่ม)", "OK")
        return True

    def _on_request(self, req):
        # จดเวลาที่หน้าเว็บ "ส่งคำขอข้อมูลสินค้า" ออกจากเครื่อง (เวลาจริงที่ซิงก์แล้ว)
        try:
            if "/api/v4/pdp/get_pc" in req.url and self.pdp_req_ts is None:
                self.pdp_req_ts = now = self.synced_now()
                sale = getattr(self, "sale_ts", None)
                start = getattr(self, "early_reload_ts", None)
                if sale and start:
                    d = (now - sale) * 1000
                    when = f"หลังเวลาขาย {d:.0f} ms ✅" if d >= 0 else f"ก่อนเวลาขาย {-d:.0f} ms ⚠️"
                    log(f"หน้าใหม่ขอข้อมูลสินค้าตอน {datetime.fromtimestamp(now, TH):%H:%M:%S.%f}"[:-3]
                        + f" = {(now - start) * 1000:.0f} ms หลังเริ่มรีโหลด ({when})", "NET")
        except Exception:
            pass

    def open_extra_tabs(self, n, url):
        """เปิดหน้าสินค้าเพิ่ม n แท็บไว้ก่อนเวลาขาย (ใช้แค่แข่งกันรีโหลด)"""
        self.extra_tabs = []
        for _ in range(n):
            pg = self.ctx.new_page()
            pg.set_default_timeout(30000)
            if self.block_media:  # ให้ทุกแท็บโหลดเบาเท่าแท็บหลัก
                try:
                    cdp = self.ctx.new_cdp_session(pg)
                    cdp.send("Network.enable")
                    cdp.send("Network.setBlockedURLs", {"urls": MEDIA_URL_PATTERNS})
                except PlaywrightError:
                    pass
            try:
                pg.goto(url, wait_until="domcontentloaded")
            except PlaywrightError as e:
                log(f"เปิดแท็บเพิ่มไม่สำเร็จ: {e}", "WARN")
            self.extra_tabs.append(pg)
        try:
            self.page.bring_to_front()
        except PlaywrightError:
            pass
        log(f"เปิดหน้าสินค้าเพิ่ม {n} แท็บ (รวม {n + 1} แท็บ)", "OK")

    def early_reload_multi(self, target_ts, leads):
        """หลายแท็บรีโหลดคนละเวลา (leads = ms ก่อนเวลาขาย)
        แท็บที่ชนะ = แท็บแรกที่ 'ได้ข้อมูลสินค้าที่ขอหลังเวลาขาย' (ได้สต็อกจริงตอนเปิดขาย + หน้าพร้อมรับคลิก)
        จากนั้นสลับ self.page ไปแท็บนั้น ปิดแท็บอื่น แล้วให้ flow ปกติเลือกรุ่น/กดซื้อต่อ
        (ไม่กดในแท็บที่ยังไม่ได้ข้อมูล — กันคลิกหายแบบ v3)"""
        main = self.page
        pages = [main] + list(getattr(self, "extra_tabs", []))
        leads = sorted(leads, reverse=True)[:len(pages)]
        tabs = [{"no": i + 1, "page": pg, "lead": ld, "reload_at": None, "req": None, "data": None}
                for i, (pg, ld) in enumerate(zip(pages, leads))]

        def watch(t):
            def on_resp(resp):
                try:
                    if "/api/v4/pdp/get_pc" not in resp.url or t["reload_at"] is None or t["data"] is not None:
                        return
                    st = resp.request.timing.get("startTime", -1)
                    ts = (st / 1000.0 + self.time_offset) if st and st > 0 else self.synced_now()
                    if ts < t["reload_at"] - 0.05:
                        return  # คำขอจากก่อนรีโหลด
                    j = resp.json()
                    if not get_item(j):
                        return
                    t["req"], t["data"], t["got_at"] = ts, j, time.time()
                except Exception:
                    pass
            return on_resp
        for t in tabs:
            t["handler"] = watch(t)
            t["page"].on("response", t["handler"])

        def trigger(t):
            t["req"] = t["data"] = None
            t["reload_at"] = self.synced_now()
            try:
                t["page"].evaluate("() => { window.__botOldDoc = 1; setTimeout(() => location.reload(), 0); }")
            except PlaywrightError:
                pass
            log(f"แท็บ {t['no']}: รีโหลด ({t['lead']} ms ก่อนเวลาขาย)", "FIRE")

        plan = ", ".join(f"แท็บ{t['no']}={t['lead']}ms" for t in tabs)
        log(f"โหมดหลายแท็บ: รีโหลดก่อนเวลาขาย {plan}", "INFO")
        self.wait_until_flash_time(target_ts, lead_ms=tabs[0]["lead"], fire_msg="เริ่มรีโหลดหลายแท็บ")
        for t in tabs:
            fire = target_ts - t["lead"] / 1000.0
            while fire - self.synced_now() > 0.004:
                time.sleep(0.001)
            while fire - self.synced_now() > 0:
                pass
            trigger(t)
        while target_ts - self.synced_now() > 0.004:
            time.sleep(0.001)
        while target_ts - self.synced_now() > 0:
            pass
        now_dt = datetime.fromtimestamp(self.synced_now(), TH)
        log(f"★ ถึงเวลาแล้ว! ({now_dt:%H:%M:%S.%f}"[:-3] + ") รอแท็บแรกที่ได้ข้อมูลหลังเวลาขาย ★", "FIRE")
        beep(2)

        winner = None
        deadline = time.time() + 12.0
        while winner is None and time.time() < deadline:
            ok = [t for t in tabs if t["data"] is not None and t["req"] >= target_ts]
            if ok:
                winner = min(ok, key=lambda t: t["got_at"])
                break
            stale = [t for t in tabs if t["data"] is not None and t["req"] < target_ts]
            if len(stale) == len(tabs):
                last = max(tabs, key=lambda t: t["req"])
                log("ทุกแท็บได้ข้อมูลก่อนเวลาขาย → รีโหลดแท็บล่าสุดซ้ำทันที (รอบหน้าลด --reload-lead-ms)", "WARN")
                last["lead"] = 0
                trigger(last)
            main.wait_for_timeout(5)
        for t in tabs:
            if t["req"] is not None:
                d = (t["req"] - target_ts) * 1000
                when = f"หลังเวลาขาย {d:.0f} ms" if d >= 0 else f"ก่อนเวลาขาย {-d:.0f} ms"
                log(f"แท็บ {t['no']} (lead {t['lead']}): ขอข้อมูลสินค้า {(t['req'] - t['reload_at']) * 1000:.0f} ms "
                    f"หลังรีโหลด ({when})", "NET")
        for t in tabs:
            try:
                t["page"].remove_listener("response", t["handler"])
            except Exception:
                pass
        if not winner:
            log("ไม่มีแท็บไหนได้ข้อมูลสินค้าหลังเวลาขายภายใน 12 วิ", "FAIL")
            self.page = main
            return False
        log(f"แท็บ {winner['no']} (รีโหลดก่อน {winner['lead']} ms) ได้ข้อมูลก่อน → ใช้แท็บนี้กดซื้อ", "OK")
        pg = winner["page"]
        if pg is not main:
            self._bind_page(pg)
            self.page = pg
        self.captured["pdp"] = winner["data"]
        self.captured["pdp_ts"] = winner["got_at"]
        self._reload_pending = False
        self.armed = None
        self.armed_ready = False
        try:
            pg.bring_to_front()
        except PlaywrightError:
            pass
        for t in tabs:  # ปิดแท็บอื่น (รวมแท็บหลักถ้าแพ้) ลดภาระเครื่อง/คำขอ
            if t is not winner:
                try:
                    t["page"].close()
                except PlaywrightError:
                    pass
        self.extra_tabs = []
        return True

    def calibrate_reload_lead(self, fire_ts, samples=4, margin_ms=60):
        """--reload-lead-ms auto: ก่อนเวลาขาย ~45 วิ ลองรีโหลดหน้าสินค้า samples ครั้ง
        วัดเวลา 'เริ่มรีโหลด → หน้าใหม่ขอข้อมูลสินค้า' แล้วตั้ง lead = ค่าที่เร็วที่สุด − margin_ms
        (ใช้ค่าเร็วสุด เพื่อให้คำขอข้อมูลจริงออกหลังเวลาขายเสมอ ถ้าออกก่อน = เห็นของหมด ต้องรีโหลดซ้ำ ~2 วิ)"""
        default = 1800
        while fire_ts - self.synced_now() > 50:
            self.page.wait_for_timeout(500)
        if fire_ts - self.synced_now() < 15:
            log(f"เหลือเวลาไม่พอวัดความเร็วรีโหลด → ใช้ lead {default} ms", "WARN")
            return default
        got = {}

        def on_resp(resp):
            try:
                if "/api/v4/pdp/get_pc" not in resp.url or got.get("t0") is None or got.get("req"):
                    return
                st = resp.request.timing.get("startTime", -1)
                ts = (st / 1000.0 + self.time_offset) if st and st > 0 else self.synced_now()
                if ts >= got["t0"]:
                    got["req"] = ts
            except Exception:
                pass
        self.page.on("response", on_resp)
        vals = []
        try:
            for _ in range(samples):
                if fire_ts - self.synced_now() < 12:
                    break
                got.clear()
                got["t0"] = self.synced_now()
                try:
                    self.page.reload(wait_until="commit")
                except PlaywrightError:
                    continue
                end = time.time() + 8
                while not got.get("req") and time.time() < end:
                    self.page.wait_for_timeout(10)
                if got.get("req"):
                    vals.append((got["req"] - got["t0"]) * 1000)
                self.page.wait_for_timeout(1200)
        finally:
            try:
                self.page.remove_listener("response", on_resp)
            except Exception:
                pass
        if not vals:
            log(f"วัดความเร็วรีโหลดไม่ได้ → ใช้ lead {default} ms", "WARN")
            return default
        lead = int(min(vals) - margin_ms)
        lead = max(800, min(3000, lead))
        log("วัดความเร็วรีโหลด: " + ", ".join(f"{v:.0f}" for v in vals)
            + f" ms → ตั้ง --reload-lead-ms {lead} (เร็วสุด − {margin_ms} ms)", "TIME")
        return lead

    def early_reload_until(self, target_ts, reload_lead_ms, use_code, model_id, model_name):
        """รีโหลดก่อนเวลา reload_lead_ms แล้วเตรียมปุ่มให้พร้อมกดตรงเวลา
        คืน True = ต้องรีโหลดซ้ำตอนถึงเวลา (หน้าใหม่ได้ข้อมูลก่อนเวลาขาย และปุ่มยังกดไม่ได้)"""
        if not getattr(self, "_req_listener", False):
            self.page.on("request", self._on_request)
            self._req_listener = True
        self.wait_until_flash_time(target_ts, lead_ms=reload_lead_ms,
                                   fire_msg=f"รีโหลดล่วงหน้า {reload_lead_ms} ms ก่อนเวลาขาย")
        self.pdp_req_ts = None
        self.sale_ts = target_ts
        self.early_reload_ts = self.synced_now()
        self.reload_pdp()

        # ระหว่างหน้าโหลด (ก่อนเวลาขาย): เลือกรุ่น แล้ววางเมาส์รอบนปุ่มซื้อทันทีที่ปุ่มกดได้
        self.armed = None
        self.armed_ready = False
        model_ok = not model_name
        while True:
            rem = target_ts - self.synced_now()
            if rem <= 0.03:
                break
            try:
                if self._is_old_doc():
                    pass  # หน้าเก่ายังอยู่ — อย่าเลือกรุ่น/วางเมาส์บนหน้าที่กำลังถูกแทน
                elif not model_ok:
                    model_ok = self.select_model_ui(model_id, model_name, fast=True, quiet=True)
                elif not self.armed:
                    a = self.arm_buy_button(use_code=use_code)
                    if a:
                        log(f"หน้าใหม่พร้อม — วางเมาส์รอบนปุ่ม '{a['found']['text']}' แล้ว", "UI")
            except PlaywrightError:
                pass
            if rem > 0.08:
                self.page.wait_for_timeout(30)
            else:
                time.sleep(0.001)
        if self.armed:
            # ต้องยังเลือกรุ่นไว้อยู่ (หน้าอาจ re-render แล้วรีเซ็ตการเลือก) และใต้เมาส์ยังเป็นปุ่มเดิม
            self.armed_ready = self.armed_still_valid() and self.variant_selected(model_name)
        while target_ts - self.synced_now() > 0:
            pass
        now_dt = datetime.fromtimestamp(self.synced_now(), TH)
        log(f"★ ถึงเวลาแล้ว! ({now_dt:%H:%M:%S.%f}"[:-3] + ") ยิงซื้อทันที ★", "FIRE")
        beep(2)

        req = self.pdp_req_ts
        if self.armed_ready:
            return False
        if req is not None and req < target_ts:
            lead_ok = int((req - self.early_reload_ts) * 1000) - 100
            log("หน้าใหม่ได้ข้อมูลก่อนเวลาขาย และปุ่มยังกดไม่ได้ → รีโหลดซ้ำทันที "
                f"(รอบหน้าลองใส่ --reload-lead-ms {max(lead_ok, 0)})", "WARN")
            self.early_reload_ts = None
            return True
        log("หน้าใหม่กำลังโหลดข้อมูลหลังเวลาขาย → กดทันทีที่ปุ่มขึ้น", "INFO")
        return False


    # ---------------- Pre-arm: วางเมาส์รอบนปุ่มไว้ก่อนถึงเวลา ---------------- #
    def arm_buy_button(self, use_code=True):
        """หาปุ่มซื้อแล้ววางเมาส์ค้างไว้ (ยังไม่คลิก) — ถึงเวลาจะเหลือแค่คลิก"""
        probes = []
        if use_code:
            probes.append({"texts": BUY_WITH_CODE_TEXTS, "anchorTexts": ADD_TO_CART_TEXTS,
                           "excludeTexts": EXCLUDE_CART_TEXTS, "matchMode": "contains",
                           "pick": "top", "requireAnchor": True})
        probes.append({"texts": BUY_NOW_TEXTS, "anchorTexts": ADD_TO_CART_TEXTS,
                       "excludeTexts": EXCLUDE_CART_TEXTS, "matchMode": "prefix",
                       "pick": "top"})
        self.armed = None
        for arg in probes:
            try:
                found = self.page.evaluate(FIND_BUTTON_JS, arg)
            except PlaywrightError:
                return None
            if found:
                x = found["x"] + random.uniform(-3, 3)
                y = found["y"] + random.uniform(-2, 2)
                try:
                    self.page.mouse.move(x, y, steps=3)
                except PlaywrightError:
                    return None
                self.armed = {"x": x, "y": y, "found": found}
                return self.armed
        return None

    def armed_still_valid(self):
        """เช็กว่าใต้เมาส์ยังเป็นปุ่มที่เล็งไว้ (หน้าไม่ขยับ/ไม่ถูกรีเฟรช)"""
        a = getattr(self, "armed", None)
        if not a:
            return False
        try:
            return bool(self.page.evaluate(
                "([x, y]) => { const e = document.elementFromPoint(x, y);"
                " return !!(e && e.closest('[data-bot-target]')); }", [a["x"], a["y"]]))
        except PlaywrightError:
            return False

    def click_buy_now(self, fast=True, allow_plain=True, use_code=True):
        """กด 'ซื้อโดยใช้โค้ด' ก่อน; ถ้าไม่มีและ allow_plain=True ค่อยกด 'ซื้อสินค้า'
        ถูกเรียกซ้ำทุก 50ms จนกว่าปุ่มจะขึ้น — log เฉพาะตอนกดได้ (ใน _click_found)"""
        if use_code and self._click_found(
            BUY_WITH_CODE_TEXTS,
            anchor_texts=ADD_TO_CART_TEXTS,
            pick="top",
            label="ซื้อโดยใช้โค้ด",
            exclude_texts=EXCLUDE_CART_TEXTS,
            match_mode="contains",
            fast=fast,
            require_anchor=True,  # ต้องเป็นปุ่มของสินค้าหลัก (คู่กับ เพิ่มไปยังรถเข็น)
        ):
            return True
        if not allow_plain:
            return False
        if self._click_found(
            BUY_NOW_TEXTS,
            anchor_texts=ADD_TO_CART_TEXTS,
            pick="top",
            label="Buy Now",
            exclude_texts=EXCLUDE_CART_TEXTS,
            match_mode="prefix",
            fast=fast,
        ):
            return True
        return False

    def _wait_payment_selected(self, arg, timeout_s):
        """poll ทุก 30ms ว่าวิธีชำระเงินถูกเลือกติดแล้วหรือยัง (แทนการ sleep 600ms ตายตัว)"""
        end = time.time() + timeout_s
        while time.time() < end:
            self.page.wait_for_timeout(30)
            try:
                check = self.page.evaluate(FIND_BUTTON_JS, arg)
            except Exception:
                check = None
            if check and check.get("selected"):
                return check
        return None

    def select_payment_qr(self):
        """คืน (ok, clicked_at): clicked_at = เวลาที่คลิกเปลี่ยนวิธีชำระเงิน (0.0 = ไม่ได้คลิก
        เพราะเลือกไว้แล้ว) — ใช้รอ checkout/get รอบใหม่ก่อนกดสั่งซื้อ"""
        log("เลือกวิธีชำระเงิน: QR พร้อมเพย์ ...", "UI")
        arg = {
            "texts": QR_PAYMENT_TEXTS,
            "anchorTexts": [],
            "excludeTexts": [],
            "matchMode": "contains",
            "pick": "top",
        }
        deadline = time.time() + 10
        change_clicked = False
        last_pos = None
        header_seen_at = None
        while time.time() < deadline:
            path = urlparse(self.page.url).path
            if not ("checkout" in path or "buy-now" in path):
                log(f"ออกจากหน้า checkout ระหว่างเลือกวิธีชำระเงิน ({self.page.url}) — ยกเลิก", "ERR")
                return False, 0.0
            try:
                found = self.page.evaluate(FIND_BUTTON_JS, arg)
            except Exception:
                found = None

            if found:
                if found.get("selected"):
                    log(f"วิธีชำระเงิน '{found['text']}' ถูกเลือกอยู่แล้ว", "OK")
                    return True, 0.0
                # หลังกด 'เปลี่ยน' หน้าต่างเลือกวิธีชำระเงินอาจกำลังเลื่อน/ขยาย (animation)
                # → รอให้ตำแหน่งปุ่มนิ่ง 2 รอบติด (~30ms) ก่อนคลิก แทนการรอ 600ms ตายตัว
                pos = (round(found["x"]), round(found["y"]))
                if change_clicked and pos != last_pos:
                    last_pos = pos
                    self.page.wait_for_timeout(30)
                    continue
                clicked_at = time.time()
                self._mouse_click(found["x"], found["y"], fast=True)
                log(f"คลิกเลือกวิธีชำระเงิน: '{found['text']}'", "OK")
                check = self._wait_payment_selected(arg, 0.6)
                if check:
                    log(f"ยืนยันเลือก '{check['text']}' สำเร็จ "
                        f"({(time.time() - clicked_at) * 1000:.0f} ms หลังคลิก)", "OK")
                    return True, clicked_at
                try:
                    self.page.evaluate(FIND_BUTTON_JS, {**arg, "clickDirect": True})
                except Exception:
                    pass
                clicked_at = time.time()
                if self._wait_payment_selected(arg, 0.6):
                    log("ยืนยันเลือก QR สำเร็จ (คลิกแบบ direct)", "OK")
                else:
                    log("ยังยืนยันไม่ได้ว่า QR ถูกเลือก — ไปต่อแบบเดียวกับ v3", "WARN")
                return True, clicked_at

            if not change_clicked:
                try:
                    chg = self.page.evaluate(FIND_PAYMENT_CHANGE_JS)
                except Exception:
                    chg = None
                if chg and chg.get("header"):
                    if header_seen_at is None:
                        header_seen_at = time.time()
                    # ให้ส่วนชำระเงินโหลดครบก่อน (QR ที่เลือกไว้แล้วมักโผล่ตามหัวข้อมาทีหลัง):
                    # กด 'เปลี่ยน' เฉพาะเมื่อเห็นหัวข้อมาแล้ว ≥0.5 วิ และได้ checkout/get แล้ว
                    # (หรือเห็นหัวข้อมาแล้ว ≥1.5 วิ) และยังไม่เจอ QR
                    since = time.time() - header_seen_at
                    settled = (since >= 0.5 and self.captured.get("checkout_get") is not None) or since >= 1.5
                    if settled and chg.get("x") is not None:
                        log(f"กด '{chg['text']}' ของวิธีชำระเงิน (ห่างหัวข้อ {chg.get('dy')}px) "
                            "เพื่อเปิดรายการ ...", "UI")
                        self._mouse_click(chg["x"], chg["y"], fast=True)
                        change_clicked = True
                        continue

            self.page.wait_for_timeout(30)

        log("ไม่พบตัวเลือก 'QR พร้อมเพย์' บนหน้า checkout — ยกเลิกไม่สั่งซื้อ", "ERR")
        return False, 0.0

    def wait_checkout_data(self, after_ts=0.0, timeout_s=1.0):
        """รอ response /api/v4/checkout/get (ที่ได้หลัง after_ts) ก่อนกด Place Order
        — หน้าเว็บคำนวณราคาใหม่หลังเปลี่ยนวิธีชำระเงิน ถ้ากดก่อนผลกลับมาอาจโดนปฏิเสธ"""
        end = time.time() + timeout_s
        while True:
            if (self.captured.get("checkout_get") is not None
                    and self.captured.get("checkout_get_ts", 0.0) >= after_ts):
                return True
            path = urlparse(self.page.url).path
            if not ("checkout" in path or "buy-now" in path):
                return False  # ถูกดีดออกจาก checkout → ผู้เรียกตรวจ path และรายงานเอง (ไม่ต้องรอจนหมดเวลา)
            if time.time() >= end:
                break
            self.page.wait_for_timeout(10)
        log(f"ไม่เห็น response checkout/get ภายใน {timeout_s * 1000:.0f} ms — ไปต่อ", "WARN")
        return False

    def check_max_price(self, max_price):
        """ตรวจราคารวมในหน้า checkout เพื่อกัน Flash Sale หมดแล้วดีดกลับเป็นราคาเต็ม"""
        if not max_price or max_price <= 0:
            return True

        # วิธีที่ 1: อ่านจาก response /api/v4/checkout/get ที่ดักไว้
        deadline = time.time() + 4.0
        total_baht = None
        while time.time() < deadline:
            cg = self.captured.get("checkout_get")
            if isinstance(cg, dict):
                cpd = cg.get("checkout_price_data") or {}
                raw = cpd.get("total_payable") or cpd.get("merchandise_subtotal")
                if isinstance(raw, (int, float)) and raw > 0:
                    total_baht = raw / PRICE_DIVISOR
                    break
            self.page.wait_for_timeout(20)

        # วิธีที่ 2: อ่านจากข้อความหน้าเว็บ
        if total_baht is None:
            try:
                txt = self.page.evaluate(PAGE_TEXT_JS)
                # ข้อความหน้าเว็บผ่าน NFKC แล้ว → pattern ต้อง NFKC ด้วย (ไม่งั้นคำที่มี "ำ" ไม่ match)
                pat = unicodedata.normalize("NFKC", r"(?:ยอดชำระเงินทั้งหมด|ยอดคำสั่งซื้อทั้งหมด|Total Payment)\D*฿\s*([\d,]+(?:\.\d+)?)")
                m = re.search(pat, txt)
                if m:
                    total_baht = float(m.group(1).replace(",", ""))
            except Exception:
                pass

        if total_baht is None:
            log("อ่านราคารวมในหน้า checkout ไม่ได้ — ยกเลิกเพื่อความปลอดภัย (เนื่องจากตั้ง --max-price ไว้)", "ERR")
            return False

        log(f"ราคารวมหน้า checkout = ฿{total_baht:,.2f} (เพดานที่ตั้งไว้ ฿{max_price:,.2f})", "INFO")
        if total_baht > max_price:
            log(f"ราคาเกินเพดาน ฿{max_price:,.2f} (Flash Sale อาจหมดแล้ว) → ยกเลิก ไม่กดสั่งซื้อ!", "ERR")
            return False
        log("ราคาอยู่ในเงื่อนไข Flash Sale — ไปต่อ!", "OK")
        return True

    def verify_checkout(self, title, model_name):
        need = []
        t = unicodedata.normalize("NFKC", re.sub(r"\s+", " ", title or "").strip())
        if t:
            need.append(("ชื่อสินค้า", t[:20]))
        if model_name:
            mn = unicodedata.normalize("NFKC", re.sub(r"\s+", " ", model_name).strip())
            need.append(("variant", mn))
        if not need:
            return True
        deadline = time.time() + 10
        missing = need
        while time.time() < deadline:
            # หน้าตะกร้าก็มีชื่อสินค้า → ต้องตรวจเฉพาะตอนยังอยู่หน้า checkout จริง
            cur = urlparse(self.page.url).path
            if not ("checkout" in cur or "buy-now" in cur):
                log(f"หน้า checkout ถูกดีดกลับไป {self.page.url} ก่อนตรวจสินค้าเสร็จ — ไม่สั่งซื้อ", "ERR")
                self.explain_bounce()
                return False
            try:
                text = self.page.evaluate(PAGE_TEXT_JS)
            except Exception:
                text = ""
            missing = [(k, v) for k, v in need if v not in text]
            if not missing:
                log("หน้า checkout ตรงกับสินค้าที่ตั้งใจซื้อ: "
                    + ", ".join(f"{k}='{v}'" for k, v in need), "OK")
                return True
            self.page.wait_for_timeout(25)
        log("หน้า checkout ไม่ตรงกับสินค้าที่ตั้งใจซื้อ — ไม่พบ "
            + ", ".join(f"{k}='{v}'" for k, v in missing) + " → ยกเลิก ไม่กดสั่งซื้อ", "ERR")
        return False

    def verify_checkout_order(self, item_id, model_id, qty, title, model_name):
        self.wait_checkout_data()
        lines = self.checkout_lines()
        if not lines:
            # หน้าที่โหลดช้ายังมีเวลาตรวจข้อความและรับข้อมูล checkout เพิ่ม
            if not self.verify_checkout(title, model_name):
                return False
            self.wait_checkout_data()
            lines = self.checkout_lines()
        if not lines:
            log("อ่านสินค้าและจำนวนจาก checkout/get ไม่ได้ — ยกเลิก ไม่สั่งซื้อ", "ERR")
            return False
        desc = ", ".join(f"item {i} model {m} x{q}" for i, m, q in lines)
        if len(lines) != 1 or lines[0][0] != str(item_id):
            log(f"สินค้าใน checkout ไม่ตรงกับที่เลือก ({desc}) — ยกเลิก ไม่สั่งซื้อ", "ERR")
            return False
        _, actual_model, actual_qty = lines[0]
        if str(actual_qty) != str(qty):
            log(f"จำนวนใน checkout ไม่ตรง ({desc}, ต้องการ x{qty}) — ยกเลิก ไม่สั่งซื้อ", "ERR")
            return False
        if model_id and actual_model:
            if actual_model != str(model_id):
                log(f"รุ่นใน checkout ไม่ตรง ({desc}, ต้องการ model {model_id}) — ยกเลิก ไม่สั่งซื้อ", "ERR")
                return False
        elif not self.verify_checkout(title, model_name):
            return False
        if not any(p in urlparse(self.page.url).path for p in ("checkout", "buy-now")):
            self.explain_bounce()
            return False
        log(f"checkout มีเฉพาะสินค้าที่จะซื้อ: {desc}", "OK")
        return True

    def wait_checkout(self, qty=1, timeout_ms=30000, fast_cart=False, cart_delay_ms=0):
        """รอ checkout โดยกดปุ่มในตะกร้าเมื่อโหลดข้อมูลและบันทึกการเลือกเสร็จ

        fast_cart=True: ข้ามการรอ API และจำนวนที่ติ๊ก — กด 'สั่งสินค้า' ทันทีที่ปุ่มขึ้น
        และกดซ้ำทุก 300ms ถ้ายังไม่ไป (ใช้เมื่อตะกร้าว่าง ไม่มีของอื่นค้าง)"""
        deadline = time.monotonic() + timeout_ms / 1000
        retry_s = 0.3 if fast_cart else 1.5
        cart_seen_at = None
        last_cart_click = 0.0
        cart_probe = {"texts": CART_CHECKOUT_TEXTS, "anchorTexts": [],
                      "excludeTexts": EXCLUDE_CART_TEXTS, "matchMode": "prefix", "pick": "last"}
        on_cart = lambda p: p in CART_PAGE_PATHS  # noqa: E731
        while time.monotonic() < deadline:
            url = self.page.url
            path = urlparse(url).path

            if "/verify/" in path:
                log(f"โดน Shopee Risk Control บล็อก! url={url}", "ERR")
                return False

            if any(m in path for m in ("checkout", "buy-now")):
                # ไม่รอหน้าโหลด — ขั้นถัดไป (verify / Place Order) จะรอปุ่มเอง
                self._mark("checkout_seen")
                log(f"ถึงหน้า checkout ({path})", "OK")
                return True

            if on_cart(path):
                now = time.monotonic()
                if cart_seen_at is None:
                    cart_seen_at = now
                    self._mark("cart_seen")
                    log("เข้าหน้า /cart → กด 'สั่งสินค้า' เมื่อปุ่มขึ้น" if fast_cart else
                        "เข้าหน้า /cart → รอข้อมูลตะกร้าพร้อมก่อนกด 'สั่งสินค้า'", "FIRE")
                # เพิ่งกดไป → รอหน้าเปลี่ยน retry_s ก่อนกดซ้ำ (เช็ก URL ทุก 10ms)
                if last_cart_click and now - last_cart_click < retry_s:
                    self.page.wait_for_timeout(10)
                    continue
                elapsed_ms = (now - cart_seen_at) * 1000
                if (not fast_cart and not self._cart_ready()) or elapsed_ms < cart_delay_ms:
                    self.page.wait_for_timeout(10)
                    continue
                # รอปุ่ม + ตรวจจำนวนที่ติ๊กในหน้าเว็บทีเดียว (ตะกร้าติ๊กเกิน qty = abort)
                # ตรวจ API ซ้ำก่อนคลิก เผื่อมี cart/update เริ่มระหว่างที่รอปุ่ม
                remain_ms = max(1, int((deadline - now) * 1000))
                st, info = self._wait_click(
                    [cart_probe], timeout_ms=min(500, remain_ms), expect_path=on_cart, label="Cart Checkout",
                    cart={"maxSelected": max(qty, 1), "fast": bool(fast_cart),
                          "elapsedMs": elapsed_ms},
                    can_click=None if fast_cart else self._cart_ready,
                    click_ready_cart=(not fast_cart and not last_cart_click
                                      and (not self.safe_cart
                                           or (not urlparse(url).query
                                               and self._cart_results.get(CART_UPDATE_PATH) is True))),
                )
                if st == "abort" and info and info.get("abort") == "cart_overflow":
                    if not fast_cart and not self._cart_ready():
                        continue
                    log(f"ตะกร้าติ๊กไว้ {info.get('count')} สินค้า (มากกว่าที่จะซื้อ) — "
                        "มีสินค้าอื่นถูกเลือกอยู่ → ยกเลิก ไม่กดสั่ง", "ERR")
                    return False
                if st == "clicked":
                    if (info.get("cartCount") is not None and info["cartCount"] < 0
                            and last_cart_click == 0.0 and not fast_cart):
                        log("อ่านจำนวนสินค้าที่ติ๊กในตะกร้าไม่ได้ — กดต่อ "
                            "(หน้า checkout จะถูกตรวจชื่อสินค้าอีกชั้น)", "WARN")
                    last_cart_click = time.monotonic()
                    self._mark("cart_click")
                    cc = info.get("cartCount")
                    log(f"กด 'สั่งสินค้า' ในตะกร้าแล้ว "
                        f"({(last_cart_click - cart_seen_at) * 1000:.0f} ms หลังเข้า /cart, "
                        f"ติ๊กไว้ {cc if cc is not None and cc >= 0 else '?'} สินค้า)", "OK")
                elif st in ("nav", "error"):
                    self.page.wait_for_timeout(10)
                continue
            self.page.wait_for_timeout(10)
        if cart_seen_at is not None and not fast_cart and not self._cart_ready():
            log("หมดเวลารอ cart/get หรือ cart/update ให้ตะกร้าพร้อม — ไม่กดสั่งสินค้า", "ERR")
        return False

    def click_place_order(self, dry_run=False, after_ts=0.0, ready_button=None):
        if dry_run:
            log("DRY-RUN: ข้ามการกด Place Order", "WARN")
            return True
        # ต้องได้ผลคำนวณราคาจาก checkout/get ก่อน (หลังเปลี่ยนวิธีชำระเงิน ถ้ามี)
        self.wait_checkout_data(after_ts=after_ts, timeout_s=1.0)
        log("กด Place Order (สั่งสินค้า) ...", "UI")
        on_checkout = lambda p: ("checkout" in p or "buy-now" in p)  # noqa: E731
        url = self.page.url
        if ready_button and url == ready_button["href"] and on_checkout(urlparse(url).path):
            # ปุ่มที่หาไว้ล่วงหน้า: ตรวจว่าตรงกลางพิกัดยังเป็นปุ่มเดิมก่อนคลิก ไม่ตรง = หาปุ่มใหม่ด้านล่าง
            x, y = ready_button["x"], ready_button["y"]
            try:
                same = self.page.evaluate(HIT_TEST_JS, [x, y])
            except PlaywrightError:
                same = False
            if same:
                try:
                    self._place_click_tried = True
                    self.page.mouse.click(x, y)
                    self._mark("place_click")
                    log(f"กดแล้ว: '{ready_button['text']}'", "OK")
                    return True
                except PlaywrightError as e:
                    log(f"คลิกปุ่ม Place Order ไม่สำเร็จ: {e} — หาปุ่มใหม่", "WARN")
            else:
                log("ปุ่ม Place Order ที่หาไว้ขยับหรือถูกวาดใหม่ — หาปุ่มใหม่ก่อนกด", "WARN")
        deadline = time.time() + 10
        while time.time() < deadline:
            remain_ms = max(50, int((deadline - time.time()) * 1000))
            st, info = self._wait_click([PLACE_ORDER_PROBE], timeout_ms=min(1000, remain_ms),
                                        expect_path=on_checkout, label="Place Order")
            if st == "clicked":
                self._mark("place_click")
                return True
            if st in ("abort", "nav") and not on_checkout(urlparse(self.page.url).path):
                log(f"ออกจากหน้า checkout ก่อนกด Place Order ({self.page.url}) — ไม่กด", "ERR")
                self.explain_bounce()
                return False
            if st != "timeout":
                self.page.wait_for_timeout(10)
        log("ไม่พบปุ่ม Place Order ที่กดได้", "ERR")
        return False

    # ---------------- Diagnostics: หาสาเหตุที่หน้า checkout เด้งกลับ /cart ---------------- #
    def diag_on(self):
        """เริ่มบันทึก [DIAG]: การเปลี่ยนหน้า, request ที่ล้มเหลว (ไม่นับรูป/ฟอนต์),
        API ฝั่ง cart/checkout/payment ที่ตอบ error — เปิดเฉพาะเมื่อใส่ --diag
        (อ่าน body ของ API ระหว่างทาง ซึ่งบล็อกลูปหลักของ sync Playwright → ช่วงกดซื้อช้าลงเล็กน้อย)"""
        if getattr(self, "_diag", False):
            return
        self._diag = True
        self._diag_n = 0
        try:
            self.page.on("framenavigated", self._diag_nav)
            self.page.on("requestfailed", self._diag_failed)
            self.page.on("response", self._diag_resp)
        except Exception:
            pass

    def _diag_log(self, msg):
        self._diag_n = getattr(self, "_diag_n", 0) + 1
        if self._diag_n <= 40:
            log(msg, "DIAG")

    def _diag_nav(self, frame):
        try:
            if frame == self.page.main_frame:
                u = urlparse(frame.url)
                self._diag_log(f"เปลี่ยนหน้า → {u.path}{('?' + u.query[:80]) if u.query else ''}")
        except Exception:
            pass

    def _diag_failed(self, req):
        try:
            if req.resource_type in ("image", "media", "font"):
                return
            fail = req.failure or ""
            self._diag_log(f"request ล้มเหลว [{req.resource_type}] {req.url[:140]} ({fail})")
        except Exception:
            pass

    def _diag_resp(self, resp):
        try:
            path = urlparse(resp.url).path
            if not path.startswith("/api/"):
                return
            if path == CHECKOUT_DATA_PATH:
                return  # อ่านและบันทึกจาก _on_response ครั้งเดียว
            if path in (CART_GET_PATH, CART_UPDATE_PATH):
                if resp.request in self._cart_pending or self._cart_latest.get(path) is resp.request:
                    return  # บันทึกจาก _on_response เมื่ออ่านผลได้แล้ว
            # เบราว์เซอร์อ่านผลพวกนี้เองอยู่แล้ว ตัวบอทใช้เฉพาะสถานะ HTTP ในล็อก
            if resp.status >= 400 or path in DIAG_HTTP_ONLY_PATHS:
                self._diag_log(f"API {path} → HTTP {resp.status}")
                return
            if any(k in path for k in ("/checkout", "/cart", "/pay", "/order", "/address")):
                try:
                    j = resp.json()
                except Exception:
                    # หน้าเปลี่ยนก่อนอ่าน body ได้ (มักเป็น call สุดท้ายก่อนถูกดีด) → บันทึกชื่อไว้
                    self._diag_log(f"API {path} → HTTP {resp.status} (อ่าน body ไม่ได้ หน้าเปลี่ยนไปแล้ว)")
                    return
                if isinstance(j, dict) and j.get("error") not in (None, 0, "0", ""):
                    self._diag_log(f"API {path} → error={j.get('error')} "
                                   f"{(j.get('error_msg') or j.get('msg') or '')!s:.120}")
                else:
                    self._diag_log(f"API {path} → ok")
        except Exception:
            pass

    def log_bounce_message(self):
        """หลังถูกดีดกลับ: อ่านข้อความแจ้งเตือน/ป๊อปอัปบนหน้าใหม่ (ถ้ามี) เพื่อดูสาเหตุ"""
        js = r"""() => {
          const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
          const sel = '[role="alert"],[role="dialog"],[class*="toast"],[class*="Toast"],[class*="modal"],'
                    + '[class*="Modal"],[class*="popup"],[class*="Popup"],[class*="alert"],[class*="Alert"]';
          const out = [];
          for (const el of document.querySelectorAll(sel)) {
            const r = el.getBoundingClientRect();
            const t = norm(el.innerText);
            if (r.width > 0 && r.height > 0 && t && t.length <= 300 && !out.includes(t)) out.push(t);
          }
          return out.slice(0, 5);
        }"""
        # รอบที่ยังลองใหม่ได้รอสั้น ๆ (BOUNCE_MSG_WAIT_S) เพื่อกลับไปกดต่อเร็ว; รอบสุดท้ายรอ 1.5 วิ
        end = time.time() + self._bounce_msg_wait_s
        while time.time() < end:
            try:
                msgs = self.page.evaluate(js)
            except Exception:
                msgs = []
            if msgs:
                for m in msgs:
                    log(f"ข้อความบนหน้า: {m}", "DIAG")
                return
            self.page.wait_for_timeout(50)
        log("ไม่เห็นข้อความแจ้งเตือนบนหน้า", "DIAG")

    def explain_bounce(self):
        cg = self.captured.get("checkout_get")
        if isinstance(cg, dict) and cg.get("error"):
            log(f"สาเหตุที่น่าจะใช่: checkout/get ตอบ error={cg.get('error')} "
                f"{(cg.get('error_msg') or cg.get('msg') or '')!s:.120}", "ERR")
        elif self._diag:
            log("Shopee ดีดกลับไปหน้าตะกร้าเอง (บอทไม่ได้กดอะไร) — ดูบรรทัด [DIAG] ด้านบนเพื่อหาสาเหตุ", "ERR")
        else:
            log("Shopee ดีดกลับไปหน้าตะกร้าเอง (บอทไม่ได้กดอะไร) — รันใหม่พร้อม --diag เพื่อดูสาเหตุ", "ERR")
        self.log_bounce_message()

    def log_timing(self):
        m = self.marks
        if "buy_click" not in m:
            return

        def seg(a, b):
            return f"{(m[b] - m[a]) * 1000:.0f} ms" if a in m and b in m else "-"

        last = max(m.values())
        parts = []
        if "fire" in m:
            # ช่วงนี้รวมการรีโหลดหน้าสินค้า + รอปุ่มซื้อกดได้ (ไม่รวมช่วงรอ poll ก่อนเจอของเข้า)
            parts.append(f"{self.fire_label}→กดซื้อ " + seg("fire", "buy_click"))
        base = "round_start" if "round_start" in m else "buy_click"
        if base == "round_start":
            parts.append(f"ถูกดีดกลับตะกร้า {self.bounces} ครั้ง (เสียไป {seg('buy_click', 'round_start')})")
            parts.append("รอบสุดท้าย→ถึง /cart " + seg(base, "cart_seen"))
        else:
            parts.append("กดซื้อ→ถึง /cart " + seg(base, "cart_seen"))
        parts.append("/cart→กดสั่งสินค้า " + seg("cart_seen", "cart_click"))
        parts.append("→ถึง /checkout " + (seg("cart_click", "checkout_seen") if "cart_click" in m
                                          else seg(base, "checkout_seen")))
        parts.append("ตรวจสินค้า/ราคา/ชำระเงิน " + seg("checkout_seen", "checks_done"))
        parts.append("→กด Place Order " + seg("checks_done", "place_click"))
        parts.append(f"รวมจากกดซื้อ {(last - m['buy_click']) * 1000:.0f} ms")
        if "fire" in m:
            parts.append(f"รวมจาก{self.fire_label} {(last - m['fire']) * 1000:.0f} ms")
        log(" | ".join(parts), "TIMING")

    def detect_success(self, timeout_ms=30000):
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            url = self.page.url
            if "/verify/" in urlparse(url).path:
                return f"blocked url={url}"
            if urlparse(url).path in CART_PAGE_PATHS:
                # ไม่กดซ้ำ: อาจสั่งซื้อไปแล้วหรือไม่ก็ได้ — ให้ผู้ใช้ตรวจเอง
                log("หลังกด Place Order ถูกพากลับหน้าตะกร้า — ไม่กดซ้ำ "
                    "(ตรวจในแอป Shopee ว่ามีคำสั่งซื้อหรือไม่)", "ERR")
                self.explain_bounce()
                return f"bounced url={url}"
            for marker in SUCCESS_MARKERS:
                if marker in url:
                    return f"success url={url} order_id={self._extract_order_id()}"
            try:
                txt = self.page.evaluate(PAGE_TEXT_JS)
                if any(unicodedata.normalize("NFKC", m) in txt for m in QR_PAGE_TEXT_MARKERS) \
                        and "/checkout" not in urlparse(url).path:
                    return f"success (QR ready) url={url} order_id={self._extract_order_id()}"
            except Exception:
                pass
            self.page.wait_for_timeout(250)
        return f"uncertain url={self.page.url}"

    def _extract_order_id(self):
        try:
            txt = self.page.evaluate("() => document.body ? document.body.innerText : ''")
            m = re.search(r"(\d{15,})", txt)
            return m.group(1) if m else ""
        except Exception:
            return ""

    def wait_select_model(self, model_id, model_name, timeout_s=5.0):
        """รอปุ่ม variant ขึ้น (หน้าอาจยังโหลดไม่เสร็จ) แล้วเลือกทันที — poll ทุก 50ms"""
        if not model_name:
            return True
        name = re.sub(r"\s+", " ", model_name).strip()
        arg = {"texts": [name], "anchorTexts": [], "excludeTexts": [],
               "matchMode": "exact", "pick": "top"}
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            try:
                if self.page.evaluate(FIND_BUTTON_JS, arg):
                    return self.select_model_ui(model_id, model_name, fast=True)
            except PlaywrightError:
                pass  # หน้ากำลังโหลด
            self.page.wait_for_timeout(25)
        log(f"ไม่พบปุ่ม variant '{name}' ภายใน {timeout_s:.0f} วิ", "ERR")
        return False

    def variant_selected(self, model_name):
        """เช็กว่ารุ่นที่ต้องการถูกเลือกอยู่บนหน้าตอนนี้ (ไม่คลิกอะไร)"""
        if not model_name:
            return True
        name = re.sub(r"\s+", " ", model_name).strip()
        try:
            found = self.page.evaluate(FIND_BUTTON_JS, {
                "texts": [name], "anchorTexts": [], "excludeTexts": [],
                "matchMode": "exact", "pick": "top"})
        except Exception:
            return False
        return bool(found and found.get("selected"))

    def select_model_ui(self, model_id, model_name, fast=False, quiet=False):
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
                if not quiet:
                    log(f"ไม่พบปุ่ม variant '{name}' ที่กดได้", "ERR")
                return False

            if found.get("selected"):
                if not quiet:
                    log(f"variant '{name}' ถูกเลือกอยู่แล้ว", "OK")
                return True

            if attempt <= 2:
                self._mouse_click(found["x"], found["y"], fast=fast)
                log(f"คลิกเลือก variant '{name}' (รอบที่ {attempt})", "UI")
            else:
                self.page.evaluate(FIND_BUTTON_JS, {**arg, "clickDirect": True})
                log(f"คลิกเลือก variant '{name}' แบบ direct (รอบที่ {attempt})", "UI")

            # เช็กว่าเลือกติดแล้วทุก 25ms (สูงสุด 350ms) แทนการรอ 350ms เต็ม
            vt = time.time()
            while time.time() - vt < 0.35:
                self.page.wait_for_timeout(25)
                try:
                    check = self.page.evaluate(FIND_BUTTON_JS, arg)
                except Exception:
                    check = None
                if check and check.get("selected"):
                    log(f"ยืนยันเลือก variant '{name}' สำเร็จ!", "OK")
                    return True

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

    # ---------------- main flow ---------------- #
    def buy(self, url, qty, model_id, model_name, poll_ms, dry_run, dump, timeout_s,
            payment="", at_time="", lead_ms=0, reload_at_flash=False, reload_lead_ms=0, max_price=0.0,
            use_code=True, fast_cart=False, cart_delay_ms=0, diag=False, from_cart=False):
        # 1) เปิดหน้าสินค้า (รองรับลิงก์สั้น s.shopee.co.th) ครั้งเดียว
        final_url = self.resolve_and_open_pdp(url)
        shop_id, item_id, url_model = parse_item_id(final_url)
        if model_id in ("0", 0, None):
            model_id = ""
        if url_model and not model_id:
            model_id = url_model
        if not shop_id or not item_id:
            log(f"parse URL ไม่สำเร็จ: {final_url}", "ERR")
            return False

        if not self.is_logged_in():
            log("ยังไม่ได้ login! รัน `login` ก่อน", "WARN")

        data = self.fetch_pdp(shop_id, item_id, prefer_captured=True)
        item = get_item(data) if data else {}
        title = item.get("title") or item.get("name") or ""
        log(f"สินค้า: {title[:100]}", "INFO")
        if item.get("price"):
            log(f"ราคาปัจจุบัน: {fmt_price(item.get('price'))}", "INFO")

        fs = flash_info(item)
        if fs.get("present") and fs.get("starts_at"):
            fs_dt = datetime.fromtimestamp(fs["starts_at"], TH)
            log(
                f"ตรวจพบ Flash Sale ({fs.get('source')}): เริ่ม {fs_dt:%Y-%m-%d %H:%M:%S} "
                f"ราคา={fmt_price(fs.get('price'))}",
                "FLASH",
            )

        models = get_models(item)
        if models:
            log("variants: " + ", ".join(
                f"{m['model_id']}={m['name']!r}" for m in models[:12]), "INFO")
        if not model_id and len(models) == 1:
            model_id = str(models[0]["model_id"])
            log(f"variant เดียว → model_id={model_id}", "OK")
        if model_id and not model_name and len(models) > 1:
            for m in models:
                if str(m["model_id"]) == str(model_id) and m["name"]:
                    model_name = m["name"]
                    log(f"model_id={model_id} → variant '{model_name}'", "OK")
                    break
        if model_id and models and not any(str(m["model_id"]) == str(model_id) for m in models):
            log(f"ไม่พบ --model {model_id} ในสินค้านี้ — รุ่นที่มี: " + ", ".join(
                f"{m['model_id']}={m['name']!r}" for m in models), "ERR")
            return False
        if dump and data:
            with open("pdp_dump.json", "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            log("dump → pdp_dump.json", "OK")

        # 2) คำนวณเวลาเป้าหมาย Flash Sale (ถ้าตั้ง --at)
        target_ts = None
        if at_time:
            if at_time.lower() == "auto":
                if fs.get("present") and fs.get("starts_at"):
                    target_ts = float(fs["starts_at"])
                else:
                    log("ไม่พบเวลา Flash Sale อัตโนมัติในข้อมูลสินค้า — กรุณาระบุเวลาเอง เช่น --at 12:00:00", "ERR")
                    return False
            else:
                target_ts = parse_target_time(at_time, self.synced_now())

        # กรณีมีหลาย variant แต่ยังไม่ระบุรุ่น
        if len(models) > 1 and not model_name:
            if target_ts is not None:
                log("สินค้ามีหลาย variant และไม่ได้ใส่ --model-name → กรุณาคลิกเลือกรุ่นบนหน้าเบราว์เซอร์ที่เปิดค้างไว้ก่อนถึงเวลา!", "WARN")
            else:
                log("สินค้ามีหลาย variant — ใส่ --model หรือ --model-name (หรือใช้ --at เพื่อเปิดหน้าค้างไว้เลือกรุ่นเอง)", "ERR")
                return False

        if from_cart:
            # โหมดเริ่มจากตะกร้า: ติ๊กสินค้านี้ไว้ในตะกร้าล่วงหน้า แล้วตอนยิงกด 'สั่งสินค้า' ทันที
            # (ข้ามหน้าสินค้า + add_to_cart + cart/update ของรายการใหม่ — วัดจริง ~0.9-1.1 วิ ถึงปุ่มยืนยัน)
            if not self.stage_cart(item_id, model_name, qty):
                log("FAIL: เตรียมตะกร้าไม่สำเร็จ (ต้องมีสินค้านี้ในตะกร้าและติ๊กไว้รายการเดียว)", "FAIL")
                return False
            if target_ts is not None:
                self.wait_until_flash_time(target_ts, lead_ms=lead_ms, use_code=None)
                self._set_fire(target_ts - lead_ms / 1000.0 - self.time_offset, "ถึงเวลายิง")
            else:
                self._set_fire(time.time(), "เริ่มยิง")
            if not urlparse(self.page.url).path in CART_PAGE_PATHS:
                log("FAIL: หน้าไม่ได้อยู่ที่ตะกร้าแล้วตอนยิง", "FAIL")
                return False
            self.captured["checkout_get"] = None
            self._checkout_round_at = 0.0
            self._place_click_tried = False
            self.bounces = 0
            return self._after_buy_click(item_id, model_id, qty, title, model_name, payment, max_price,
                                         dry_run, fast_cart, cart_delay_ms, diag)

        # 3) โหมด Flash Sale: เปิดหน้าค้างไว้ เตรียมเลือกรุ่น + จำนวน แล้วนับถอยหลังตามเวลาที่ซิงก์
        if target_ts is not None:
            if model_name:
                self.wait_select_model(model_id, model_name, timeout_s=15.0)
            self.set_quantity_ui(qty)

            do_reload = False
            if str(reload_lead_ms).strip().lower() == "auto":
                reload_lead_ms = str(self.calibrate_reload_lead(target_ts - lead_ms / 1000.0))
            leads = [int(x) for x in str(reload_lead_ms).split(",") if x.strip()] if reload_lead_ms else []
            if len(leads) > 1:
                self.open_extra_tabs(len(leads) - 1, url)
                if not self.early_reload_multi(target_ts - lead_ms / 1000.0, leads):
                    return False
                reload_at_flash = True
            elif leads and leads[0] > 0:
                reload_lead_ms = leads[0]
                do_reload = self.early_reload_until(target_ts - lead_ms / 1000.0, leads[0],
                                                    use_code, model_id, model_name)
                reload_at_flash = True  # ไม่ต้องให้ลูปกดซื้อรีโหลดเพิ่มเอง
            else:
                self.wait_until_flash_time(target_ts, lead_ms=lead_ms,
                                           use_code=None if reload_at_flash else use_code)
                do_reload = reload_at_flash
                # ถ้าปุ่มยังกดไม่ได้ตอนถึงเวลา (เช่น ก่อนเวลาสินค้ายังหมด/ปุ่มจาง) → รีโหลดเองทันที
                if not reload_at_flash and not getattr(self, "armed_ready", False):
                    log("ปุ่มซื้อยังกดไม่ได้ตอนถึงเวลา → รีโหลดหน้าทันที (อัตโนมัติ)", "WARN")
                    do_reload = reload_at_flash = True
            # เวลายิงตามนาฬิกาเครื่อง (คำนวณหลังรอ เผื่อซิงก์เวลาซ้ำระหว่างรอ)
            self._set_fire(target_ts - lead_ms / 1000.0 - self.time_offset, "ถึงเวลายิง")

            if do_reload:
                self.reload_pdp()
                # ไม่รอหน้าโหลดเสร็จ — ไปลูปกดซื้อ (เช็กทุก 50ms) ทันที
                # เลือก variant เฉพาะกรณีระบุรุ่น (หน้าใหม่ยังไม่ได้เลือกไว้)
                if model_name:
                    self.wait_select_model(model_id, model_name, timeout_s=5.0)
                self.set_quantity_ui(qty)
        else:
            # โหมดรอสต็อกเข้า (Restock)
            item0 = get_item(data) if data else {}
            was_in_stock = bool(item0 and in_stock(item0, model_id or "0"))
            ok, item = self.wait_until_in_stock(
                shop_id, item_id, model_id or "0", final_url, poll_ms, timeout_s, dump, initial_data=data
            )
            if not ok:
                return False
            self._set_fire(time.time(), "เจอของเข้า")
            log("★ มีสต็อก! เริ่มยิงซื้อ ★", "FIRE")
            beep()
            if not was_in_stock:
                # หน้าที่เปิดค้างไว้ยังโชว์ "สินค้าหมด" + ปุ่มซื้อเป็นสีจาง (หน้าเว็บไม่อัปเดตเอง)
                # → รีโหลดทันที แล้วกดทันทีที่ปุ่มกดได้ (ไม่รอหน้าโหลดเสร็จ)
                self.reload_pdp()
            if not self.wait_select_model(model_id, model_name):
                log("FAIL: เลือก variant ไม่ได้ — ไม่กดซื้อ", "FAIL")
                return False
            self.set_quantity_ui(qty)

        # 4) กด Buy Now ทันที (ถ้าปุ่มยังไม่พร้อมจะลองซ้ำ และรีโหลดอัตโนมัติ 1 ครั้งหากยังกดไม่ได้)
        self.captured["checkout_get"] = None
        self._cart_pending.clear()
        self._cart_latest.clear()
        self._cart_results.clear()
        self._cart_clean_seen_at = None
        self._cart_reset_at = None
        self._checkout_round_at = 0.0
        self._place_click_tried = False
        self.bounces = 0

        if not self.wait_new_doc():
            return False
        if target_ts is not None and not self.wait_stock_after_reload(model_id, timeout_s=min(timeout_s, 900)):
            return False
        pre_clicked = False
        if target_ts is not None and getattr(self, "armed_ready", False) and self.armed:
            a = self.armed
            t_click = self.synced_now()
            try:
                self.page.mouse.click(a["x"], a["y"])
                pre_clicked = True
                t_click_dt = datetime.fromtimestamp(t_click, TH)
                log(f"กดแล้ว: '{a['found']['text']}' (วางเมาส์รอไว้ — เริ่มคลิก "
                    f"{t_click_dt:%H:%M:%S.%f}"[:-3] + ")", "OK")
            except PlaywrightError:
                pre_clicked = False
            self.armed_ready = False

        if pre_clicked:
            pass
        elif use_code:
            log("กด 'ซื้อโดยใช้โค้ด' ทันทีที่ปุ่มขึ้น (ถ้าไม่มี จะกด 'ซื้อสินค้า' แทน) ...", "FIRE")
        else:
            log("กด 'ซื้อสินค้า' ทันทีที่ปุ่มกดได้ ...", "FIRE")
        # v4: รอปุ่มในหน้าเว็บด้วย MutationObserver แล้วคลิกทันที (1 round-trip ต่อรอบ แทน poll 50ms)
        # ช่วงแรก CODE_BUTTON_GRACE_MS: ถ้าเจอแค่ 'ซื้อสินค้า' ให้รอ 'ซื้อโดยใช้โค้ด' อีกนิด
        # (เฉพาะตอนหน้าเพิ่งเปิด/รีโหลด < 3 วิ ซึ่งปุ่มอาจยัง render ไม่ครบ)
        # ถ้ายังกดไม่ได้ ~1.2 วิ (และหน้าเปิดมานานพอ) → รีโหลด 1 ครั้ง แล้วรอต่อ
        t0 = time.time()
        page_fresh = time.time() - self.page_loaded_at < 3.0
        grace_ms = CODE_BUTTON_GRACE_MS if (use_code and page_fresh) else 0
        plain_seen_at = None
        buy_probes = []
        if use_code:
            buy_probes.append({"texts": BUY_WITH_CODE_TEXTS, "anchorTexts": ADD_TO_CART_TEXTS,
                               "excludeTexts": EXCLUDE_CART_TEXTS, "matchMode": "contains",
                               "pick": "top", "requireAnchor": True})
        buy_probes.append({"texts": BUY_NOW_TEXTS, "anchorTexts": ADD_TO_CART_TEXTS,
                           "excludeTexts": EXCLUDE_CART_TEXTS, "matchMode": "prefix",
                           "pick": "top"})

        def on_pdp(p):
            # ยังอยู่หน้าสินค้าเดิม (path อาจถูกเขียนใหม่เป็นแบบ slug แต่ยังมี item_id เดิม)
            return str(item_id) in p and not p.startswith(("/cart", "/checkout", "/buy-now", "/verify"))

        def model_ready():
            """ห้ามกดซื้อจนกว่ารุ่นที่ต้องการจะถูกเลือกบนหน้า (กันซื้อผิดรุ่นหลังรีโหลด)"""
            if not model_name:
                return True
            if self.variant_selected(model_name):
                return True
            try:
                return self.select_model_ui(model_id, model_name, fast=True, quiet=True)
            except PlaywrightError:
                return False

        def try_buy(chunk_ms):
            nonlocal plain_seen_at
            if not model_ready():
                self.page.wait_for_timeout(10)
                return False
            ago = None if plain_seen_at is None else (time.time() - plain_seen_at) * 1000
            st, info = self._wait_click(
                buy_probes, timeout_ms=chunk_ms, expect_path=on_pdp, label="Buy",
                grace_ms=grace_ms, plain_seen_ago_ms=ago,
                must_selected=model_name or None,  # รุ่นต้องยังถูกเลือกอยู่ ณ วินาทีที่กด
            )
            if st == "clicked":
                return True
            if st == "timeout" and info and info.get("plainSeenMs") is not None and plain_seen_at is None:
                plain_seen_at = time.time() - info["plainSeenMs"] / 1000.0
            if st != "timeout":
                self.page.wait_for_timeout(10)
            return False

        if pre_clicked:
            self.marks["buy_click"] = time.time()
        clicked = pre_clicked
        if not clicked:
            try:
                clicked = try_buy(150)
            except PlaywrightError:
                clicked = False
        reloaded = False

        def page_says_sold_out():
            """โหมดตั้งเวลา: หน้าที่โหลดล่าสุด (หลังรีโหลด) ได้ข้อมูลว่า 'ยังไม่มีของ'
            → หน้านี้จะไม่อัปเดตเอง รอปุ่มต่อก็เสียเวลา ให้ไปจับตาสต็อกแทน"""
            d = self.captured.get("pdp")
            ts = self.captured.get("pdp_ts", 0.0)
            if target_ts is None or not d or ts < self.page_loaded_at or time.time() - ts < 0.3:
                return False
            it = get_item(d)
            return bool(it) and not in_stock(it, model_id or "0")

        # หน้าที่เพิ่งเปิดอาจโหลดนาน (Shopee จริง ~4-5 วิ) → ให้เวลาโหลดก่อน ไม่รีโหลดกลางคัน
        loop_deadline = max(t0 + 4.5, self.page_loaded_at + 12.0)
        while not clicked and time.time() < loop_deadline:
            if page_says_sold_out():
                break
            if (not reloaded and not reload_at_flash and time.time() - t0 > 1.2
                    and time.time() - self.page_loaded_at > 6.0):
                log("ปุ่มซื้อยังไม่พร้อม → รีโหลดหน้า PDP 1 ครั้ง", "WARN")
                self.reload_pdp()
                reloaded = True
                if model_name:
                    vt = time.time()
                    while time.time() - vt < 3.0:
                        try:
                            if self.select_model_ui(model_id, model_name, fast=True):
                                break
                        except PlaywrightError:
                            pass
                        self.page.wait_for_timeout(25)
                self.set_quantity_ui(qty)
            try:
                remain_ms = int((loop_deadline - time.time()) * 1000)
                clicked = try_buy(max(50, min(200, remain_ms)))
            except PlaywrightError:
                clicked = False
                self.page.wait_for_timeout(10)

        if not clicked and target_ts is not None:
            # ถึงเวลาแล้วแต่ยังกดไม่ได้ (ของเข้าช้ากว่าเวลาที่ประกาศ) → จับตาสต็อกต่อแทนการเลิก
            log("ถึงเวลาแล้วแต่ยังไม่มีของ/ปุ่มยังกดไม่ได้ → จับตาสต็อกต่อ แล้วกดทันทีที่ของเข้า "
                "(Ctrl-C เพื่อหยุด)", "WARN")
            ok, _ = self.wait_until_in_stock(shop_id, item_id, model_id or "0", final_url,
                                             poll_ms, timeout_s, dump)
            if ok:
                self._set_fire(time.time(), "เจอของเข้า")
                log("★ มีสต็อก! เริ่มยิงซื้อ ★", "FIRE")
                beep()
                self.reload_pdp()
                if model_name:
                    self.wait_select_model(model_id, model_name)
                self.set_quantity_ui(qty)
                t0 = time.time()
                plain_seen_at = None
                grace_ms = CODE_BUTTON_GRACE_MS if use_code else 0
                loop_deadline = max(t0 + 4.5, self.page_loaded_at + 12.0)
                while not clicked and time.time() < loop_deadline:
                    try:
                        remain_ms = int((loop_deadline - time.time()) * 1000)
                        clicked = try_buy(max(50, min(200, remain_ms)))
                    except PlaywrightError:
                        clicked = False
                        self.page.wait_for_timeout(10)

        if not clicked:
            log("FAIL: กด Buy Now ไม่ได้", "FAIL")
            return False
        return self._after_buy_click(item_id, model_id, qty, title, model_name, payment, max_price,
                                     dry_run, fast_cart, cart_delay_ms, diag)

    def _after_buy_click(self, item_id, model_id, qty, title, model_name, payment, max_price,
                         dry_run, fast_cart, cart_delay_ms, diag):
        """หลังกดซื้อ (หรือเริ่มจากตะกร้า): ตะกร้า → checkout → ตรวจ → Place Order / dry-run"""
        self._mark("buy_click")
        self._dry_run_now = bool(dry_run)
        if dry_run and not getattr(self, "_dry_block", False):
            # dry-run: บล็อก place_order ระดับเครือข่าย — ต่อให้มีอะไรกดปุ่มยืนยัน ก็ไม่มีคำสั่งซื้อออกไป
            def _block_place_order(route):
                if not self._dry_run_now:
                    route.continue_()
                    return
                log("DRY-RUN: บล็อก place_order ที่หน้าเว็บพยายามส่ง (ไม่มีคำสั่งซื้อ)", "ERR")
                route.abort()
            self.page.route(re.compile(r"/api/v4/checkout/place_order"), _block_place_order)
            self._dry_block = True
        if diag:
            self.diag_on()

        # ถูกดีดจาก checkout กลับตะกร้า "ก่อน" กด Place Order → กลับไปกด 'สั่งสินค้า' ใหม่ (ไม่มีออเดอร์ซ้ำ
        # เพราะยังไม่ได้กดสั่งซื้อ) — รอบซ้ำไม่ใช้ --fast-cart และรอตะกร้าอย่างน้อย RETRY_CART_DELAY_MS
        for attempt in range(1, MAX_CART_TRIES + 1):
            first = attempt == 1
            if not first:
                self._start_retry_round(attempt)
            self._bounce_msg_wait_s = BOUNCE_MSG_WAIT_S if attempt < MAX_CART_TRIES else 1.5
            if not self.wait_checkout(qty=qty, fast_cart=fast_cart and first,
                                      timeout_ms=30000 if first else RETRY_CART_TIMEOUT_MS,
                                      cart_delay_ms=(cart_delay_ms if first
                                                     else max(cart_delay_ms, RETRY_CART_DELAY_MS))):
                log("FAIL: ไม่ถึงหน้า checkout", "FAIL")
                self.log_timing()
                return False
            status, ok = self._checkout_round(item_id, model_id, qty, title, model_name,
                                              payment, max_price, dry_run)
            if status == "done":
                return ok
            if status == "bounced" and attempt < MAX_CART_TRIES:
                continue
            if status == "bounced":
                log(f"FAIL: ถูกดีดกลับตะกร้าครบ {MAX_CART_TRIES} รอบ — ไม่สั่งซื้อ", "FAIL")
            self.log_timing()
            return False
        return False


    CART_MARK_ROW_JS = r"""
    ([item, name]) => {
      // หาแถวสินค้านี้ (ลิงก์มี '.<item_id>') ที่มี checkbox เดียว + ข้อความมีชื่อรุ่น → ติด data-bot-stage ที่ label
      const norm = (s) => (s || '').normalize('NFKC').replace(/\s+/g, ' ').trim().toLowerCase();
      document.querySelectorAll('[data-bot-stage]').forEach((e) => e.removeAttribute('data-bot-stage'));
      const re = new RegExp('[.]' + item + '(?:[?/#]|$)');
      const seen = new Set(), out = [];
      for (const a of document.querySelectorAll('a[href]')) {
        let path = a.href; try { path = new URL(a.href).pathname; } catch (e) {}
        if (!re.test(path)) continue;
        let r = a.parentElement;
        for (let i = 0; r && i < 10; i++, r = r.parentElement) {
          const boxes = r.querySelectorAll('input[type="checkbox"]');
          if (boxes.length === 1) { if (!seen.has(r)) { seen.add(r); out.push({r, box: boxes[0]}); } break; }
          if (boxes.length > 1) break;
        }
      }
      const mine = out.filter(({r}) => !name || norm(r.innerText).includes(name));
      if (mine.length !== 1) return {rows: out.length, mine: mine.length};
      const {box} = mine[0];
      (box.closest('label') || box).setAttribute('data-bot-stage', '1');
      return {rows: out.length, mine: 1, checked: box.getAttribute('aria-checked') === 'true' || box.checked};
    }
    """
    CART_STAGE_STATE_JS = r"""() => { const e = document.querySelector('[data-bot-stage]');
      const b = e && (e.matches('input') ? e : e.querySelector('input[type="checkbox"]'));
      return b ? (b.getAttribute('aria-checked') === 'true' || b.checked) : null; }"""

    def stage_cart(self, item_id, model_name, qty):
        """เปิดตะกร้า ติ๊กแถวสินค้านี้ (รุ่น model_name) ให้เป็นรายการเดียวที่ติ๊ก
        ถ้ายังไม่มีในตะกร้า → กด 'เพิ่มไปยังรถเข็น' จากหน้าสินค้า แล้วลองใหม่
        ยืนยันด้วย aria-checked ของแถวนั้น + 'รวม (n สินค้า)' == 1 (checkout ยังตรวจ item/model ซ้ำอีกชั้น)"""
        name = re.sub(r"\s+", " ", model_name or "").strip().lower()
        added = False
        for _ in range(2):
            self._cart_results.clear()
            self.page.goto(BASE + "/cart", wait_until="domcontentloaded")
            end = time.time() + 10
            while time.time() < end and not self._cart_results.get(CART_GET_PATH):
                self.page.wait_for_timeout(50)
            info = {}
            while time.time() < end:
                self.page.wait_for_timeout(250)
                try:
                    info = self.page.evaluate(self.CART_MARK_ROW_JS, [str(item_id), name])
                except PlaywrightError:
                    info = {}
                if info.get("mine") == 1:
                    break
            if info.get("mine") == 1:
                self.page.wait_for_timeout(500)  # ให้หน้าวาดสถานะติ๊กเดิมเสร็จ
                if not self.page.evaluate(self.CART_STAGE_STATE_JS):
                    self.page.locator("[data-bot-stage]").first.click(timeout=3000)
                    t_end = time.time() + 3
                    while time.time() < t_end and not self.page.evaluate(self.CART_STAGE_STATE_JS):
                        self.page.wait_for_timeout(50)
                    self.page.wait_for_timeout(400)
                ticked = self.page.evaluate(self.CART_STAGE_STATE_JS)
                cnt = self.page.evaluate(CART_SELECTED_COUNT_JS)
                if not ticked:
                    log(f"เตรียมตะกร้า: ติ๊กแถว '{model_name or item_id}' ไม่ติด", "ERR")
                    return False
                if cnt != 1:
                    log(f"เตรียมตะกร้า: ติ๊กไว้รวม {cnt} รายการ — ต้องเหลือแค่สินค้านี้ (เอาติ๊กรายการอื่นออกเองก่อน)", "ERR")
                    return False
                log(f"เตรียมตะกร้า: ติ๊ก '{model_name or item_id}' แล้ว — รวมที่ติ๊ก 1 รายการ", "OK")
                self._cart_ready()  # เริ่มนับ 'หน้านิ่ง' ตั้งแต่ตอนนี้ ตอนยิงจะได้กดทันที
                return True
            if info.get("mine", 0) > 1:
                log(f"เตรียมตะกร้า: เจอแถว '{model_name}' มากกว่า 1 แถว — ระบุไม่ได้", "ERR")
                return False
            if added:
                break
            log("ยังไม่มีสินค้านี้ในตะกร้า → กด 'เพิ่มไปยังรถเข็น' จากหน้าสินค้า", "STEP")
            self.page.go_back(wait_until="domcontentloaded")
            if model_name:
                self.wait_select_model(None, model_name, timeout_s=15)
            if qty > 1:
                self.set_quantity_ui(qty)
            if not self._click_found(ADD_TO_CART_TEXTS, label="เพิ่มไปยังรถเข็น", match_mode="exact"):
                return False
            added = True
            self.page.wait_for_timeout(2500)
        log("เตรียมตะกร้า: ไม่เจอแถวสินค้านี้ในตะกร้า", "ERR")
        return False

    def _start_retry_round(self, attempt):
        """เริ่มรอบใหม่หลังถูกดีดกลับตะกร้า: ทิ้งข้อมูล checkout รอบก่อน และจุดจับเวลาของรอบก่อน
        (สถานะ cart/get, cart/update รอบก่อนถูกล้างใน _on_main_nav ตั้งแต่ตอนถูกดีด)"""
        self.bounces = attempt - 1
        log(f"ถูกดีดกลับตะกร้า → กลับไปกด 'สั่งสินค้า' ใหม่ (รอบที่ {attempt}/{MAX_CART_TRIES})", "FIRE")
        self.captured["checkout_get"] = None
        self._checkout_round_at = time.time()
        for k in ("cart_seen", "cart_click", "checkout_seen", "checks_done", "place_click"):
            self.marks.pop(k, None)
        self.marks["round_start"] = time.time()

    def _checkout_round(self, item_id, model_id, qty, title, model_name, payment, max_price, dry_run):
        """หน้า checkout 1 รอบ: ตรวจสินค้า/ราคา/ชำระเงิน แล้วกด Place Order (หรือ dry-run)
        คืน (status, ok): status = done | fail | bounced
        bounced = ถูกดีดกลับตะกร้าก่อนกด Place Order → ผู้เรียกกลับไปกด 'สั่งสินค้า' ใหม่ได้"""
        on_checkout = lambda path: "checkout" in path or "buy-now" in path  # noqa: E731

        def stop(msg=None):
            if self._bounced_to_cart():
                return "bounced", False
            if msg:
                log(msg, "FAIL")
            return "fail", False

        ready_button = None
        ready_checkout_ts = None
        if not payment:
            # ให้หน้าเฝ้าปุ่มไปพร้อมกับที่ Python รับ checkout/get
            # (เดิมข้ามขั้นนี้เมื่อใส่ --max-price หรือไม่ใส่ --model → ต้องหาปุ่มใหม่หลังตรวจ เสีย ~0.4 วิ
            #  ขั้นนี้แค่หาปุ่ม ไม่กด — ยังตรวจสินค้า/จำนวน/ราคาครบก่อนกดเหมือนเดิม)
            status, button = self._wait_click([PLACE_ORDER_PROBE], timeout_ms=850,
                                              expect_path=on_checkout, label="Place Order", click=False)
            lines = self.checkout_lines()
            if status == "ready" and lines and lines[0][1]:
                ready_button = button
                ready_checkout_ts = self.captured["checkout_get_ts"]

        if not self.verify_checkout_order(item_id, model_id, qty, title, model_name):
            return stop()

        if not self.check_max_price(max_price):
            return stop("FAIL: ราคาไม่ตรงเงื่อนไข --max-price — ไม่สั่งซื้อ")

        pay_changed_at = 0.0
        if payment == "qr":
            ok_pay, pay_changed_at = self.select_payment_qr()
            if not ok_pay:
                return stop("FAIL: เลือก QR พร้อมเพย์ ไม่สำเร็จ — ไม่กดสั่งซื้อ")
            # v4: ไม่ sleep 250-450ms แล้ว — click_place_order จะรอ checkout/get รอบใหม่ให้เอง
        self._mark("checks_done")

        if ready_button and (ready_checkout_ts != self.captured["checkout_get_ts"]
                             or ready_button["href"] != self.page.url):
            ready_button = None

        if dry_run:
            # วัดเวลาจนปุ่ม Place Order พร้อมกด (ไม่กดจริง) เพื่อดูว่าช่วงไหนกินเวลา
            self.wait_checkout_data(after_ts=pay_changed_at, timeout_s=1.0)
            if ready_button is not None:
                st = "ready"
            else:
                st, _ = self._wait_click([PLACE_ORDER_PROBE], timeout_ms=5000,
                                         expect_path=on_checkout, label="Place Order", click=False)
            if st == "ready":
                self._mark("place_click")
                log("DRY-RUN: ปุ่ม Place Order พร้อมกดแล้ว (ไม่กดจริง)", "OK")
            # เฝ้าดูต่อ 2 วิ ว่าหน้า checkout ถูกดีดกลับ /cart หรือไม่ (ทดสอบปัญหานี้ได้โดยไม่ต้องซื้อจริง)
            stay_end = time.time() + 2.0
            while time.time() < stay_end:
                cur = urlparse(self.page.url).path
                if not on_checkout(cur):
                    log(f"DRY-RUN: หน้า checkout ถูกดีดกลับไป {self.page.url}", "ERR")
                    self.explain_bounce()
                    return stop()
                self.page.wait_for_timeout(50)
            log("DRY-RUN: อยู่หน้า checkout ได้นิ่ง 2 วิ (ไม่ถูกดีดกลับ)", "OK")
            if st != "ready":
                log("DRY-RUN: ยังไม่พบปุ่ม Place Order ที่พร้อมกด", "FAIL")
                return "fail", False
            log("DRY-RUN: ถึงหน้า checkout ครบทุกขั้นตอนแล้ว (ยังไม่กดสั่งซื้อจริง)", "DONE")
            self.log_timing()
            beep(2)
            return "done", True

        if self.click_place_order(dry_run=False, after_ts=pay_changed_at, ready_button=ready_button):
            self.log_timing()
            res_str = self.detect_success()
            beep(4)
            log("ผลลัพธ์: " + res_str, "DONE")
            return "done", "success" in res_str

        # ลองใหม่ได้เฉพาะกรณียังไม่เคยกด Place Order เลย
        if "place_click" not in self.marks and not self._place_click_tried and self._bounced_to_cart():
            return "bounced", False
        log("FAIL: กดสั่งซื้อไม่สำเร็จ", "FAIL")
        return "fail", False


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Shopee TH Flash-Sale snipe bot (Time.is/NTP Sync)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    lp = sub.add_parser("login", help="login หนึ่งครั้ง (profile ถูกบันทึก)")
    lp.add_argument("--headless", action="store_true")

    b = sub.add_parser("buy", help="เปิดหน้าสินค้าค้างไว้รอ Flash Sale หรือจับตาสต็อก")
    b.add_argument("url")
    b.add_argument("--at", type=str, default="",
                   help="เวลาเริ่ม Flash Sale (เวลาไทย) เช่น 12:00:00, 00:00:00, หรือ auto")
    b.add_argument("--lead-ms", type=int, default=0,
                   help="ยิงก่อนเวลา --at กี่มิลลิวินาที (เช่น 150)")
    b.add_argument("--offset-ms", type=float, default=None,
                   help="กำหนดค่าชดเชยเวลาจาก time.is เอง (ms) ถ้าไม่ใส่จะซิงก์ NTP อัตโนมัติ")
    b.add_argument("--reload", action="store_true",
                   help="รีโหลดหน้าสินค้าทันทีเมื่อถึงเวลา --at (ใช้กรณีปุ่มซื้อยังกดไม่ได้ก่อนถึงเวลา)")
    b.add_argument("--reload-lead-ms", type=str, default="0",
                   help="รีโหลดหน้าสินค้าก่อนเวลา --at กี่ ms (เช่น 1500 หรือ auto = วัดความเร็วรีโหลดจริงก่อนเวลาขาย ~45 วิ แล้วตั้งให้เอง) ให้หน้าใหม่โหลดเสร็จพอดีเวลาขาย "
                        "— ถ้าหน้าใหม่ดึงข้อมูลก่อนเวลาขายและปุ่มยังกดไม่ได้ จะรีโหลดซ้ำทันทีตอนถึงเวลา "
                        "| ใส่หลายค่าคั่นด้วยจุลภาค (เช่น 2100,1900,1700) = เปิดหลายแท็บ รีโหลดคนละเวลา "
                        "ใช้แท็บแรกที่ได้ข้อมูลสินค้าหลังเวลาขาย")
    b.add_argument("--load-media", action="store_true",
                   help="โหลดรูป/วิดีโอ/ฟอนต์ตามปกติ (ค่าเริ่มต้นไม่โหลด เพื่อให้หน้าเร็วขึ้น)")
    b.add_argument("--from-cart", action="store_true",
                   help="เริ่มยิงจากหน้าตะกร้า: ติ๊กสินค้านี้ไว้ล่วงหน้า แล้วตอนถึงเวลา (--at) กด 'สั่งสินค้า' ทันที "
                        "— เร็วสุด (วัดจริง ~0.9-1.1 วิถึงปุ่มยืนยัน) ใช้ได้เมื่อใส่ตะกร้าได้ก่อนเวลาขาย")
    b.add_argument("--quick-cart", action="store_true",
                   help="ทดลอง: กด 'สั่งสินค้า' ทันทีที่ตะกร้าโหลด ไม่รอ cart/update "
                        "(ทดสอบบน Shopee จริงแล้วเด้งกลับตะกร้าทุกรอบ — ไม่แนะนำ)")
    b.add_argument("--fast-cart", action="store_true",
                   help="หน้าตะกร้า: กด 'สั่งสินค้า' ทันทีที่ปุ่มขึ้น โดยข้ามการรอ API และจำนวนที่ติ๊ก "
                        "(ต้องเคลียร์ตะกร้าให้ว่างก่อน)")
    b.add_argument("--cart-delay-ms", type=int, default=0,
                   help="หน้าตะกร้า: รออย่างน้อยกี่ ms หลังเข้า /cart ก่อนกด 'สั่งสินค้า' "
                        "(ค่าเริ่มต้นรอจากสถานะตะกร้า เพิ่มตัวเลือกนี้เพื่อกำหนดเวลารอขั้นต่ำ)")
    b.add_argument("--diag", action="store_true",
                   help="บันทึก [DIAG] การเปลี่ยนหน้า/API ระหว่างกดซื้อ (หาสาเหตุที่ถูกดีดกลับตะกร้า) "
                        "— ช่วงกดซื้อจะช้าลงเล็กน้อย")
    b.add_argument("--no-code", action="store_true",
                   help="ไม่กด 'ซื้อโดยใช้โค้ด' — กด 'ซื้อสินค้า' ธรรมดาทันที")
    b.add_argument("--max-price", type=float, default=0.0,
                   help="เพดานราคาสูงสุด (บาท) กันพลาดซื้อราคาปกติถ้า Flash Sale หมด")
    b.add_argument("--qty", type=int, default=1)
    b.add_argument("--model", type=str, default="0")
    b.add_argument("--model-name", type=str, default="")
    b.add_argument("--payment", type=str, default="", choices=["", "qr"],
                   help="เลือกวิธีชำระเงิน เช่น --payment qr")
    b.add_argument("--poll", type=int, default=500)
    b.add_argument("--timeout", type=int, default=6 * 3600)
    b.add_argument("--dry-run", action="store_true")
    b.add_argument("--dump", action="store_true")
    b.add_argument("--auto-close", action="store_true", help="ปิดเบราว์เซอร์อัตโนมัติหลังทำงานเสร็จ")
    b.add_argument("--headless", action="store_true")

    a = ap.parse_args()

    time_offset = 0.0
    if a.cmd == "buy":
        time_offset = sync_clock_offset(a.offset_ms)
        global CLOCK_OFFSET
        CLOCK_OFFSET = time_offset

        # ตรวจ --at ตั้งแต่ต้น กันพิมพ์ผิด (เช่น 01:6:00 → กลายเป็นพรุ่งนี้)
        if getattr(a, "at", None):
            try:
                now_ts = time.time() + time_offset
                t_ts = parse_target_time(a.at, now_ts)
            except ValueError as e:
                log(str(e), "ERR")
                sys.exit(2)
            t_dt = datetime.fromtimestamp(t_ts, TH)
            n_dt = datetime.fromtimestamp(now_ts, TH)
            wait_s = t_ts - now_ts
            hh, rem = divmod(int(wait_s), 3600)
            mm, ss = divmod(rem, 60)
            log(f"--at '{a.at}' → ยิงเวลา {t_dt:%Y-%m-%d %H:%M:%S} (อีก {hh:02d}:{mm:02d}:{ss:02d})", "TIME")
            if t_dt.date() != n_dt.date():
                log(f"⚠️ เวลาที่ใส่ผ่านไปแล้ววันนี้ → บอทจะรอถึง 'พรุ่งนี้' {t_dt:%H:%M:%S}  "
                    f"ถ้าพิมพ์ผิด กด Ctrl-C แล้วรันใหม่", "WARN")
            elif wait_s > 3 * 3600:
                log(f"⚠️ ต้องรออีกนานกว่า 3 ชั่วโมง — ตรวจว่าใส่เวลาถูกไหม (ใช้รูปแบบ 24 ชม. เช่น 14:00:00)", "WARN")

    # login: โหลดรูปตามปกติ (หน้า login/captcha อาจต้องใช้รูป)
    block_media = a.cmd == "buy" and not getattr(a, "load_media", False)
    bot = ShopeeBot(headless=getattr(a, "headless", False), time_offset=time_offset,
                    block_media=block_media)
    bot.auto_resync = getattr(a, "offset_ms", None) is None
    bot.safe_cart = not getattr(a, "quick_cart", False)
    bot.start()
    try:
        if a.cmd == "login":
            bot.login()
            return
        ok = bot.buy(
            url=a.url,
            qty=a.qty,
            model_id=a.model,
            model_name=a.model_name,
            poll_ms=a.poll,
            dry_run=a.dry_run,
            dump=a.dump,
            timeout_s=a.timeout,
            payment=a.payment,
            at_time=a.at,
            lead_ms=a.lead_ms,
            reload_at_flash=a.reload,
            reload_lead_ms=a.reload_lead_ms,
            max_price=a.max_price,
            use_code=not a.no_code,
            fast_cart=a.fast_cart,
            cart_delay_ms=a.cart_delay_ms,
            from_cart=a.from_cart,
            diag=a.diag,
        )
        if not a.auto_close:
            log("เปิดหน้าเบราว์เซอร์ค้างไว้ — กด Enter ใน Terminal เมื่อต้องการปิด", "INFO")
            try:
                input()
            except EOFError:
                time.sleep(120)
            except KeyboardInterrupt:
                print()  # Ctrl-C = ปิดเบราว์เซอร์ตามปกติ ไม่ต้องแสดง traceback
        sys.exit(0 if ok else 1)
    except KeyboardInterrupt:
        log("หยุดโดยผู้ใช้ (Ctrl-C)", "WARN")
        sys.exit(130)
    except PlaywrightError as e:
        log(f"เบราว์เซอร์ถูกปิดหรือขัดข้อง: {e}", "WARN")
        sys.exit(1)
    finally:
        bot.close()


if __name__ == "__main__":
    main()
