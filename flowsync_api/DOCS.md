# ติดตั้งและทดสอบ FlowSync API

> สำหรับการตรวจตามแผนปัจจุบัน พบ FlowSync API ติดตั้งและเริ่มทำงานบน HAOS แล้ว ให้ตรวจเวอร์ชันและ health ของ add-on เดิมผ่าน **Open Web UI** ก่อน การติดตั้งและ migration ด้านล่างเป็นงานแยกจากการตรวจอ่านอย่างเดียว ดู [หลักฐานล่าสุด](https://github.com/natanon04/flowsync-app/blob/main/docs/verification/HA_ENTITY_DISCOVERY_2026-12-18.md)

## เก็บค่าตั้งเมื่ออัปเดตหรือลงใหม่

- **อัปเดต:** เปิดหน้า Info ของ FlowSync API ตัวเดิมแล้วกด Update จาก repository เดิม คง slug `flowsync_api` และ schema ของ option เดิม ให้เลือกสร้าง backup ก่อนอัปเดตด้วย Home Assistant การสลับไปใช้ Local app หรือ repository URL อื่นอาจให้รหัสติดตั้งคนละตัว
- **ถอนแล้วลงใหม่:** ทำ backup ที่รวม FlowSync API จากหน้า **Settings → System → Backups** ก่อนถอน ตรวจรายละเอียดของ backup ว่ามี FlowSync API และเก็บกุญแจกู้คืน จากนั้นใช้ **Restore** แล้วเลือกคืนเฉพาะ FlowSync API เพื่อคืนค่าตั้งที่บันทึกไว้ การกู้คืนอาจลงเวอร์ชันใน backup ก่อน แล้วจึง Update จาก repository เดิม
- **ตรวจหลังทำ:** เปิด Configuration เพื่อตรวจ host/port/database/user และสถานะว่าช่องรหัสมีค่า จากนั้นเรียก `GET /healthz` ถ้าได้ 503 ให้ตรวจการเชื่อมต่อฐานก่อนทดสอบงานอื่น การทดสอบนี้ไม่ใช่การตรวจว่า backup ข้อมูลธุรกิจจาก PostgreSQL ใช้กู้ได้

Supervisor เก็บค่าหน้า Configuration และรวมไว้ใน backup ของแอป จึงใช้การกู้คืนของ Home Assistant สำหรับการคืนค่าหลังถอนติดตั้ง เก็บ backup ที่มีรหัสฐานในที่ที่จำกัดสิทธิ์ ไม่คัดลอกไฟล์ options หรือรหัสผ่านลง Git

ก่อนเตรียมรุ่นใหม่ให้ตรวจ manifest ที่เผยแพร่แล้วเทียบกับตัวเลือกในรุ่นที่จะส่ง จากราก repository นี้ โดยส่ง path ของ manifest รุ่นที่ติดตั้งอยู่เป็นอาร์กิวเมนต์แรก:

```sh
ruby scripts/check_options_compatibility.rb \
  /path/to/installed-release/config.yaml \
  flowsync_api/config.yaml
```

ใช้ manifest ของ **รุ่นที่ติดตั้งจริง** เป็นอาร์กิวเมนต์ตัวแรก และใช้ URL ของ repository เดิมเมื่อเตรียมเผยแพร่

## 1. เตรียม HAOS และ PostgreSQL

- ตรวจ Backup ที่รวม Postgres 17 และเก็บรหัสของ `flowsync_api` กับ `flowsync_reader` ไว้ส่วนตัว
- ใช้ pgAdmin การเชื่อมต่อผู้ดูแลเดิม เปิด Query Tool จากฐาน **flowsync** แล้วหลังยืนยัน backup และทดสอบกับฐานสำเนา ให้ผู้ดูแลเปิด [migration_001.sql](migration_001.sql) แล้ว [migration_002.sql](migration_002.sql) ตามลำดับบนฐาน `flowsync` ทั้งสองไฟล์ต้องรันแยกตามลำดับเพื่อเตรียมบัญชี เซสชัน และตารางงานของ API 0.4.0
- ใน Google Auth Platform สร้าง OAuth client แบบ **Web application** แล้วตั้ง **Authorized JavaScript origins** เป็น origin HTTPS ของ Home Assistant ที่คุณใช้จริง เช่น `https://ha.example.com` โดยใช้เฉพาะ scheme และ host หาก Google consent อยู่ในโหมด Testing ให้เพิ่มบัญชีที่จะใช้เข้า Test users ระบบ FlowSync จะตรวจคำเชิญของตัวเองอีกชั้น

## 2. ติดตั้งจาก App Store

ใช้ URL ของ Git repository ที่จัดวางจากโฟลเดอร์ `backend/haos` โดยมี `repository.yaml` ที่รากและโฟลเดอร์ `flowsync_api` ภายใน เปิด **Settings → Apps → Install app → ⋮ → Repositories** เพิ่ม URL แล้วติดตั้ง **FlowSync API** ในหมวด FlowSync เมื่อเพิ่มเลขเวอร์ชันใน repository เดิม ให้ใช้ **Update** ใน HA

เก็บ local app เดิมไว้สำหรับย้อนกลับและหยุดหลังทดสอบรุ่นใหม่ผ่าน กรอกค่าผ่าน **Configuration** ของ add-on รุ่นจาก repository ก่อน Start

| ช่อง | ค่าที่ใช้ |
|---|---|
| `db_host`, `db_port` | ใช้ค่าที่ทดสอบกับ PostgreSQL ผ่านแล้ว |
| `db_name`, `db_user` | `flowsync`, `flowsync_api` |
| `db_password` | รหัส PostgreSQL ของบัญชี API |
| `sensor_entity` | Entity ID เดิมใน HA เช่น `sensor.water_level` |
| `influx_host` | Hostname จากหน้า Info ของ InfluxDB v1 add-on |
| `influx_measurement` | ชื่อจริงจาก Chronograf ในฐาน `flowsync_sensor` |
| `influx_read_user`, `influx_read_password` | บัญชี InfluxDB แบบอ่านและรหัสของบัญชีนั้น |
| `google_client_id` | Web Client ID จาก Google |
| `bootstrap_admin_email` | อีเมล Gmail หรือ Google Workspace ของผู้ดูแลคนแรก ใช้ตอนฐานสมาชิกยังว่าง |
| `control_helper` | ค่าจากรุ่นเก่า เก็บไว้เพื่อเข้ากันได้กับการอัปเดต การควบคุมอุปกรณ์ยังปิดในรุ่นนี้ |
| `web_allowed_origins` | ค่าเริ่มต้นว่าง หากโฮสต์เว็บแยกจาก API ให้ใส่เฉพาะ origin HTTPS ที่ได้รับอนุญาต คั่นด้วยจุลภาค เช่น `https://app.example.com,https://home.example.com:8443` ไม่ใส่ path หรือ `*`; Restart แอปหลังแก้ค่า |
| `push_public_key`, `push_subject`, `push_enabled` | ตัวเลือก Web Push ในรุ่นโค้ดท้องถิ่น: ค่าเริ่มต้นว่าง/ปิด; อย่าเปิดจนตรวจ endpoint HTTPS, การจัดเก็บกุญแจ และอุปกรณ์จริงครบ |

ตัวเลือก `web_allowed_origins` เป็นเพียงรายชื่อ origin สำหรับ CORS และตรวจ origin ของคำขอเขียนที่ใช้ cookie ไม่ได้เปิดพอร์ต สร้าง HTTPS หรือทำให้แอปเข้าถึง API ได้เอง ใช้เฉพาะโดเมนที่ควบคุมและจำเป็นจริง รายการที่รูปแบบไม่ถูกต้องจะถูกข้าม และการเปลี่ยนค่าต้อง Restart ก่อน CORS ใช้ค่าใหม่ ส่วน cookie `SameSite=Strict` และข้อจำกัดของเบราว์เซอร์อาจทำให้เว็บข้าม site ใช้ session cookie ไม่ได้ ต้องทดสอบรูปแบบโดเมนและการล็อกอินจริงก่อนใช้งาน

### Web Push (เตรียมใน workspace ยังไม่ติดตั้งจริง)

ตัวเลือก Push ใช้ public key และ subject ที่ไม่ใช่รหัสลับ ส่วน private key ต้องอยู่ในไฟล์ส่วนตัวของแอป `/data/flowsync-vapid-private.pem` ไม่ใส่ใน shared settings, Git หรือแชต ตัวเลือก `push_enabled` ตั้งต้นเป็น false และ worker อ่านค่านี้ตอนเริ่มแอป ต้อง Restart หลังเปลี่ยนค่า โค้ดท้องถิ่นให้ผู้ดูแลที่ยืนยันตัวตนซ้ำสร้างกุญแจได้เมื่อ worker ปิดและไม่มีกุญแจเดิม หากไม่ระบุ public key บริการอ่านจากกุญแจส่วนตัวโดยอัตโนมัติ โค้ดตรวจรูปแบบ subject และตรวจว่าคู่กุญแจตรงกันก่อนรายงาน `configured` แต่ไม่ได้ยืนยันว่าผู้ให้บริการยอมรับหรือแจ้งเตือนถึงอุปกรณ์จริง

โค้ดท้องถิ่นรุ่นนี้เพิ่มกุญแจ Push เข้าใน backup FlowSync ที่เข้ารหัสเมื่อมีกุญแจ และมี `restore_push_key.py` สำหรับทดลองกู้แบบออฟไลน์ไปยังไฟล์ใหม่เท่านั้น ต้องหยุดบริการก่อนและป้อนกุญแจกู้ backup ผ่าน terminal แบบซ่อนข้อความ ห้ามใส่กุญแจใน command line หรือแชต หากกู้ล้มเหลวอาจมีไฟล์ใหม่ที่ไม่สมบูรณ์ค้างให้ผู้ดูแลตรวจ เครื่องมือยังไม่ได้ตรวจในสภาพแวดล้อมกู้ HAOS จริง ไม่ใช่การกู้ฐานหรือยืนยันสิทธิ์/การรับบนอุปกรณ์ การเก็บกุญแจกู้ backup แยกจากปลายทางและการทดลองกู้ทั้งระบบยังต้องทำให้ครบก่อนใช้จริง

หากกู้แล้วมีข้อผิดพลาดขณะเขียนหรือบันทึกไฟล์ ให้หยุดบริการไว้และถือว่าไฟล์ปลายทางที่เพิ่งสร้างอาจไม่สมบูรณ์ แม้มีไฟล์ปรากฏแล้วก็ยังไม่ถือว่ากู้สำเร็จ เครื่องมือจะไม่เขียนทับไฟล์นั้นเมื่อลองซ้ำ ตรวจพื้นที่และปัญหาของ storage ก่อน แล้วกู้จาก backup เดิมไปยังชื่อไฟล์ใหม่ในพื้นที่ที่ป้องกันสิทธิ์เข้าถึง โดยไม่แสดงหรือส่งเนื้อหากุญแจ การเลือกไฟล์ที่บริการจะใช้และการจัดการไฟล์ที่ค้างต้องตรวจด้วยผู้ดูแลก่อนเริ่มบริการใหม่ ขั้นตอนนี้ยังไม่ได้ทดลองกู้บน HAOS จริง

การกู้ private key เข้า `/data` บน HAOS จริง การเก็บกุญแจให้คงเดิมเมื่ออัปเดต/กู้คืน และการตรวจ Web Push บน iPhone Home Screen ยังต้องทดสอบก่อนเปิดจริง อย่าอ้างว่าแจ้งเตือนพร้อมจากตัวเลือกนี้เพียงอย่างเดียว

## 3. ตรวจแบบอ่านอย่างเดียวผ่าน Swagger

1. จากหน้า **Open Web UI** เรียก **GET /healthz** คาด HTTP 200 และ `api: ok`, `postgres: ok` หาก PostgreSQL ยังไม่พร้อม ให้แก้การเชื่อมฐานในขอบเขตที่อนุญาตก่อน
2. ใช้ **Google Login** จาก origin HTTPS ที่ลงทะเบียนกับ Google แล้วใส่ FlowSync session ใน **Authorize** ตรวจ **GET /api/v1/me** และ **GET /api/v1/overview** ด้วยบัญชีที่อนุญาต
3. ตรวจ **GET /api/v1/business-summary** ข้อมูลที่ยังไม่มีจริงต้องแสดงว่าไม่ทราบ โดยเฉพาะปริมาณคงเหลือและวันหมดน้ำยาเมื่อไม่มีบันทึกผสมเต็มถังที่ยืนยันได้

ใช้ Ingress ระหว่างตรวจรับ แอปยังปิดคำสั่งอุปกรณ์ไว้ การผ่าน health และการอ่านข้อมูลผ่าน Swagger ไม่ได้ยืนยันความพร้อมของปั๊มหรือการกู้ข้อมูลบ้านจริง
