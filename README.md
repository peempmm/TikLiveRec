# TikLiveRec v6 — TikTok Live Recorder Bot

บอท Telegram (Python + Telethon MTProto + ffmpeg) สำหรับอัด TikTok Live อัตโนมัติ ควบคุมทุกอย่างผ่านคำสั่งเดียว **`/menu`** แบบสะอาด ไม่รก อัปโหลดวิดีโอใหญ่เกิน 50 MB ได้ (สูงสุด ~2 GB ต่อพาร์ท)

## จุดเด่นใน v6

### 1. ใช้งานง่ายด้วยคำสั่งเดียว (`/menu`)
- **เหลือคำสั่งเดียวคือ `/menu`** — กดใช้งานทุกฟีเจอร์ผ่านปุ่มในข้อความเดิม ไม่สแปมแชท
  - **สถานะการอัด:** ดูไลฟ์ที่กำลังอัด (เวลา + ขนาด MB) พร้อมปุ่มแคป 60 วิ / เต็มคลิป / หยุดอัด
  - **Watchlist:** แบ่งหน้าละ 8 ช่อง (กด `‹ ก่อนหน้า` / `ถัดไป ›` ในข้อความเดิม) ดันช่องที่กำลังอัดขึ้นบนสุด แตะชื่อช่องเพื่ออัด แคป หรือลบออก
  - **อัดไลฟ์ทันที / + เพิ่ม Watchlist:** กดแล้วส่ง `@username` หรือลิงก์ TikTok ได้เลย (เพิ่มทีละหลายคนพร้อมกันได้)
  - **สถานะระบบ:** ดูแถบพื้นที่ดิสก์ สถานะ cookies และค่าการตั้งค่า
- **ทางลัดในแชท:** วาง `@username` หรือลิงก์ `https://www.tiktok.com/@.../live` ลงแชทตรงๆ บอทจะขึ้นการ์ดปุ่มกดให้ทันที
- **Zero-Spam:** `/menu` แก้ไขข้อความเดิมทุกหน้า, สถานะเช็คไลฟ์อัปเดตในข้อความเดียว, และ Snapshot ลบข้อความ "กำลังเตรียม…" ทิ้งให้อัตโนมัติเมื่อส่งคลิปเสร็จ

### 2. แก้ปัญหาอัดไม่ได้ / ไม่มี Thumbnail / สัดส่วนไลฟ์เพี้ยน
- **อัดติดง่ายขึ้น:** ใช้ `streamData` จาก API ทันที, ไม่ยิง HTML ซ้ำสำหรับช่องที่ออฟไลน์, สลับ stream fallback อัตโนมัติ (`H.264 HLS → H.264 FLV → HEVC`), ส่ง `Cookie`/`Referer`/`Origin` + `-rw_timeout 15s` เข้า `ffmpeg`
- **มี Thumbnail ทุกวิดีโอ:** สร้างและแนบ JPEG thumbnail (`<= 320px`, `<= 195 KB`) ให้ทุกพาร์ท + ใส่ `+faststart` และ `hvc1`
- **แก้สัดส่วนไม่ตรงไลฟ์จริง:** Pin HLS variant สูงสุด + สแกน keyframe ตรวจจับช่วงเปลี่ยนสัดส่วน (เช่น PK Battle / หมุนจอ) แล้วแยกพาร์ทแบบ `-c copy` (โหมด `auto`) หรือ re-encode ใส่ขอบดำไม่ให้ภาพยืด + อ่านค่า SAR และ rotation จริง

---

## ติดตั้ง & รัน

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp asset/config.example.json asset/config.json
# แก้ไข asset/config.json ใส่ token, api_id, api_hash และ allow (Telegram User ID ของคุณ)
```

ต้องมี `ffmpeg` และ `ffprobe` ใน `PATH`

```bash
.venv/bin/python main.py
# หรือรันพื้นหลัง (มี flock กันรันซ้อน):
./run_bg.sh
```

---

## รันชุดทดสอบ

```bash
.venv/bin/python -m unittest discover -s tests -v
```
