# TikLiveRec v6 — TikTok Live Recorder Bot

บอท Telegram (Python + Telethon MTProto + ffmpeg) สำหรับอัด TikTok Live อัตโนมัติ รองรับอัปโหลดไฟล์ใหญ่เกิน 50 MB (สูงสุด ~2 GB ต่อพาร์ท)

## ไฮไลต์ที่ปรับปรุงใน v6

- **แก้ปัญหาบางคนอัดไม่ได้ / ขึ้น error**
  - ใช้ `streamData` ที่ได้จาก API เช็คไลฟ์ทันที (ลดการยิงซ้ำ & ลดโอกาสโดน 403/429)
  - ไม่ยิง scrape หน้า HTML ซ้ำสำหรับคนที่ออฟไลน์อยู่แล้ว
  - รองรับหลาย stream candidate แบบเรียงลำดับ (H.264 HLS → H.264 FLV → HEVC HLS → HEVC FLV → legacy pull URLs) และสลับ fallback อัตโนมัติทันทีถ้า stream แรกเปิดไม่ได้
  - ส่ง `Cookie` / `Referer` / `Origin` + `-rw_timeout 15s` เข้า `ffmpeg` และอัปเดต cookie ที่ TikTok หมุนใหม่ให้ตลอด
  - Parse JSON (`SIGI_STATE` / `__UNIVERSAL_DATA_FOR_REHYDRATION__`) จากหน้า `/@user/live` แทน regex ล้วน
- **แก้ปัญหาวิดีโอไม่มี Thumbnail ใน Telegram**
  - สร้างภาพ JPEG thumbnail (`<= 320px`, `<= 195 KB`) ให้วิดีโอทุกพาร์ทอัตโนมัติ และแนบ `thumb=` ไปกับ `InputMediaUploadedDocument` ทุกครั้ง
  - ใส่ `-movflags +faststart` และ `-tag:v hvc1` (สำหรับ HEVC) ทั้งตอน remux และตอน `split_video`
- **แก้ปัญหาขนาด/สัดส่วนวิดีโอไม่เท่าไลฟ์จริงบางช่วง**
  - Pin HLS master playlist ไปที่ media variant คุณภาพสูงสุด 1 ตัว (กัน ABR ลดความละเอียดกลางไลฟ์)
  - ตรวจจับการเปลี่ยนความละเอียด/สัดส่วนกลางไลฟ์ (เช่น ช่วง PK Battle / Co-host / หมุนจอ) ด้วย keyframe scan:
    - โหมด `auto` (ค่าเริ่มต้น): แยกพาร์ทตรงจุดเปลี่ยนสัดส่วนแบบไม่เสียคุณภาพ (`-c copy`) เพื่อให้แต่ละพาร์ทมีสัดส่วนตรงกับไลฟ์จริง 100% (หากสัดส่วนกระพริบถี่เกิน 6 ช่วง จะสลับไป re-encode แบบ letterbox/pillarbox อัตโนมัติ)
    - โหมด `reencode`: รวมเป็นไฟล์เดียวโดยใส่ขอบดำรักษาสัดส่วนจริงทุกเฟรม
  - อ่านค่า SAR และ `rotation` จริงก่อนส่ง `w, h` ให้ Telegram
- **ความปลอดภัย & UX**
  - ปิดสิทธิ์แบบ fail-closed โดยค่าเริ่มต้น (ตั้งค่า `"allow": [YOUR_TELEGRAM_ID]` ใน `asset/config.json`)
  - ป้องกัน path traversal (`..`), รวม username เป็นตัวพิมพ์เล็กทั้งหมด
  - `/status` มีปุ่ม `📸 Snap` และ `⏹ Stop` (กดซ้ำยืนยัน), `/snap @user 60` สำหรับตัดเฉพาะ 60 วินาทีล่าสุด, `/health` ดูพื้นที่ดิสก์และสถานะ cookie
  - ปิดบอทแบบ graceful: หยุดอัด → finalize → ส่งวิดีโอที่ค้างก่อนปิด + กู้คืนไฟล์ค้างอัตโนมัติเมื่อเปิดใหม่

## ติดตั้ง & ใช้งาน

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp asset/config.example.json asset/config.json
# แก้ไข asset/config.json ใส่ token, api_id, api_hash และ allow (Telegram user ID ของคุณ)
```

ต้องมี `ffmpeg` และ `ffprobe` ใน `PATH`

### รันบอท

```bash
.venv/bin/python main.py
# หรือรันพื้นหลังด้วย flock กันรันซ้อน:
./run_bg.sh
```

### คำสั่งบอท

| คำสั่ง | ความหมาย |
|---|---|
| `/rec @username` | อัดไลฟ์ทันที |
| `/stop @username` | หยุดอัดและส่งส่วนที่อัดได้ |
| `/snap [@username] [sec]` | แคปวิดีโอระหว่างอัด (ใส่ตัวเลขวินาทีท้ายได้ เช่น `/snap @user 60`) |
| `/watchlist` | แสดงรายชื่อที่ติดตาม |
| `/addwatch @username` | เพิ่มเข้า watchlist อัดอัตโนมัติ |
| `/removewatch @username` | ลบออกจาก watchlist |
| `/status` | ดูไลฟ์ที่กำลังอัดพร้อมปุ่มควบคุม |
| `/health` | ดูพื้นที่ดิสก์, สถานะ cookie และค่า config |
| `/help` | แสดงคำสั่งทั้งหมด |

### รันชุดทดสอบ

```bash
.venv/bin/python -m unittest discover -s tests -v
```
