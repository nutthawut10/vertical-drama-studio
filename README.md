# Vertical Drama Studio OS

สตูดิโอสร้างซีรีย์แนวตั้งแบบจบในที่เดียว ตั้งแต่ไอเดีย บทที่มีปมท้ายตอน คลังตัวละครที่ล็อกหน้าไว้ คิวเรนเดอร์เบื้องหลัง เสียงพากย์ ไฟล์สามสัดส่วน ไปจนถึงตารางโพสต์ TikTok, YouTube Shorts และ Reels

เว็บที่รันอยู่: [https://drama.nutthawut.dev](https://drama.nutthawut.dev)

An all-in-one studio for vertical short drama. Write a season from one idea, keep each character's face locked across episodes, queue the render, mix voiceover, export 9:16, 4:5 and 16:9, then schedule the post.

## ภาพจากระบบจริง

![หน้าแรก](docs/images/hero-banner.png)

![แดชบอร์ดต้นทุนและสัดส่วนโมเดล](docs/images/dashboard.png)

![ห้องตัดต่อสามคอลัมน์หลังเรนเดอร์จบ 100%](docs/images/studio.png)

## ทำอะไรได้

- หน้าแรกพร้อมเครื่องคิดต้นทุนต่อตอน และตารางราคาห้าโมเดลจากถูกไปแพง
- สมัคร เข้าสู่ระบบ ลืมรหัส และทางเข้า Google OAuth เมื่อตั้ง client id ไว้
- คลังคีย์ส่วนตัว เข้ารหัสก่อนเก็บลง MySQL
- ร่างทั้งซีซันเป็นฉากละ 5–8 วินาที พร้อม cliffhanger ท้ายตอน
- ถ้ามีคีย์ Gemini จะให้โมเดลเขียนบท ถ้าไม่มีจะใช้ห้องเขียนบทในเครื่อง
- เลือกโมเดลรายฉาก หรือให้ Auto-Cost Optimizer จัดให้ ฉากเปิดใช้ Veo ตัวท็อป ฉากสนทนาใช้ Kling ฉากปิดใช้ Runway
- เรนเดอร์เดินเบื้องหลัง มีแถบเขียนบท ภาพตัวละคร วิดีโอ เสียง ตัดต่อ
- ทำใหม่ได้ทีละฉากโดยไม่ต้องเรนเดอร์ทั้งตอน
- ส่งออก 9:16, 4:5 และ 16:9 ซับไตเติลอยู่ใน safe zone
- ตั้งเวลาโพสต์ พร้อมแคปชันและคอมเมนต์ปักหมุด ยิงจริงเมื่อมีโทเคนของแพลตฟอร์มนั้น
- แดชบอร์ด Chart.js เทียบงบ API กับที่ใช้จริง และสัดส่วนโมเดล
- หน้าผู้ดูแล ค้นสมาชิก เปลี่ยนแพ็กเกจ ระงับบัญชี รีเซ็ตรหัส ดูพื้นที่ดิสก์และคิวทั้งระบบ

ตอนที่ยังไม่มีคีย์วิดีโอ ระบบเรนเดอร์พรีวิวในเครื่องด้วย FFmpeg และไม่นับเป็นค่า API ใส่คีย์แล้วงานถัดไปจะลองเรียกผู้ให้บริการก่อน

## สแตก

Python 3.10+, FastAPI, Jinja2, SQLAlchemy, MariaDB/MySQL, Chart.js, FFmpeg, Edge-TTS, Pillow

คิวหลักเป็นเธรดในกระบวนการของเว็บ อ่านงานจากตาราง `render_jobs` จึงไม่ต้องเปิด Redis ก็ทำงานได้ ไฟล์ `app/workers/celery_app.py` เตรียมไว้ถ้าต้องการแยก worker ไปที่ Redis

## โครงสร้าง

```
app/
  main.py                  เส้นทางเว็บและ API ความคืบหน้า
  models.py                ตารางผู้ใช้ คีย์ ซีรีย์ ตัวละคร ตอน ฉาก คิว ตารางโพสต์
  services/                บท ตัวเลือกโมเดล เสียง ตัดต่อ และตัวเชื่อมโซเชียล
  workers/pipeline_tasks.py  คิวเบื้องหลัง
  templates/               หน้าแรก แดชบอร์ด ห้องตัดต่อ ผู้ดูแล
  static/css/ios-theme.css โทนสว่างแบบ iOS
schema.sql
deploy/                    systemd และ nginx
```

## รันในเครื่อง

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# ใส่ DATABASE_URL, SECRET_KEY, FERNET_KEY, ADMIN_PASSWORD
.venv/bin/uvicorn app.main:app --reload --port 8011
```

สร้างคีย์เข้ารหัส:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

ฐานข้อมูลใช้ชุดใน `schema.sql` แอปจะสร้างตารางให้เองตอนสตาร์ทถ้ายังไม่มี

ต้องมี `ffmpeg` อยู่ใน PATH ถึงจะเรนเดอร์พรีวิวและไฟล์จบได้

## บนเซิร์ฟเวอร์

บริการฟังที่ `127.0.0.1:8011` แล้วให้ nginx ส่ง `drama.nutthawut.dev` เข้ามา ตั้ง `client_max_body_size 500M` และ `proxy_read_timeout 300s` ตามไฟล์ใน `deploy/`

ใช้ worker เดียว เพราะคิวอยู่ในกระบวนการเดียวกัน

```bash
sudo cp deploy/vertical-drama.service /etc/systemd/system/
sudo systemctl enable --now vertical-drama
```

## แพ็กเกจ

| แพ็กเกจ | จำนวนเรื่อง | คิวพร้อมกัน |
| --- | --- | --- |
| Free | 1 | 1 |
| Creator | 10 | 3 |
| Studio | 50 | 8 |

## โมเดลวิดีโอโดยประมาณ

| โมเดล | ต่อวินาที | ใช้เมื่อ |
| --- | --- | --- |
| Veo 3.1 Lite | $0.06 | ฉากประกอบ |
| Kling Omni | $0.11 | ฉากสนทนาที่ต้องล็อกหน้า |
| Runway Gen-4 Turbo | $0.12 | ฉากปิดและมุมกล้อง |
| Veo 3.1 Fast | $0.20 | ฉากที่ต้องการเสียงในตัว |
| Veo 3.1 Standard | $0.45 | ฉากเปิดห้าวินาทีแรก |

ฟอนต์ซับไตเติลใช้ Noto Sans Thai ภายใต้สัญญา OFL
