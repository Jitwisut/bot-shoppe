# รายงาน: โปรแกรมกดสินค้า Flash Sale (สายยิง API) — Shopee.co.th

> สินค้าเป้าหมาย: **PlayStation 5 Digital Edition Slim (CFI-2118B01) ประกันศูนย์ Sony ไทย**
> URL: `https://shopee.co.th/product/46638011/28923399272`
> `shop_id = 46638011` · `item_id = 28923399272` · `model_id = 178660548925`
> ราคาปกติ ≈ **21,900 ฿** (raw price `2190000000` ÷ 1e5) · สถานะตอนวิเคราะห์: **สินค้าหมด**

วันที่วิเคราะห์: 10–11 ธ.ค. 2026

---

## 1. สรุปสั้น

- Shopee บังคับ **anti-fraud** ต่อทุก API ซื้อ/ดูข้อมูล — request จาก HTTP client ธรรมดา
  (curl/requests) ถูกตอบ `403 error 90309999` (risk control) เสมอ
- anti-fraud ทำงาน **2 ชั้น** (ยืนยันจากการจับ request จริงใน browser):
  1. **Headers** — Security SDK ของหน้าเว็บ **monkey-patch `window.fetch`** และเติม
     header ลับให้**อัตโนมัติ** เมื่อ fetch จากในหน้าเว็บ:
     `af-ac-enc-dat`, `x-sap-sec`, `x-sap-ri`, `af-ac-enc-sz-token`, `x-sz-sdk-version`
  2. **Body** — ต้องมี `_cft` (fingerprint array 4 ตัวเลข), `device_info.device_sz_fingerprint`
     (token dfp), `checkout_session_id` — **ค่าระดับ device/session (ไม่ใช่ checksum ของ body)**
     จึง **reuse ได้** ระหว่าง request
- **กลยุทธ์ "สายยิง API" (Hybrid In-Browser):**
  - ใช้ browser จริง (Playwright) เพื่อ (a) session ที่ risk control trust (b) ให้ SDK เติม header
  - ติดตั้ง **fetch interceptor** (รันก่อนหน้าเว็บ) ดัก **request + response** ของ
    `/api/v4/checkout/get` → ได้ทั้ง anti-fraud (จาก request) และข้อมูลคำนวณราคา (จาก response)
  - เมื่อมีสต็อก: กด **Buy Now** (ให้หน้าเว็บใส่ตะกร้าผ่าน `web/subcart` ที่ body เข้ารหัส + รัน
    `checkout/get`) → **ประกอบ body `place_order` จากข้อมูลที่ดักได้** → **ยิง `place_order`
    ตรง ๆ** จากในหน้าเว็บ (SDK เติม header ให้) → เร็วกว่าการคลิก และผ่าน anti-fraud
  - Fallback: ถ้าขั้น API ล้มเหลว ย้อนไปคลิกปุ่ม Place Order (UI)

---

## 2. สินค้า & สถานะ (จากการเรียก API จริง)

| ฟิลด์ | ค่า |
|---|---|
| ชื่อ | PlayStation 5 Digital Edition Slim CFI-2118B01 |
| shop_id / item_id | 46638011 / 28923399272 |
| model_id (variant เดียว) | 178660548925 |
| ราคา | raw `2190000000` ≈ 21,900 ฿ |
| `has_stock` / `stock_display` | `false` / `สินค้าหมด` |
| `flash_sale` / `flash_sale_preview` | `null` (ตอนไม่ได้อยู่ใน session flash sale) |

> ฟิลด์ `flash_sale`/`flash_sale_preview` จะมีค่า (พร้อม `start_time`, `end_time`, `price`,
> `stock`, `promotion_id`) เมื่อสินค้าถูกจัดเข้า flash sale — bot อ่านฟิลด์เหล่านี้ถ้ามี
> และ poll `has_stock` ทุก 500ms เพื่อจับตอนสต็อกเปิด

---

## 3. API ที่ค้นพบ (รายละเอียดเต็ม — จับจาก request จริง)

ฐาน URL: `https://shopee.co.th` — ทุก endpoint ต้องการ **session** + **anti-fraud**

### 3.1 ข้อมูลสินค้า + ตาราง Flash Sale
```
GET /api/v4/pdp/get_pc?shop_id={shop_id}&item_id={item_id}
```
Response (ย่อ):
```json
{ "data": { "item": {
    "item_id": 28923399272, "shop_id": 46638011,
    "title": "PlayStation : NEW PS5 ...",
    "price": 2190000000,
    "has_model_with_available_shopee_stock": false,
    "stock_display": "สินค้าหมด",
    "models": [ { "model_id": 178660548925, "price": 2190000000,
                  "has_stock": false, "stock": null } ],
    "flash_sale": null, "flash_sale_preview": null } } }
```
- ฟิลด์สำคัญต่อการ snipe: `item.has_model_with_available_shopee_stock`,
  `item.models[*].has_stock`, `item.flash_sale`/`flash_sale_preview`
- **unit ราคา**: scaled integer (≈ 1e5 ต่อ 1 บาท) → `raw ÷ 100000 ≈ บาท`

### 3.2 หน้า Checkout — ดึงข้อมูล (ราคา/โปร/จัดส่ง)
```
POST /api/v4/checkout/get
Body (ที่หน้าเว็บส่งจริง — จับได้):
{
  "_cft": [1811668587, 2855223167, 1551351196, 238575],   // ← anti-fraud (device/session level)
  "checkout_session_id": "66ecbe77-...-1796922433095",      // ← session id
  "shoporders": [ ... ],                                    // รายการสินค้า
  "selected_payment_channel_data": {},
  "promotion_data": { "platform_vouchers": [], "shop_vouchers": [],
                      "auto_apply_platform_voucher": false, ... },
  "device_info": { "device_id": "", "device_fingerprint": "",
                   "tongdun_blackbox": "", "buyer_payment_info": {},
                   "timezone_offset_in_minutes": 420,
                   "device_sz_fingerprint": "+Qao...==|l8LB... " }  // ← dfp token
}
```
- Response (ตอนมีของ + login) = `currentInfo` ที่หน้าเว็บใช้ประกอบ `place_order`:
  `shoporders`, `shipping_orders` (มี `buyer_address_data`), `checkout_price_data`,
  `order_update_info`, `promotion_data`, `selected_payment_channel_data`, `display_meta_data`

### 3.3 **สร้าง Order (API ซื้อสินค้า)**
```
POST /api/v4/checkout/place_order
Body = ข้อมูลจาก response ของ /checkout/get (pass-through) + anti-fraud + address:
{
  "_cft": [...], "checkout_session_id": "...", "device_info": { ... },   // ← reuse จาก 3.2
  "shoporders": [...], "shipping_orders": [ {..., buyer_address_data: {address_type:0, addressid}} ],
  "checkout_price_data": {...}, "order_update_info": {...},
  "promotion_data": {...}, "selected_payment_channel_data": {...}
}
Headers (SDK เติมเอง): af-ac-enc-dat, x-sap-sec, x-sap-ri, af-ac-enc-sz-token, x-sz-sdk-version
```
- **นี่คือ endpoint ที่ "ซื้อสินค้า"** — สร้าง order จริง

### 3.4 ตะกร้า (subcart) — body เข้ารหัส
```
POST /api/v4/web/subcart     Body: {"data":"pgAPRigAMPkbuaNk..."}   // encrypted payload
```
- body **เข้ารหัส** → ประกอบเองไม่สะดวก → **ใช้ปุ่ม Buy Now ของหน้าเว็บจัดการให้**
  (หน้าเว็บจะเรียก subcart เองด้วย payload ที่ถูกต้อง)

### 3.5 Endpoint อื่น (อ้างอิง)
| Method | Endpoint | หน้าที่ |
|---|---|---|
| GET | `/api/v4/pdp/get_pc` / `get_rw` | ข้อมูลสินค้า + flash sale |
| POST | `/api/v4/checkout/get` | ข้อมูลหน้า checkout |
| POST | `/api/v4/checkout/place_order` | **สร้าง order** |
| POST | `/api/v4/checkout/get_quick` | quick checkout |
| POST | `/api/v4/web/subcart` | ตะกร้า (body เข้ารหัส) |
| GET | `/api/v4/account/address/get_user_address_list` | ที่อยู่ (เลือก addressid) |
| GET | `/api/v4/account/basic/get_payment_info` | ช่องทางชำระเงิน |

---

## 4. Flow การซื้อ (ตามที่ bot ทำงาน)

```
[login 1 ครั้ง → persistent profile ./user-data]
        │
        ▼
ติดตั้ง fetch interceptor (addInitScript, รันก่อนหน้าเว็บ)
        │
        ▼
เปิด PDP (browser จริง)
        │
        ▼
┌────────────────────────────────────────────────────┐
│ POLL ทุก 500ms:  GET /api/v4/pdp/get_pc            │  (in-page, ผ่าน session+SDK)
│   • has_model_with_available_shopee_stock ?        │
│   • models[model_id].has_stock ?                  │
│   • flash_sale / flash_sale_preview (ถ้ามี)        │
│   • ข้อมูลว่าง (risk control) → back off 1.5s     │
└────────────────────────────────────────────────────┘
        │  (★ มีสต็อกแล้ว ★)
        ▼
กด "Buy Now" (UI)
   → หน้าเว็บเรียก web/subcart (ใส่ตะกร้า, body เข้ารหัส)
   → ไปหน้า /checkout
   → หน้าเว็บรัน POST /checkout/get
        • interceptor ดัก REQUEST (_cft, device_info, session)
        • interceptor ดัก RESPONSE (shoporders, shipping_orders, price, ...)
        ▼
ประกอบ body place_order  =  anti-fraud(from req)  +  ข้อมูล(from resp)  +  addressid
        ▼
POST /api/v4/checkout/place_order   (in-page fetch → SDK เติม header ให้)
        │
        ├── สำเร็จ → อ่าน order_id จาก response → DONE
        └── ไม่ผ่าน → fallback: คลิก "Place Order" (UI)
```

**ทำไมเร็วและผ่าน anti-fraud:**
- Header ลับ (`af-ac-enc-dat`, `x-sap-sec`, ...) — SDK เติมให้เองอัตโนมัติ
- Body anti-fraud (`_cft`, `device_sz_fingerprint`, `checkout_session_id`) — ดักมาจาก
  request จริงของหน้าเว็บ (ค่า device/session level, reuse ได้)
- ข้อมูลราคา/สินค้า — ดักมาจาก response จริง (server คำนวณ flash price ให้แล้ว)
- ลด UI เหลือแค่ 1 คลิก (Buy Now) — ที่เหลือเป็น API ตรง ๆ

---

## 5. วิธีใช้

### เตรียม
```bash
cd ~/Desktop/shopee-bot
pip3 install playwright          # browser (chromium rev 1255) ถูก cache อยู่แล้ว
```

### 1) Login หนึ่งครั้ง (สำคัญมาก — profile ถูกบันทึกถาวร)
```bash
python3 shopee_flash_bot.py login
```
→ login ในหน้าต่าง browser (ตรวจ session cookie อัตโนมัติ) → กด Enter เมื่อเสร็จ

> **ต้อง login ก่อนเสมอ** — session ที่ไม่ login จะถูก risk control block
> (หน้า PDP redirect ไป `/verify/traffic/error` และ PDP API คืนข้อมูลว่าง)

### 2) จับตาสินค้า + ยิง API ซื้ออัตโนมัติ
```bash
# สินค้า variant เดียว, จำนวน 1
python3 shopee_flash_bot.py buy "https://shopee.co.th/product/46638011/28923399272"

# สินค้าหลาย variant → ระบุ model_id
python3 shopee_flash_bot.py buy "<url>" --model 178660548925 --qty 1

# ทดสอบโดยไม่สร้าง order จริง + dump ข้อมูล PDP
python3 shopee_flash_bot.py buy "<url>" --dry-run --dump
```

### ตัวเลือก (flags)
| Flag | default | ความหมาย |
|---|---|---|
| `--qty` | 1 | จำนวน |
| `--model` | 0 (auto) | model_id ของ variant |
| `--model-name` | — | ชื่อ variant สำหรับคลิกปุ่ม |
| `--poll` | 500 | interval poll (ms) |
| `--timeout` | 21600 (6 ชม.) | รอสต็อกนานสุด (วินาที) |
| `--no-api` | off | ใช้เฉพาะ UI (ไม่ยิง API place_order) |
| `--dry-run` | off | ทำทุกอย่างยกเว้นสร้าง order จริง |
| `--dump` | off | บันทึก PDP JSON ที่ `pdp_dump.json` |
| `--headless` | off | รันแบบไม่แสดงหน้าต่าง |

### อ่านผล
- `[STATE]` — สถานะสต็อก (เปลี่ยนเมื่อ status เปลี่ยน)
- `[API]` — ขั้นตอนยิง API (buy_now/checkout/get/place_order)
- `[FIRE]` — เริ่มกดซื้อ
- `[DONE] ผล (API): สำเร็จ order_id=...` — สำเร็จ + เลข order

---

## 6. ข้อจำกัด & คำแนะนำ

1. **ต้อง login ก่อน** — เป็นเงื่อนไขหลักที่ bot จะทำงานได้มั่นคง (session ถูก trust)
2. **risk control ไม่สม่ำเสมอ** — ตอน anonymous เจอ redirect/ข้อมูลว่างเป็นจังหวะ
   bot จะ back off 1.5s เมื่อเจอ (ไม่ spam API)
3. **anti-fraud เปลี่ยนได้** — Shopee ปรับ `_cft`/dfp/header เป็นระยะ
   ถ้าวันหนึ่ง format เปลี่ยน กลยุทธ์ "ดัก request จริงของหน้าเว็บ" จะปรับตัวได้เอง
   (เพราะเรา copy ค่าที่หน้าเว็บส่งจริง ไม่ใช่คำนวณเอง)
4. **ความเร็ว** — fire path = 1 คลิก Buy Now + 1 ยิง API place_order
   (หลังสต็อกเปิด) รวมประมาณ 1–3 วินาที ขึ้นกับเวลาโหลดหน้า checkout
5. **หลายบัญชี** — persistent profile ใช้ได้ 1 บัญชีต่อโฟลเดอร์
   สลับบัญชี = ลบ `user-data/` แล้ว login ใหม่
6. **ราคา** — เป็น scaled integer (`÷1e5 ≈ บาท`) ใช้ display/ตรวจสอบเท่านั้น
   ราคาจริงดูที่หน้า checkout/response

---

## 7. ไฟล์ที่ส่งมอบ

| ไฟล์ | คำอธิบาย |
|---|---|
| `shopee_flash_bot.py` | Bot หลัก (Playwright, สายยิง API + UI fallback) |
| `REPORT.md` | รายงานนี้ |
| `README.md` | quick start |
| `requirements.txt` | dependencies |

---

## 8. วิธีตรวจสอบเพิ่มเติม

- `python3 shopee_flash_bot.py buy "<url>" --dump` → เปิด `pdp_dump.json` ดูโครงสร้าง PDP เต็ม
- เปิด browser แบบ headed + DevTools → Network ดู request จริงของ
  `checkout/get` / `place_order` (headers `af-ac-enc-*`, body `_cft`/`device_info`)
- ถ้าต้องการทำ pure-headless API client (ไม่ใช้ browser) ต้อง crack:
  - algorithm ของ `_cft` + `device_sz_fingerprint` (dfp)
  - encrypted payload ของ `web/subcart`
  - header `x-sap-sec` / `af-ac-enc-dat`
  (ทำได้ แต่บอบบางและเปลี่ยนตามเวอร์ชัน — browser-driven เป็นทางเลือกที่มั่นคงกว่า)
