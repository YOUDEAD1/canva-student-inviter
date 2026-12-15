# Canva Student Inviter (`canva-student-inviter`)

أداة بايثون لإرسال دعوات المتعلمين (Students) في **Canva for Education** إلى قائمة الإيميلات التي تمرّرها في سطر الأوامر، باستخدام جلسة Chrome الحقيقية عبر `Playwright` (أو `Canva Admin API` لحسابات Enterprise / Districts / Campus).

## لماذا لا نفك تشفير ملف Cookies الخاص بكروم مباشرة؟

في إصدارات Google Chrome الحديثة على ويندوز (Chrome 127+) يتم تشفير الكوكيز بآلية **App-Bound Encryption (`v20`)** المحمية من النظام ولا يمكن قراءتها من خارج كروم بدون تجاوز حماية النظام. لذلك تستخدم الأداة آليتين مدعومتين رسمياً في كروم:

1. **ملف كروم المخصّص الدائم (الافتراضي):** تفتح الأداة نافذة Chrome حقيقية بملف `canva_chrome_profile`؛ تسجّل الدخول في كانفا **مرة واحدة فقط** وتُحفظ جلستك لكل المرات القادمة.
2. **الربط عبر CDP (`start_chrome_debug.cmd`):** تشغّل كروم مع `--remote-debugging-port=9222` وتسجّل دخولك في كانفا، ثم تتصل الأداة مباشرة بالجلسة المفتوحة عبر `--cdp-url http://127.0.0.1:9222`.

## التثبيت

```powershell
py -3.12 -m pip install -r requirements.txt
```

## أمثلة التشغيل

- تجربة آمنة (تعبئة الإيميلات واختيار دور المتعلم وأخذ لقطة شاشة دون إرسال فعلي):
  ```powershell
  py -3.12 run.py --dry-run student1@school.edu student2@school.edu
  ```
- إرسال فعلي لإيميلات من سطر الأوامر:
  ```powershell
  py -3.12 run.py student1@school.edu student2@school.edu
  ```
- أو من ملف نصي (إيميل في كل سطر):
  ```powershell
  py -3.12 run.py --file students.txt
  ```
- إذا شغّلت كروم عبر `start_chrome_debug.cmd`:
  ```powershell
  py -3.12 run.py --cdp-url http://127.0.0.1:9222 student1@school.edu
  ```
- فحص ومعايرة محددات واجهة كانفا على حسابك وحفظها في `logs/`:
  ```powershell
  py -3.12 run.py --calibrate
  ```
- وضع `Canva Admin API` (لحسابات Enterprise / Districts / Campus فقط):
  ```powershell
  py -3.12 run.py --mode admin-api student1@school.edu
  ```

> **ملاحظة مهمة:** محددات الواجهة (`SELECTORS`) في [config.py](inviter/config.py) للواجهة الإنجليزية (`Invite people` / `Enter email address...` / `Student` / `Send invitations`) تم التحقق منها حياً على حساب Canva Education؛ أما التسميات العربية فتبقى بدائل احتياطية للحسابات العربية.

## النشر على Render (Docker + Xvfb)

المشروع يتضمن [Dockerfile](Dockerfile) و[docker-entrypoint.sh](docker-entrypoint.sh) و[render.yaml](render.yaml) و[server.py](server.py) لتشغيل Playwright Chromium مع شاشة افتراضية `Xvfb :99` (بوضع `headless=False`) وواجهة ويب محمية بكلمة سر:

1. ارفع مجلد `canva-student-inviter` إلى مستودع GitHub ووصله بـ **Render -> New Blueprint** (أو **Web Service** بنوع `Docker`).
2. في إعدادات البيئة على Render:
   - تأكد من وجود `RENDER_APP_SECRET` (سيُنشأ تلقائياً عبر `render.yaml`).
   - ألصق محتوى `canva_cookies.json` في متغير `CANVA_COOKIES_JSON` (أو ألصقه في واجهة الويب عند الاستخدام).
   - اترك `CANVA_BROWSER_CHANNEL=""` فارغاً ليستخدم Playwright متصفح Chromium المثبّت داخل Docker.
3. بعد النشر افتح رابط الخدمة على Render، أدخل `RENDER_APP_SECRET` وإيميلات المتعلمين وجرّب أولاً بخيار `dry-run`.

ملاحظة: لأن تشغيل المتصفح داخل Docker يستهلك ذاكرة (~512MB+) وقد تتطلب كوكيز `cf_clearance` التحديث إذا تغير IP، يُفضّل وضع `starter` أو أعلى على Render وتجربة `dry-run` أولاً عند كل نشر.
