# ติดตั้งและทดสอบ FlowSync API

## 1. เตรียม HAOS และ PostgreSQL

- ตรวจ Backup ที่รวม Postgres 17 และเก็บรหัสของ `flowsync_api` กับ `flowsync_reader` ไว้ส่วนตัว
- ใช้ pgAdmin การเชื่อมต่อผู้ดูแลเดิม เปิด Query Tool จากฐาน **flowsync** แล้วเปิด [migration_001.sql](migration_001.sql) และ Execute ทั้งไฟล์ ไฟล์จะหยุดหากเปิดจากฐานอื่น ตารางใหม่ใน schema `flowsync_app` เก็บสมาชิก เซสชัน และประวัติคำสั่ง PostgreSQL ให้บัญชี API สิทธิ์เฉพาะที่จำเป็นกับตารางเหล่านี้
- สร้าง helper แบบ **Toggle** ใน **Settings → Devices & services → Helpers** ใช้ Entity ID เช่น `input_boolean.flowsync_test` สำหรับทดสอบ เลือก helper ใหม่ที่ไม่มี Automation ผูกอยู่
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
| `control_helper` | Entity ID ของ Toggle helper ที่สร้าง เช่น `input_boolean.flowsync_test` |

## 3. ทดสอบผ่าน Swagger

1. เปิด **Open Web UI** จาก add-on บน origin HTTPS ที่ลงทะเบียนกับ Google แล้วคลิก **Google Login** ในคำอธิบาย Swagger เข้าด้วยบัญชีผู้ดูแล และคัดลอก FlowSync token ไปใส่ใน **Authorize** ใช้ค่า token อย่างเดียว เซสชันหมดอายุใน 8 ชั่วโมง
2. เรียก **GET /api/v1/me** แล้วตรวจว่าได้บทบาท `admin` เรียก **GET /api/v1/overview** และเส้นทาง history แล้วเทียบกับ HA States และ Chronograf
3. เรียก **POST /api/v1/admin/invitations** ด้วยอีเมลอีกบัญชีที่คุณใช้ทดสอบและบทบาท `member` ลงชื่อเข้าใช้บัญชีที่เชิญในโปรไฟล์เบราว์เซอร์แยก ตรวจว่าอ่านสถานะได้ ส่วน admin endpoints และการสั่ง helper ได้ HTTP 403
4. กลับไป Swagger ของผู้ดูแล เปิด **POST /api/v1/helpers/{entity_id}/commands** ใส่ Entity ID ของ helper แล้วกรอก JSON ด้านล่าง ใช้ UUID ใหม่ทุกครั้งที่ตั้งใจส่งคำสั่งใหม่ หากส่งซ้ำเพื่อเช็กผลคำสั่งเดิม ให้ใช้ UUID เดิม

```json
{
  "state": "on",
  "request_id": "7351adf1-43b5-4787-86e5-02a5d81be4bf",
  "confirm": true
}
```

5. ตรวจ `outcome` และ `observed_state` ในผลลัพธ์ แล้วเปิด **GET /api/v1/admin/commands** ดูผู้สั่งและเวลา หากผลเป็น `pending` หรือ `unconfirmed` ให้ตรวจสถานะ helper ก่อนส่งคำสั่งใหม่ ค่า `accepted` หมายถึง HA ตอบรับการเรียก service ส่วน `observed_state` คือสถานะที่อ่านได้หลังเรียก
6. ใช้ **POST /api/v1/auth/logout** ปิดเซสชันทดสอบ ถ้าต้องหยุดทดลอง ให้ Stop เฉพาะ FlowSync API รุ่นใหม่

ระหว่างทดสอบให้ใช้ Ingress ของ HA และเก็บไฟล์สำรองของค่าตั้งไว้ส่วนตัว ขั้นเผยแพร่ FlowSync API ผ่าน Tunnel และการเชื่อม Flutter เป็นงานติดตั้งลำดับถัดไป
