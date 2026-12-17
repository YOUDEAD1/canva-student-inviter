# دليل استخدام مفتاح API Claude في VS Code (Cline) و 9Router و Claude Code

إذا اشتريت باقة **API Claude** (مثل 10M / 50M / 100M / 100$ / 500$) وظهر لك في VS Code أنه يدعم GPT فقط أو لم يظهر Claude، فهذا لأنك تحتاج لاختيار **OpenAI Compatible** وكتابة معرف موديل Claude يدوياً في حقل `Model ID`.

## 1. الإعداد في VS Code (إضافة Cline)
1. ثبّت إضافة **Cline** في VS Code.
2. افتح إعدادات Cline واختر:
   - **API Provider**: `OpenAI Compatible`
   - **Base URL**: `https://api.mwapi.dev/v1`
   - **API Key**: ضع مفتاح الـ API الذي اشتريته (يبدأ بـ `sk-...`)
   - **Model ID**: اكتب معرف الموديل يدوياً، مثل: `claude-sonnet-4-6`

## 2. الموديلات المتاحة
- `claude-haiku-4-5-20251001`
- `claude-sonnet-4-6`
- `claude-sonnet-5`
- `claude-opus-4-6`
- `claude-opus-4-7`
- `claude-opus-4-8`
- `claude-opus-5`
- `claude-opus-5-5`

## 3. الإعداد في 9Router
1. افتح Provider واختر **Add Anthropic Compatible** أو **Add OpenAI Compatible**.
2. أدخل `Base URL: https://api.mwapi.dev/v1` ومفتاح الـ API الخاص بك واضغط **Create / Save**.
3. اضغط **Import Model** لتظهر جميع موديلات Claude المتاحة.

## 4. فحص الرصيد المتبقي
- يمكنك فحص رصيد التوكنز المتبقي عبر: `https://api.mwapi.dev/reseller` بإدخال مفتاحك.
