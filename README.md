# Shopee Flash-Sale Snipe Bot (สายยิง API) — shopee.co.th

Bot จับตาสินค้าแล้ว **ยิง API ซื้ออัตโนมัติ** (Hybrid In-Browser) ในเสี้ยววินาทีที่มีสต็อก
ผ่าน anti-fraud ของ Shopee ได้เต็มรูปแบบ

## Quick Start

```bash
cd ~/Desktop/shopee-bot
pip3 install playwright          # chromium ถูก cache อยู่แล้ว

# 1) login หนึ่งครั้ง (สำคัญ — profile ถูกบันทึกถาวร)
python3 shopee_flash_bot.py login

# 2) จับตาสินค้า + ยิง API ซื้ออัตโนมัติ
python3 shopee_flash_bot.py buy "https://shopee.co.th/product/46638011/28923399272"
```

## สินค้าเป้าหมาย
- PlayStation 5 Digital Edition Slim (CFI-2118B01)
- `item_id=28923399272` · `model_id=178660548925` · ≈ 21,900 ฿

## Flags
```
--qty 1                 จำนวน
--model <model_id>      variant (0 = auto)
--poll 500              interval poll (ms)
--timeout 21600         รอสต็อกนานสุด (วินาที)
--no-api                ใช้เฉพาะ UI (ไม่ยิง API place_order)
--dry-run               ทดสอบโดยไม่สร้าง order
--dump                  dump PDP JSON
```

## หลักการทำงาน (ย่อ)
1. Browser จริง + session ที่ login → ผ่าน risk control
2. Poll `GET /api/v4/pdp/get_pc` (in-page) จน `has_stock == true`
3. กด Buy Now → หน้าเว็บรัน `POST /api/v4/checkout/get`
4. Interceptor ดัก **request** (anti-fraud: `_cft`, `device_sz_fingerprint`,
   `checkout_session_id`) + **response** (ราคา/สินค้า)
5. **ยิง `POST /api/v4/checkout/place_order`** ตรง ๆ (SDK เติม header ให้เอง)
6. Fallback: คลิก Place Order (UI) ถ้า API ไม่ผ่าน

รายละเอียดเต็มดูที่ **[REPORT.md](REPORT.md)**
