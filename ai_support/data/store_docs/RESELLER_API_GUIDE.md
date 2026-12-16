# LARA STOCK Reseller / Developer API — التوثيق الفعلي من `bot.py`

## 1. الفرق بين `store_price` و`your_price`
- **`store_price`**: هو **سعر الشراء الأساسي الفعلي** في متجر LARA STOCK، وهو السعر الذي يُخصم منه رصيدك عند استدعاء `POST /purchase` (بعد تطبيق خصومات الكمية `discount_tiers` وخصم مستوى `VIP` تلقائياً إذا كان لديك رصيد/رتبة VIP).
- **`your_price` و`price_locked`**:
  - `your_price` يقرأ من `api_pricing.sell_price` الخاص بحسابك، ويكون **`null`** (`price_locked: false`) طالما أنك لم تضبط سعراً مخصصاً للبيع في متجرك بعد.
  - `your_price` هو **سعر البيع الخاص بك أنت لعملائك** (يُعرض في الرد/واجهة متجرك)، **ولا يؤثر نهائياً** على المبلغ المخصوم من رصيدك في `POST /purchase`.
  - لا تحتاج لتفعيل "تسعير خاص" من الأدمن أو إيداع مبلغ معين لكي يظهر `your_price`؛ فقط اضبط سعر البيع الخاص بك للمنتجات من إعدادات التسعير في لوحة الـ API / نقطة التسعير، وسيظهر مباشرة مع `price_locked: true`.

## 2. نقاط النهاية الأساسية (Endpoints)
- `GET /products`: يعرض المنتجات المتوفرة، `store_price`، `your_price`، `price_locked`، `stock` (`"unlimited"` للمنتجات اليدوية أو العدد المتاح في `product_stock`)، و`discount_tiers`.
- `GET /balance`: يعرض رصيدك الحالي بالدولار.
- `POST /purchase`: يخصم `total` (المبني على `store_price` + خصم الكمية `discount_tiers` + خصم `VIP`) ذرياً من رصيدك ويسلم الأكواد أو ينشئ الطلب (`API_...`). يعيد `402 Insufficient balance` إذا كان الرصيد غير كافٍ، و`409 Not enough stock` إذا لم يكفِ المخزون.
- `GET /orders`: يعرض سجل طلبات الـ API الخاصة بك وحالتها (`completed`, `pending_manual`, `failed`).
