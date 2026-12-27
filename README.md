# TikLiveRec v6 — TikTok Live Recorder Bot + Telegram Mini App

บอท Telegram (Python + Telethon MTProto + ffmpeg) สำหรับอัด TikTok Live อัตโนมัติ พร้อม **Telegram Mini App ในตัว** และ UI ในแชทแบบสะอาด ไม่รก อัปโหลดวิดีโอใหญ่เกิน 50 MB ได้ (สูงสุด ~2 GB ต่อพาร์ท)

## จุดเด่นใน v6

### 1. ใช้งานง่ายมาก (ทั้งในแชท + Telegram Mini App)
- **Telegram Mini App ในตัว** (รันผ่าน `aiohttp` ในโปรเซสเดียวกับบอท ไม่ต้องลงแพ็กเกจเพิ่ม):
  - แท็บ **🔴 กำลังอัด**: ดูเวลาอัดสดแบบนับวินาที + ขนาดไฟล์ MB + แคป 60 วิ / เต็มคลิป / หยุดอัดในปุ่มเดียว
  - แท็บ **📋 Watchlist**: ค้นหาช่องได้ทันที, เพิ่มทีละหลายคน (รองรับลิงก์ TikTok), กดอัดหรือลบได้ในแตะเดียว
  - แท็บ **🩺 ระบบ**: ดูพื้นที่ดิสก์แบบแถบสี, สถานะ cookies, โหมดแก้สัดส่วน
  - ปรับธีมมืด/สว่างตาม Telegram อัตโนมัติ + ยืนยันตัวตนด้วย Telegram `initData` HMAC-SHA256 + ตรวจสิทธิ์ `allow`
- **UI ในแชทแบบสะอาด ไม่รก**:
  - ส่ง `@username` หรือวางลิงก์ TikTok ลงแชทตรงๆ ได้เลย บอทจะขึ้นการ์ดปุ่มกดให้ทันที
  - Watchlist แบ่งหน้าละ 8 ช่อง (กด ◀️/▶️ เปลี่ยนหน้าในข้อความเดิม ไม่สแปมแชท) พร้อมแตะชื่อช่องเพื่ออัด/แคป/ลบ
  - `/rec` อัปเดตสถานะในข้อความเดียว และ `/snap` ลบข้อความ "กำลังเตรียม…" อัตโนมัติเมื่อส่งคลิปเสร็จ
  - `/addwatch` รองรับเพิ่มทีละหลายคนพร้อมกัน (เช่น `/addwatch @a @b https://www.tiktok.com/@c`)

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

## เปิดใช้งาน Telegram Mini App (HTTPS)

บอทจะเปิดเว็บเซิร์ฟเวอร์ Mini App ให้อัตโนมัติที่ `http://127.0.0.1:8080` (ปิดได้โดยตั้ง `"webapp_port": 0`)  
เนื่องจาก Telegram กำหนดให้ Mini App ต้องใช้ **HTTPS** สามารถเปิดได้ง่ายๆ 2 วิธี:

### วิธีที่ 1: Cloudflare Tunnel (ฟรี ไม่ต้องมีโดเมนก็ใช้ได้)
```bash
# ตัวอย่าง Quick Tunnel (หรือใช้ Named Tunnel เพื่อให้ URL คงที่)
cloudflared tunnel --url http://127.0.0.1:8080
```
จากนั้นนำ URL `https://....trycloudflare.com` (หรือโดเมนของคุณ) ไปใส่ใน `asset/config.json`:
```json
"webapp_url": "https://your-domain-or-tunnel.example.com"
```
รีสตาร์ทบอท → ปุ่ม **📱 เปิด Mini App** จะขึ้นอัตโนมัติทั้งที่ปุ่มเมนูมุมล่างซ้ายของแชท และใน `/menu`!

### วิธีที่ 2: Reverse Proxy (Caddy / Nginx)
ชี้โดเมน HTTPS ของคุณมาที่ `http://127.0.0.1:8080` แล้วใส่ URL ใน `"webapp_url"`

---

## รันชุดทดสอบ

```bash
.venv/bin/python -m unittest discover -s tests -v
```
