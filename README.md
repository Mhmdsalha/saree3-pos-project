# 🛒 FlowPOS

نظام كاشير متكامل للسوبرماركت مع واجهة React حديثة للديسكتوب والجوال ودعم مسح الباركود عبر الجوال.

---

## 📁 هيكل المشروع

```
supermarket-pos/
├── backend/          ← Python FastAPI (السيرفر)
└── frontend/         ← واجهة React للديسكتوب والجوال
```

---

## 🚀 تشغيل المشروع

### 1. Backend

```bash
cd backend
pip install -r requirements.txt
cp .env.example .env     # ثم ضع SECRET_KEY عشوائياً طويلاً
python seed.py          # إنشاء المدير وبيانات أولية
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

**بيانات الدخول الأولية:**
- المستخدم: `admin`
- كلمة السر: يولّدها `seed.py` عشوائياً ويعرضها مرة واحدة، أو تحددها بمتغير البيئة `ADMIN_PASSWORD`

### 2. Frontend React

```bash
cd frontend
npm install
npm run dev
```

أو بعد البناء من الـ backend:

- الديسكتوب: `/frontend-react/`
- الجوال: `/mobile-react/`

---

## 📱 ربط الجوال بالديسكتوب

1. شغّل البيكند على الحاسوب
2. افتح واجهة الديسكتوب وسجّل دخول
3. ستجد QR Code تلقائي في قسم الفاتورة
4. افتح التطبيق على الجوال وصوّر الـ QR
5. الجوال متصل الآن ✅

---

## 👤 الأدوار والصلاحيات

| الدور | الصلاحيات |
|-------|-----------|
| admin | كل الصلاحيات |
| supervisor | تعديل أسعار، تقارير، إلغاء فواتير |
| cashier | فتح فواتير ومسح باركود فقط |

---

## ⚡ التقنيات المستخدمة

| الطبقة | التقنية |
|--------|---------|
| Backend | Python 3.12 + FastAPI + SQLAlchemy |
| Database | SQLite (للتطوير) / PostgreSQL (للإنتاج) |
| Real-time | WebSocket مدمج |
| Auth | JWT + bcrypt |
| Frontend | React + Vite + TanStack Query |
| Mobile Scanner | Web APIs + Quagga2 + BarcodeDetector |
| Fonts | Cairo (Google Fonts) |

---

## 🔧 المتغيرات البيئية

```env
DATABASE_URL=sqlite:///./supermarket.db
SECRET_KEY=            # إلزامي: python -c "import secrets; print(secrets.token_urlsafe(48))"
```

القائمة الكاملة مع حدود خصم الكاشير والمرتجعات في [`backend/.env.example`](backend/.env.example).

---

## 🗄️ قاعدة البيانات والترقيات

- المخطط مصدره الوحيد Alembic (`backend/alembic/versions`). عند الإقلاع تُرقّى القاعدة تلقائياً بعد نسخة احتياطية في
  مجلد `backups` بجانبها، وإن فشلت الترقية تُستعاد النسخة ويتوقف الإقلاع.
- أي تعديل على `models.py` يحتاج migration جديدة: `alembic revision --autogenerate -m "..."` ثم `alembic check`.
- المخزون لا يُكتب مباشرة: كل تغيير يمر بـ `stock_movements`، ويُفحص عبر `GET /inventory/ledger-check`.

## 🧪 الاختبارات والبيانات التجريبية

```bash
cd backend
pip install -r requirements-dev.txt
ruff check . && pytest -q
python scripts/generate_demo_data.py     # demo.db: 120 يوماً من المبيعات، لا تلمس قاعدتك
```

طبقة بيانات الـ AI موثقة في [`backend/ai/semantic/schema_doc.md`](backend/ai/semantic/schema_doc.md).

---

## 📊 API Endpoints

| Method | Path | الوصف |
|--------|------|-------|
| POST | /auth/login | تسجيل دخول |
| GET | /products | قائمة المنتجات |
| GET | /products/barcode/{code} | بحث بالباركود |
| POST | /products | إضافة منتج |
| PUT | /products/{id} | تعديل منتج |
| GET | /users | قائمة المستخدمين |
| POST | /users | إضافة مستخدم |
| POST | /sessions/open | فتح جلسة |
| POST | /sessions/close | إغلاق جلسة |
| POST | /invoices | حفظ فاتورة |
| GET | /invoices | قائمة الفواتير |
| GET | /reports/daily | تقرير اليوم |
| WS | /ws/{token} | WebSocket للمزامنة |

---
