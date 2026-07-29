# Telegram → Facebook Relay

خدمة Python 3.12+ تراقب قناة Telegram وتنشر النصوص والصور والفيديو والألبومات إلى أي عدد من روابط Facebook، عبر جلسة متصفح Playwright محفوظة محليًا. لا تستخدم Graph API أو Access Tokens أو قاعدة بيانات.

## ما الذي تضمنه الخدمة؟

- معالجة الرسائل المفردة والألبومات من Telethon.
- تنزيل الوسائط إلى مجلد مؤقت وحذفه دائمًا بعد المحاولة.
- إعادة محاولة مستقلة لكل رابط Facebook بـ exponential backoff؛ فشل رابط لا يمنع بقية الروابط.
- ملف JSON ذري (`data/state.json`) يحفظ آخر ID، وسجلًا محدودًا بالرسائل المنشورة، وحالة التسليم لكل وجهة لمنع التكرار عند إعادة التشغيل.
- إعادة اتصال Telegram وتسجيل واضح إلى stdout (مناسب لـ systemd/journalctl).
- سجل دوّار UTF-8 في `logs/relay.log` (5 ملفات، 10MB للملف) مناسب للنصوص العربية.

## الإعداد على Ubuntu VPS

```bash
sudo apt update
sudo apt install -y python3.12 python3.12-venv
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install --with-deps chromium
cp .env.example .env
```

عدّل `.env` بالقيم الحقيقية. احصل على `TELEGRAM_API_ID` و`TELEGRAM_API_HASH` من my.telegram.org، وحدد القناة المصدر وروابط النشر في `FACEBOOK_DESTINATIONS`. يقبل المتغير أي عدد من الروابط مفصولة بفواصل، أو قيمة متعددة الأسطر مقتبسة. لا تُدخل أي بيانات حساسة في Git.
على VPS اجعل ملف الإعدادات مقروءًا لمالك الخدمة فقط: `chmod 600 .env`.

### إنشاء جلسة Facebook (مرة واحدة، على جهاز موثوق)

شغّل `python scripts/create_facebook_session.py`؛ سجّل الدخول يدويًا ثم اضغط Enter في الطرفية ليُحفظ `storage_state.json`. لا تشغّل هذه الخطوة على VPS غير موثوق.

انقل `storage_state.json` بأمان إلى مجلد المشروع واضبط `FACEBOOK_STORAGE_STATE`. تحقق أن الحساب يستطيع النشر فعليًا في كل رابط ضمن `FACEBOOK_DESTINATIONS`.

## التشغيل

```bash
pip install -r requirements.txt
python main.py
```

ثبّت Chromium ومكتبات نظام Ubuntu قبل تشغيل الخدمة: `python -m playwright install --with-deps chromium`. لا تحاول الخدمة تنزيل المتصفح أثناء التشغيل، حتى يبقى سلوك systemd قابلاً للتنبؤ.

## اختبار محلي

```bash
pytest -q
```

تختبر الاختبارات الـ checkpoint وإعادة المحاولة. أما Telegram وFacebook فيتطلبان قناة وجلسة حقيقيتين؛ قبل الإنتاج، انشر رسالة اختبار (نص وصورة وفيديو وألبوم) وتحقق في الوجهتين.

## systemd

انسخ [deploy/telegram-facebook-relay.service](deploy/telegram-facebook-relay.service) إلى `/etc/systemd/system/telegram-facebook-relay.service` وعدّل `User` و`Group` و`WorkingDirectory` و`ExecStart` إن لزم. أنشئ مجلدي `data` و`logs` وامنحهما للمستخدم نفسه؛ الوحدة تستخدم `EnvironmentFile` لقراءة `.env` ولا تسجل القيم الحساسة.

```ini
[Unit]
Description=Telegram Facebook Relay
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/opt/telegram-facebook-relay
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/telegram-facebook-relay/.venv/bin/python main.py
Restart=always
RestartSec=10
EnvironmentFile=/opt/telegram-facebook-relay/.env

[Install]
WantedBy=multi-user.target
```

ثم: `sudo systemctl daemon-reload && sudo systemctl enable --now telegram-facebook-relay` ومراقبة السجل: `journalctl -u telegram-facebook-relay -f`.

## ملاحظة تشغيلية

Facebook يغيّر واجهته دون إشعار؛ إن ظهر سجل "None of the configured UI selectors"، افتح الصفحة واحفظ selector صحيحًا في `FACEBOOK_COMPOSER_SELECTORS` أو `FACEBOOK_PUBLISH_SELECTORS` (قائمة CSS مفصولة بفواصل). انتهت صلاحية الجلسة؟ أنشئ `storage_state.json` من جديد.
