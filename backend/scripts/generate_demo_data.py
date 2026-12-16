"""
مولّد بيانات تجريبية واقعية لـ FlowPOS: لتطوير وتقييم مزايا الـ AI (المراحل 3 إلى 5).

    python scripts/generate_demo_data.py                     # demo.db: 120 يوماً، 300 منتج
    python scripts/generate_demo_data.py --days 30 --products 80 --db demo_small.db
    DATABASE_URL=sqlite:///./demo.db uvicorn main:app        # تشغيل النظام على البيانات التجريبية

- يكتب في ملف جديد فقط. --force يستبدل ملفاً أنشأه هذا السكربت نفسه، ولا يلمس أي قاعدة أخرى.
- المخطط من الـ migrations نفسها: نفس جداول الإنتاج و Views الـ AI.
- كل تغيير مخزون له حركة في stock_movements، ومجموع الحركات = المخزون (مفحوص في آخر التشغيل).
- واقعي: موسمية أسبوعية، ذروة بعد الراتب، ذروتان يومياً، منتجات رائجة وراكدة، نفاد حقيقي، توريد أسبوعي،
  تالف، جرد شهري، مرتجعات، آجل وتسديد، إلغاءات.
- شذوذات مزروعة عمداً لتقييم كشف الشذوذ (المرحلة 4)، موثّقة في <db>.anomalies.json.
- حتمي: نفس --seed و --end-date يعطيان نفس البيانات.
- لا يولّد دفعات (batches): منتجات الديمو بلا تتبع دفعات، وتاريخ الانتهاء على المنتج نفسه.

كلمة سر حسابات الديمو: متغير البيئة DEMO_PASSWORD، وإن لم يُحدَّد تُولَّد كلمة عشوائية وتُكتب
في <db>.credentials.txt (الملف متجاهَل في git).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import secrets
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# ═══════════════════════════════ كتالوج المنتجات ═══════════════════════════════
# (اسم القسم، أيقونة، لون، سريع التلف؟، موزون؟، [(منتج، سعر أساسي)]، [علامات]، [(حجم، معامل سعر)])
CATALOG = [
    ("ألبان وأجبان", "🥛", "#4F8EF7", True, False,
     [("حليب كامل الدسم", 6), ("حليب قليل الدسم", 6), ("لبن رائب", 5), ("لبنة", 9), ("جبنة بيضاء", 14),
      ("جبنة شيدر", 16), ("جبنة عكاوي", 18), ("زبادي", 3), ("قشطة", 7), ("زبدة", 12)],
     ["المراعي", "الصافي", "نادك", "الجنيدي", "حمودة"], [("صغير", 0.6), ("وسط", 1.0), ("كبير", 1.8)]),
    ("مخبوزات", "🍞", "#E8A33D", True, False,
     [("خبز عربي", 3), ("خبز توست", 5), ("كعك بالسمسم", 4), ("صمون", 3), ("كرواسان", 6), ("معمول", 12)],
     ["مخبز الأمل", "لوزين", "الطاحونة"], [("عادي", 1.0), ("عائلي", 1.7)]),
    ("خضار وفواكه", "🥬", "#2EB872", True, True,
     [("بندورة", 4), ("خيار", 4), ("بطاطا", 3), ("بصل", 3), ("ليمون", 6), ("تفاح أحمر", 8), ("موز", 6),
      ("برتقال", 5), ("عنب", 10), ("كوسا", 5), ("باذنجان", 4), ("فلفل حلو", 9), ("جزر", 4)],
     [], [("كغ", 1.0)]),
    ("لحوم ودواجن", "🍗", "#D9534F", True, True,
     [("دجاج كامل", 18), ("صدر دجاج", 28), ("لحم عجل مفروم", 45), ("لحم خروف", 60), ("كفتة", 40)],
     [], [("كغ", 1.0)]),
    ("معلبات", "🥫", "#A0522D", False, False,
     [("حمص حب", 4), ("فول مدمس", 4), ("تونة", 8), ("ذرة حلوة", 5), ("معجون طماطم", 4),
      ("فاصوليا حمراء", 4), ("مرتديلا", 9)],
     ["الكسيح", "كاليفورنيا جاردن", "هاينز", "قودي"], [("علبة", 1.0), ("عبوة توفير ×3", 2.7)]),
    ("أرز وحبوب ومعكرونة", "🌾", "#C9A227", False, False,
     [("أرز بسمتي", 14), ("أرز مصري", 9), ("عدس أحمر", 7), ("برغل", 6), ("سكر", 5), ("طحين", 5),
      ("معكرونة سباغيتي", 4), ("شعيرية", 3)],
     ["أبو كاس", "الوليمة", "الضحى", "بريلا"], [("1 كغ", 1.0), ("2 كغ", 1.9), ("5 كغ", 4.5)]),
    ("زيوت وتوابل", "🫒", "#6B8E23", False, False,
     [("زيت زيتون", 35), ("زيت ذرة", 18), ("زيت دوار الشمس", 16), ("ملح", 2), ("فلفل أسود", 6),
      ("كمون", 6), ("زعتر", 10), ("سماق", 8), ("بهارات مشكلة", 7)],
     ["عافية", "الحلو", "سدو"], [("صغير", 1.0), ("كبير", 2.2)]),
    ("مشروبات", "🥤", "#17A2B8", False, False,
     [("مياه معدنية", 1.5), ("كولا", 3), ("عصير برتقال", 5), ("عصير مانجو", 5), ("مشروب طاقة", 8),
      ("شاي أسود", 12), ("قهوة عربية", 25), ("نسكافيه", 20)],
     ["نستله", "ربيع", "الربيع", "ليبتون"], [("فردي", 1.0), ("عائلي", 3.2)]),
    ("سناكات وحلويات", "🍫", "#8E44AD", False, False,
     [("شيبس", 2.5), ("بسكويت", 3), ("شوكولاتة", 4), ("ويفر", 2), ("مكسرات مشكلة", 15), ("بزر", 8),
      ("علكة", 1), ("كيك", 3)],
     ["ليز", "أولكر", "جالكسي", "تيفاني"], [("صغير", 1.0), ("كبير", 2.5)]),
    ("منظفات", "🧴", "#20C997", False, False,
     [("مسحوق غسيل", 25), ("سائل جلي", 9), ("معطر أرضيات", 10), ("كلور", 7), ("مناديل ورقية", 6),
      ("محارم مطبخ", 8), ("أكياس قمامة", 7)],
     ["تايد", "فيري", "كلوركس", "فاين"], [("عادي", 1.0), ("حجم اقتصادي", 2.3)]),
    ("عناية شخصية", "🧼", "#FD7E14", False, False,
     [("شامبو", 18), ("صابون", 4), ("معجون أسنان", 9), ("فرشاة أسنان", 6), ("مزيل عرق", 15),
      ("حفاضات أطفال", 45), ("فوط صحية", 14)],
     ["هيد آند شولدرز", "لوكس", "سيجنال", "بامبرز"], [("عادي", 1.0), ("عبوة كبيرة", 1.9)]),
    ("مجمدات", "🧊", "#5BC0DE", False, False,
     [("خضار مشكلة مجمدة", 9), ("بطاطا مقلية مجمدة", 10), ("دجاج ناغتس", 18), ("بيتزا مجمدة", 20),
      ("آيس كريم", 12)],
     ["ساديا", "دوزان", "أمريكانا"], [("وسط", 1.0), ("عائلي", 1.9)]),
]

FIRST_NAMES = ["محمد", "أحمد", "خالد", "عمر", "يوسف", "إبراهيم", "علي", "حسن", "سامي", "رامي", "فادي", "مازن",
               "سارة", "مريم", "نور", "هبة", "رنا", "ليلى", "دانا", "آمنة", "فاطمة", "ريم", "جنى", "سلمى"]
FAMILY_NAMES = ["الخطيب", "النجار", "العلي", "حداد", "منصور", "عودة", "الشريف", "صالح", "عيسى", "قاسم",
                "يونس", "البزور", "دويكات", "الأحمد", "سليمان", "زيدان", "عابد", "حمدان", "نصار", "جابر"]
SUPPLIERS = ["شركة الأمل للتوزيع", "مؤسسة الريان التجارية", "الوطنية للمواد الغذائية", "شركة الجودة للألبان",
             "مخابز الطاحونة", "مزارع الخير", "دار النظافة للمنظفات", "التوزيع الحديث"]


def unique_name(first: str, family: str, used: set[str]) -> str:
    """اسم لا يتكرر، بلا سحب عشوائي إضافي: المتاجر المولّدة ببذرة معيّنة تبقى كما هي في بقية بياناتها."""
    start = FAMILY_NAMES.index(family)
    for step in range(len(FAMILY_NAMES)):
        name = f"{first} {FAMILY_NAMES[(start + step) % len(FAMILY_NAMES)]}"
        if name not in used:
            break
    used.add(name)
    return name


WEEKDAY_FACTOR = {0: 0.92, 1: 0.90, 2: 0.95, 3: 1.15, 4: 1.45, 5: 1.30, 6: 0.95}   # Python: 0=الإثنين … 4=الجمعة
HOUR_WEIGHTS = {7: 2, 8: 4, 9: 6, 10: 8, 11: 9, 12: 9, 13: 7, 14: 5, 15: 5, 16: 6, 17: 8, 18: 10,
                19: 11, 20: 10, 21: 8, 22: 5, 23: 2}
RETURN_REASONS = ["منتج تالف", "تاريخ منتهي", "الزبون غيّر رأيه", "خطأ في الطلب", "عيب في التغليف"]


def ean13(body12: str) -> str:
    total = sum(int(digit) * (3 if index % 2 else 1) for index, digit in enumerate(body12))
    return body12 + str((10 - total % 10) % 10)


class Gen:
    def __init__(self, args):
        self.a = args
        self.r = random.Random(args.seed)
        self.rows: dict[str, list[tuple]] = defaultdict(list)
        self.ids: dict[str, int] = defaultdict(int)
        self.anomalies: list[dict] = []
        from services.timezone_service import LOCAL_TIMEZONE
        self.tz = LOCAL_TIMEZONE

    # ── أدوات ──
    def nid(self, table: str) -> int:
        self.ids[table] += 1
        return self.ids[table]

    def utc(self, local: datetime) -> datetime:
        return local.replace(tzinfo=self.tz).astimezone(timezone.utc).replace(tzinfo=None)

    @staticmethod
    def ts(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%d %H:%M:%S.%f")

    def poisson(self, lam: float) -> int:
        if lam > 50:
            return max(0, int(round(self.r.gauss(lam, math.sqrt(lam)))))
        L, k, p = math.exp(-lam), 0, 1.0
        while True:
            p *= self.r.random()
            if p <= L:
                return k
            k += 1

    def money(self, v: float) -> float:
        return round(v + 1e-9, 2)

    # ═══ بيانات أساسية ═══
    def build_master(self, password_hash: str, start_local: datetime):
        created = self.ts(self.utc(start_local - timedelta(days=30)))
        self.users = {}
        for username, name, role, num in [
            ("manager", "وسيم الخطيب", "admin", None), ("supervisor1", "سامر حداد", "supervisor", None),
            ("cashier1", "أحمد قاسم", "cashier", 1), ("cashier2", "ليلى يونس", "cashier", 2),
            ("cashier3", "خالد النجار", "cashier", 3), ("cashier4", "رنا عابد", "cashier", 4),
        ]:
            uid = self.nid("users")
            self.users[username] = uid
            self.rows["users"].append((uid, name, username, None, password_hash, role, num, 1, created, 0))

        self.products = []
        cat_specs = []
        for cname, icon, color, perishable, weighted, items, brands, sizes in CATALOG:
            cid = self.nid("categories")
            self.rows["categories"].append((cid, cname, icon, color))
            combos = []
            for base, price in items:
                if brands:
                    for b in brands:
                        for sname, mult in sizes:
                            combos.append((f"{base} {b} {sname}".strip(), price * mult))
                else:
                    combos.append((f"{base}", price))
            self.r.shuffle(combos)
            cat_specs.append((cid, cname, perishable, weighted, combos))

        # توزيع المنتجات على الأقسام بالتناوب حتى نصل للعدد المطلوب
        n_target, i = self.a.products, 0
        while len(self.products) < n_target and any(c[4] for c in cat_specs):
            cid, cname, perishable, weighted, combos = cat_specs[i % len(cat_specs)]
            i += 1
            if not combos:
                continue
            name, base_price = combos.pop()
            pid = self.nid("products")
            price = self.money(base_price * self.r.uniform(0.9, 1.15))
            margin = self.r.uniform(0.12, 0.35)
            pop = self.r.lognormvariate(0, 1.0)            # Zipf تقريباً
            if cname in ("مخبوزات", "خضار وفواكه", "ألبان وأجبان", "مشروبات"):
                pop *= 2.2
            self.products.append({
                "id": pid, "name": name, "cat": cid, "cat_name": cname, "price": price,
                "cost": self.money(price * (1 - margin)), "weighted": weighted, "perishable": perishable,
                "pop": pop, "stock": 0.0, "unit": "كغ" if weighted else "قطعة",
                "barcode": ean13(f"2{self.a.seed % 100:02d}{pid:09d}"),
            })

        total_pop = sum(p["pop"] for p in self.products)
        for p in self.products:
            p["w"] = p["pop"] / total_pop
        self.cum_weights, acc = [], 0.0
        for p in self.products:
            acc += p["w"]
            self.cum_weights.append(acc)

        # موردون: كل مورد يغطي أقساماً، ويورّد في يوم ثابت أسبوعياً (المخبز والخضار أكثر)
        self.suppliers = []
        cats = [c[0] for c in cat_specs]
        assign = {cats[0]: 3, cats[1]: 4, cats[2]: 5, cats[3]: 5}
        for sname in SUPPLIERS:
            sid = self.nid("suppliers")
            self.rows["suppliers"].append((sid, sname, f"05{self.r.randint(10000000, 99999999)}", None, 1, created, created))
            self.suppliers.append({"id": sid, "name": sname, "cats": set(), "days": set()})
        for cid in cats:
            s = self.suppliers[assign.get(cid, self.r.choice([0, 1, 2, 6, 7]))]
            s["cats"].add(cid)
        for s in self.suppliers:
            perish = any(c in (cats[0], cats[1], cats[2], cats[3]) for c in s["cats"])
            n_days = 3 if perish else 1
            s["days"] = set(self.r.sample(range(7), n_days))
        self.supplier_of = {cid: s for s in self.suppliers for cid in s["cats"]}

        self.customers = []
        used_phones, used_names = set(), set()
        for _ in range(self.a.customers):
            cid = self.nid("customers")
            name = unique_name(self.r.choice(FIRST_NAMES), self.r.choice(FAMILY_NAMES), used_names)
            while (phone := f"059{self.r.randint(1000000, 9999999)}") in used_phones:
                pass
            used_phones.add(phone)
            self.customers.append({"id": cid, "name": name, "phone": phone, "loyal": self.r.random() < 0.3})
            self.rows["customers"].append((cid, name, phone, "inactive", created, created))

    # ═══ المخزون ═══
    def move(self, p, delta, reason, ref_type, ref_id, user_id, when_local, unit_cost=None, note=None):
        delta = round(delta, 3)
        p["stock"] = round(p["stock"] + delta, 3)
        self.rows["stock_movements"].append((
            self.nid("stock_movements"), p["id"], reason, abs(delta), unit_cost, ref_type, ref_id,
            note, user_id, self.ts(self.utc(when_local)), when_local.date().isoformat(),
        ))

    def daily_demand(self, p) -> float:
        # وحدات يومياً: متوسط السلة ≈ 3.6 بنود × 2.5 قطعة (أو ≈ 1.4 كغ للموزون)
        return p["w"] * self.base_invoices * (5.0 if p["weighted"] else 8.5) * 1.1

    # ═══ الحلقة اليومية ═══
    def simulate(self, start: date, days: int):
        a, r = self.a, self.r
        self.base_invoices = a.invoices_per_day
        admin, sup = self.users["manager"], self.users["supervisor1"]
        cashiers_am = [self.users["cashier1"], self.users["cashier2"]]
        cashiers_pm = [self.users["cashier3"], self.users["cashier4"]]

        # ── شذوذات مزروعة (أيام نسبية من البداية) ──
        def day_at(frac):
            return start + timedelta(days=max(7, min(days - 3, int(days * frac))))
        refund_abuse = (day_at(0.55), day_at(0.55) + timedelta(days=9))
        discount_day = day_at(0.35)
        cancel_day = day_at(0.70)
        shrink_day = day_at(0.62)
        price_day = day_at(0.45)
        spike_start = day_at(0.80)
        outage_day = day_at(0.25)
        expensive = sorted((p for p in self.products if not p["weighted"]), key=lambda p: -p["price"])
        shrink_product = expensive[0]
        price_product = sorted(self.products, key=lambda p: -p["w"])[3]
        spike_product = sorted((p for p in self.products if not p["perishable"]), key=lambda p: -p["w"])[5]
        refund_cashier, discount_user, cancel_cashier = self.users["cashier4"], sup, self.users["cashier3"]
        planted_refunds, planted_discounts, planted_cancels = [], [], []
        self.anomalies += [
            {"type": "sales_drop", "date": outage_day.isoformat(),
             "description": "انقطاع كهرباء: المبيعات حوالي 30% من الطبيعي"},
            {"type": "discount_abuse", "date": discount_day.isoformat(), "user_id": discount_user,
             "description": "خصومات 25-40% على فواتير مسائية كثيرة بحساب المشرف"},
            {"type": "price_manipulation", "date": price_day.isoformat(), "product_id": price_product["id"],
             "description": f"'{price_product['name']}' بيع بنصف سعره الرسمي طوال اليوم"},
            {"type": "refund_abuse", "date_from": refund_abuse[0].isoformat(), "date_to": refund_abuse[1].isoformat(),
             "user_id": refund_cashier,
             "description": "الكاشير يرجع نقداً منتجات غالية من فواتيره بعد دقائق من البيع"},
            {"type": "shrinkage", "date": shrink_day.isoformat(), "product_id": shrink_product["id"],
             "description": f"فقدان غير مبرر لـ '{shrink_product['name']}' (تعديل جرد سالب كبير)"},
            {"type": "cancellation_burst", "date": cancel_day.isoformat(), "user_id": cancel_cashier,
             "description": "إلغاءات كثيرة لفواتير الكاشير بعد الساعة 22:00"},
            {"type": "demand_spike", "date_from": spike_start.isoformat(),
             "date_to": (spike_start + timedelta(days=2)).isoformat(), "product_id": spike_product["id"],
             "description": f"طلب ×5 على '{spike_product['name']}' لثلاثة أيام (عرض/ذعر شرائي)"},
        ]

        # ── رصيد افتتاحي (≈ 18 يوماً من الطلب) ──
        open_local = datetime.combine(start - timedelta(days=1), datetime.min.time()).replace(hour=20)
        for p in self.products:
            qty = self.daily_demand(p) * r.uniform(12, 24)
            qty = round(qty, 3) if p["weighted"] else max(12, math.ceil(qty))
            self.move(p, qty, "opening_balance", "manual", None, admin, open_local, p["cost"], "رصيد افتتاحي")
            p["min_stock"] = max(2, int(self.daily_demand(p) * 3)) if not p["weighted"] else max(2, int(self.daily_demand(p) * 2))

        recent = []            # فواتير قابلة للإرجاع: (inv_id, local_dt, cashier, lines, final, total)
        self.inv_state = {}    # inv_id → dict
        unpaid = []

        for day_i in range(days):
            d = start + timedelta(days=day_i)
            trend = 1 + 0.0015 * day_i
            payday = 1.15 if d.day <= 5 else (0.93 if d.day >= 24 else 1.0)
            mult = WEEKDAY_FACTOR[d.weekday()] * trend * payday * r.uniform(0.9, 1.1)
            if d == outage_day:
                mult *= 0.3
            events = []

            # 1) توريد الموردين صباحاً
            for s in self.suppliers:
                if d.weekday() in s["days"]:
                    events.append((datetime.combine(d, datetime.min.time()).replace(hour=7, minute=r.randint(0, 50)),
                                   "purchase", s))
            # 2) المبيعات
            n_inv = self.poisson(self.base_invoices * mult)
            hours = list(HOUR_WEIGHTS)
            hw = [HOUR_WEIGHTS[h] for h in hours]
            for _ in range(n_inv):
                h = r.choices(hours, hw)[0]
                t = datetime.combine(d, datetime.min.time()).replace(hour=h, minute=r.randint(0, 59), second=r.randint(0, 59))
                events.append((t, "sale", None))
            # 3) مرتجعات لفواتير الأيام السابقة
            recent = [x for x in recent if (d - x["dt"].date()).days <= 7 and not self.inv_state[x["id"]]["cancelled"]]
            for x in recent:
                if x["dt"].date() < d and r.random() < 0.0025:
                    events.append((datetime.combine(d, datetime.min.time()).replace(
                        hour=r.randint(9, 21), minute=r.randint(0, 59)), "return", x))
            # 4) تالف أسبوعي للمنتجات سريعة التلف (الخميس مساءً)
            if d.weekday() == 3:
                events.append((datetime.combine(d, datetime.min.time()).replace(hour=22, minute=30), "waste", None))
            # 5) جرد آخر الشهر
            if (d + timedelta(days=1)).day == 1:
                events.append((datetime.combine(d, datetime.min.time()).replace(hour=23, minute=15), "stocktake", None))
            if d == shrink_day:
                events.append((datetime.combine(d, datetime.min.time()).replace(hour=23, minute=40), "shrink", None))
            # 6) تسديد ديون مستحقة
            events.append((datetime.combine(d, datetime.min.time()).replace(hour=12), "collect", None))

            events.sort(key=lambda e: e[0])
            sessions_today = defaultdict(lambda: {"count": 0, "sales": 0.0, "returns": 0, "ret_total": 0.0,
                                                  "first": None, "last": None})
            for t, kind, payload in events:
                if kind == "purchase":
                    self._purchase(payload, t, admin)
                elif kind == "sale":
                    cashier = r.choice(cashiers_am if t.hour < 15 else cashiers_pm)
                    discount_mode = d == discount_day and t.hour >= 17 and r.random() < 0.6
                    if discount_mode:
                        cashier = discount_user
                    res = self._sale(t, cashier, d, price_day, price_product, spike_start, spike_product, discount_mode)
                    if not res:
                        continue
                    if discount_mode:
                        planted_discounts.append(res["id"])
                    sess = sessions_today[cashier]
                    sess["count"] += 1
                    sess["sales"] += res["final"]
                    sess["first"] = sess["first"] or t
                    sess["last"] = t
                    if not res["paid"]:
                        unpaid.append((res["id"], d + timedelta(days=r.randint(3, 30))))
                    recent.append(res)
                    # إلغاءات طبيعية نادرة + دفعة إلغاءات مزروعة
                    burst = d == cancel_day and cashier == cancel_cashier and t.hour >= 22
                    if (burst and r.random() < 0.7) or (r.random() < 0.003 and t.hour < 23):
                        self._cancel(res, t + timedelta(minutes=r.randint(2, 40)), sup,
                                     "طلب الزبون" if not burst else r.choice(["خطأ إدخال", "الزبون لم يدفع", "تكرار"]))
                        if burst:
                            planted_cancels.append(res["id"])
                    # شذوذ: إرجاع نقدي لمنتجات غالية من فواتير الكاشير نفسه بعد دقائق
                    if refund_abuse[0] <= d <= refund_abuse[1] and cashier == refund_cashier \
                            and res["final"] > 40 and r.random() < 0.35:
                        rid = self._return(res, t + timedelta(minutes=r.randint(3, 15)), refund_cashier,
                                           full=True, reason="الزبون غيّر رأيه", method="cash")
                        if rid:
                            planted_refunds.append(rid)
                            sess["returns"] += 1
                elif kind == "return":
                    who = r.choice(cashiers_am if t.hour < 15 else cashiers_pm)
                    rid = self._return(payload, t, who, full=r.random() < 0.4, reason=r.choice(RETURN_REASONS),
                                       method=r.choice(["cash", "cash", "card"]))
                    if rid:
                        sessions_today[who]["returns"] += 1
                elif kind == "waste":
                    for p in self.products:
                        if p["perishable"] and p["stock"] > 0 and r.random() < 0.35:
                            q = p["stock"] * r.uniform(0.02, 0.08)
                            q = round(q, 3) if p["weighted"] else math.floor(q)
                            if q > 0:
                                self.move(p, -q, "writeoff", "manual", None, sup, t, p["cost"], "تالف/منتهي")
                elif kind == "stocktake":
                    for p in self.products:
                        if p["stock"] > 5 and r.random() < 0.15:
                            q = max(1, int(p["stock"] * r.uniform(0.005, 0.03))) if not p["weighted"] \
                                else round(p["stock"] * r.uniform(0.005, 0.03), 3)
                            self.move(p, -q, "adjustment_out", "manual", None, admin, t, None, "فرق جرد شهري")
                elif kind == "shrink":
                    q = min(shrink_product["stock"], max(12, int(self.daily_demand(shrink_product) * 6)))
                    if q > 0:
                        self.move(shrink_product, -q, "adjustment_out", "manual", None, sup, t, None, "تعديل جرد")
                elif kind == "collect":
                    still = []
                    for inv_id, due in unpaid:
                        st = self.inv_state[inv_id]
                        if st["cancelled"]:
                            continue
                        if due <= d and r.random() < 0.85:
                            st["paid"] = True
                        else:
                            still.append((inv_id, due))
                    unpaid = still

            for uid, s in sessions_today.items():
                if not s["first"]:
                    continue
                opened = s["first"] - timedelta(minutes=r.randint(5, 25))
                closed = s["last"] + timedelta(minutes=r.randint(5, 25))
                self.rows["sessions"].append((
                    self.nid("sessions"), uid, secrets.token_urlsafe(24), 0,
                    self.ts(self.utc(opened)), self.ts(self.utc(closed)), self.ts(self.utc(closed)),
                    s["count"], self.money(s["sales"]), "logout", 0,
                ))

        for an in self.anomalies:
            if an["type"] == "refund_abuse":
                an["return_ids"] = planted_refunds
            elif an["type"] == "discount_abuse":
                an["invoice_ids"] = planted_discounts
            elif an["type"] == "cancellation_burst":
                an["invoice_ids"] = planted_cancels

    # ── عمليات ──
    def _purchase(self, s, t, user):
        r = self.r
        lines = []
        for p in self.products:
            if p["cat"] not in s["cats"]:
                continue
            dd = self.daily_demand(p)
            interval = 7 / max(1, len(s["days"]))
            # المنتجات بطيئة الحركة تُطلب بالكرتونة: حد أدنى للطلب ونقطة إعادة طلب
            case = 0 if p["weighted"] else (12 if dd < 2 else 24)
            reorder_point = max(dd * (interval + 4), case / 2)
            if p["stock"] > reorder_point:
                continue
            # ~8% من الطلبيات ناقصة (خطأ تقدير/نقص عند المورد) → نفاد حقيقي يتعلمه التنبؤ
            short = r.random() < 0.08
            target = dd * (interval + (1 if short else r.choice([6, 8, 10])))
            qty = max(target - max(0.0, p["stock"]), case)
            if qty <= 0:
                continue
            qty = round(qty, 3) if p["weighted"] else math.ceil(qty)
            cost = self.money(p["cost"] * r.uniform(0.95, 1.06))
            lines.append((p, qty, cost))
        if not lines:
            return
        pid = self.nid("purchases")
        total = 0.0
        for p, qty, cost in lines:
            line_total = self.money(qty * cost)
            total += line_total
            self.rows["purchase_items"].append((self.nid("purchase_items"), pid, p["id"], qty, cost, line_total))
            self.move(p, qty, "purchase", "purchase", pid, user, t, cost)
            p["last_cost"] = cost
        utc = self.ts(self.utc(t))
        self.rows["purchases"].append((
            pid, s["id"], f"S{s['id']}-{pid:05d}", utc, "confirmed", self.money(total), 0, self.money(total),
            user, user, utc, utc, utc,
        ))

    def _sale(self, t, cashier, d, price_day, price_product, spike_start, spike_product, discount_mode):
        r = self.r
        n_lines = 1 + self.poisson(2.6)
        chosen: dict[int, float] = {}
        for _ in range(n_lines):
            idx = min(len(self.products) - 1, self._bisect(r.random()))
            p = self.products[idx]
            q = round(r.uniform(0.25, 2.5), 3) if p["weighted"] else r.choices([1, 1, 1, 2, 2, 3, 4, 6], k=1)[0]
            chosen[p["id"]] = chosen.get(p["id"], 0) + q
        if spike_start <= d <= spike_start + timedelta(days=2) and r.random() < 0.35:
            chosen[spike_product["id"]] = chosen.get(spike_product["id"], 0) + r.choice([3, 4, 6, 8])

        lines = []
        by_id = self.pmap
        for pid, q in chosen.items():
            p = by_id[pid]
            if p["stock"] <= 0:
                continue               # نفاد → بيع ضائع
            if q > p["stock"]:
                q = round(p["stock"], 3) if p["weighted"] else math.floor(p["stock"])
            if q <= 0:
                continue
            price = p["price"]
            if d == price_day and pid == price_product["id"]:
                price = self.money(price * 0.5)
            lines.append((p, q, price, self.money(q * price)))
        if not lines:
            return None

        total = self.money(sum(x[3] for x in lines))
        discount = 0.0
        if discount_mode:
            discount = self.money(total * r.uniform(0.25, 0.40))
        elif r.random() < 0.08:
            discount = self.money(total * r.uniform(0.01, 0.05))
        final = self.money(total - discount)
        customer = None
        paid = True
        if r.random() < 0.04:
            customer = r.choice(self.customers)
            paid = False
        elif r.random() < 0.25:
            pool = [c for c in self.customers if c["loyal"]] or self.customers
            customer = r.choice(pool)
        method = r.choices(["cash", "card", "digital"], [65, 28, 7])[0] if paid else "cash"

        inv_id = self.nid("invoices")
        utc = self.utc(t)
        item_rows = []
        for p, q, price, sub in lines:
            iid = self.nid("invoice_items")
            item_rows.append({"id": iid, "p": p, "q": q, "price": price, "sub": sub, "ret": 0.0})
        agg = defaultdict(float)
        for it in item_rows:
            agg[it["p"]["id"]] += it["q"]
        for pid, q in agg.items():
            p = by_id[pid]
            self.move(p, -q, "sale", "invoice", inv_id, cashier, t, p.get("last_cost", p["cost"]))
        self.inv_state[inv_id] = {
            "id": inv_id, "cashier": cashier, "customer": customer, "method": method, "total": total,
            "discount": discount, "final": final, "paid": paid, "cancelled": False, "cancel": None,
            "returned": 0.0, "utc": utc, "bd": t.date().isoformat(), "items": item_rows,
        }
        return {"id": inv_id, "dt": t, "final": final, "paid": paid}

    def _bisect(self, x: float) -> int:
        lo, hi = 0, len(self.cum_weights) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if self.cum_weights[mid] < x:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _cancel(self, res, t, user, reason):
        st = self.inv_state[res["id"]]
        if st["cancelled"] or st["returned"] > 0:
            return
        st["cancelled"] = True
        st["cancel"] = (user, self.utc(t), reason)
        agg = defaultdict(float)
        for it in st["items"]:
            agg[it["p"]["id"]] += it["q"] - it["ret"]
        for pid, q in agg.items():
            if q > 0:
                self.move(self.pmap[pid], q, "sale_cancel", "invoice", st["id"], user, t)

    def _return(self, res, t, user, full, reason, method):
        st = self.inv_state[res["id"]]
        if st["cancelled"]:
            return None
        paid_ratio = st["final"] / st["total"] if st["total"] else 0
        plan = []
        for it in st["items"]:
            avail = round(it["q"] - it["ret"], 3)
            if avail <= 0:
                continue
            if full:
                q = avail
            elif self.r.random() < 0.5:
                q = round(avail * self.r.uniform(0.3, 1), 3) if it["p"]["weighted"] else max(1, int(avail // 2))
            else:
                continue
            plan.append((it, min(q, avail)))
        if not plan:
            return None
        rid = self.nid("invoice_returns")
        refund = 0.0
        for it, q in plan:
            sub = self.money(it["price"] * q * paid_ratio)
            refund += sub
            it["ret"] = round(it["ret"] + q, 3)
            self.rows["invoice_return_items"].append((self.nid("invoice_return_items"), rid, it["id"], it["p"]["id"],
                                                      q, it["price"], sub))
            self.move(it["p"], q, "sale_return", "return", rid, user, t)
        refund = min(self.money(refund), self.money(st["final"] - st["returned"]))
        st["returned"] = self.money(st["returned"] + refund)
        self.rows["invoice_returns"].append((rid, st["id"], user, refund, reason, method,
                                             self.ts(self.utc(t)), t.date().isoformat()))
        return rid

    # ═══ الكتابة ═══
    def finalize(self, start_local: datetime):
        created = self.ts(self.utc(start_local - timedelta(days=30)))
        expiry_base = start_local + timedelta(days=self.a.days)
        for p in self.products:
            expiry = None
            if p["perishable"] and not p["weighted"]:
                expiry = self.ts(expiry_base + timedelta(days=self.r.randint(-3, 20)))
            elif not p["weighted"] and self.r.random() < 0.3:
                expiry = self.ts(expiry_base + timedelta(days=self.r.randint(30, 400)))
            self.rows["products"].append((
                p["id"], None if p["weighted"] else p["barcode"], p["name"], p["cat"], p.get("last_cost", p["cost"]), p["price"],
                p["stock"], p["min_stock"], p["unit"], int(p["weighted"]), 1, int(expiry is not None), 0, expiry,
                self.supplier_of[p["cat"]]["id"], 1, created, created,
            ))
        for st in self.inv_state.values():
            c = st["customer"]
            cancel_by, cancel_at, cancel_reason = st["cancel"] or (None, None, None)
            self.rows["invoices"].append((
                st["id"], st["cashier"], c["name"] if c else None, c["phone"] if c else None, st["method"],
                st["total"], st["discount"], 0, 0, st["final"], None, int(st["cancelled"]), int(st["paid"]),
                int(st["returned"] >= st["final"] > 0), st["returned"], None, self.ts(st["utc"]), st["bd"],
                cancel_by, self.ts(cancel_at) if cancel_at else None, cancel_reason,
            ))
            for it in st["items"]:
                self.rows["invoice_items"].append((it["id"], st["id"], it["p"]["id"], it["q"], it["price"],
                                                   it["sub"]))

    def write(self, conn: sqlite3.Connection):
        order = ["users", "categories", "suppliers", "products", "customers", "sessions", "invoices",
                 "invoice_items", "invoice_returns", "invoice_return_items", "purchases", "purchase_items",
                 "stock_movements"]
        cols = {
            "users": "id,name,username,phone,hashed_password,role,cashier_number,is_active,created_at,token_version",
            "categories": "id,name,icon,color",
            "products": "id,barcode,name,category_id,buy_price,price,stock,min_stock,unit,is_weighted,is_sellable,"
                        "track_expiry,track_batch,expiry_date,default_supplier_id,is_active,created_at,updated_at",
            "suppliers": "id,name,phone,notes,is_active,created_at,updated_at",
            "customers": "id,customer_name,phone_number,telegram_activation_status,created_at,updated_at",
            "sessions": "id,user_id,session_token,is_active,opened_at,closed_at,last_activity_at,invoices_count,"
                        "total_sales,disconnect_reason,is_abnormal",
            "invoices": "id,cashier_id,customer_name,customer_phone,payment_method,total,discount,tax_rate,tax_amount,"
                        "final_total,notes,is_cancelled,is_paid,is_returned,returned_amount,offline_uuid,created_at,"
                        "business_date,cancelled_by,cancelled_at,cancel_reason",
            "invoice_items": "id,invoice_id,product_id,quantity,price,subtotal",
            "invoice_returns": "id,original_invoice_id,cashier_id,total_refunded,reason,refund_method,created_at,business_date",
            "invoice_return_items": "id,return_id,invoice_item_id,product_id,quantity,price,subtotal",
            "purchases": "id,supplier_id,invoice_number,purchase_date,status,subtotal,discount_amount,total_amount,"
                         "created_by,confirmed_by,confirmed_at,created_at,updated_at",
            "purchase_items": "id,purchase_id,product_id,quantity,purchase_price,line_total",
            "stock_movements": "id,product_id,movement_type,quantity,unit_cost,reference_type,reference_id,reason,"
                               "created_by,created_at,business_date",
        }
        with conn:
            for t in order:
                rows = self.rows.get(t, [])
                if rows:
                    ph = ",".join("?" * len(rows[0]))
                    conn.executemany(f"INSERT INTO {t} ({cols[t]}) VALUES ({ph})", rows)  # noqa: S608


def verify(conn: sqlite3.Connection) -> dict:
    def one(sql: str) -> int:
        return conn.execute(sql).fetchone()[0]

    return {
        "ledger_mismatches": one("""
            SELECT COUNT(*) FROM v_stock s LEFT JOIN (
                SELECT product_id, SUM(qty_delta) AS total FROM v_stock_movements GROUP BY product_id
            ) m ON m.product_id = s.product_id WHERE ABS(s.stock - COALESCE(m.total, 0)) > 0.0005"""),
        "invoice_total_mismatches": one("""
            SELECT COUNT(*) FROM v_invoices v WHERE ABS(v.gross_total - (
                SELECT COALESCE(SUM(subtotal), 0) FROM invoice_items x WHERE x.invoice_id = v.invoice_id)) > 0.011"""),
        "negative_stock": one("SELECT COUNT(*) FROM products WHERE stock < -0.0005"),
        "over_returned_items": one("SELECT COUNT(*) FROM v_sales_lines WHERE returned_qty > qty + 0.0005"),
        "over_refunded_invoices": one("SELECT COUNT(*) FROM v_invoices WHERE returned_amount > final_total + 0.005"),
        "foreign_key_violations": len(conn.execute("PRAGMA foreign_key_check").fetchall()),
    }


def main():
    ap = argparse.ArgumentParser(description="FlowPOS demo data generator")
    ap.add_argument("--db", default=str(BACKEND / "demo.db"))
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--products", type=int, default=300)
    ap.add_argument("--customers", type=int, default=150)
    ap.add_argument("--invoices-per-day", type=int, default=140)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--end-date", default=None, help="آخر يوم (YYYY-MM-DD)، الافتراضي أمس بتوقيت المتجر")
    ap.add_argument("--force", action="store_true", help="احذف الملف إن كان موجوداً")
    a = ap.parse_args()

    db_path = Path(a.db).resolve()
    marker = Path(str(db_path) + ".anomalies.json")
    if db_path.name.lower() == "supermarket.db":
        sys.exit("✋ هذا اسم قاعدة المتجر الحقيقية. اختر ملفاً آخر بـ --db")
    if db_path.exists():
        if not marker.exists():  # --force لا يحذف إلا قاعدة ولّدها هذا السكربت
            sys.exit(f"✋ {db_path} ليس قاعدة تجريبية من هذا السكربت، ولن أستبدله")
        if not a.force:
            sys.exit(f"الملف موجود: {db_path} (استخدم --force للاستبدال)")
        for suffix in ("", "-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)

    # auth.py يرفض الاستيراد بلا مفتاح؛ لا نستخدم منه هنا إلا تشفير كلمة السر
    os.environ.setdefault("SECRET_KEY", secrets.token_urlsafe(48))
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    from auth import get_password_hash
    from services.db_migrations import upgrade_database
    from services.timezone_service import local_business_date

    upgrade_database(os.environ["DATABASE_URL"])

    password = os.getenv("DEMO_PASSWORD")
    cred_file = Path(str(db_path) + ".credentials.txt")
    if not password:
        password = secrets.token_urlsafe(9)
        cred_file.write_text(
            "حسابات الديمو (بيانات تجريبية فقط):\nmanager / supervisor1 / cashier1..4\n"
            f"كلمة السر: {password}\n", encoding="utf-8")

    end = date.fromisoformat(a.end_date) if a.end_date else local_business_date() - timedelta(days=1)
    start = end - timedelta(days=a.days - 1)
    start_local = datetime.combine(start, datetime.min.time())

    g = Gen(a)
    g.build_master(get_password_hash(password), start_local)
    g.pmap = {p["id"]: p for p in g.products}
    g.simulate(start, a.days)
    g.finalize(start_local)

    conn = sqlite3.connect(db_path)
    g.write(conn)
    result = verify(conn)
    stats = {t: len(v) for t, v in g.rows.items()}
    stockouts = conn.execute(
        "SELECT COUNT(*) FROM v_stock_movements WHERE balance_after <= 0 AND movement_type = 'sale'").fetchone()[0]
    conn.close()

    marker.write_text(json.dumps({
        "seed": a.seed, "start": start.isoformat(), "end": end.isoformat(), "anomalies": g.anomalies,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"✅ {db_path.name}: {start} → {end} ({a.days} يوماً)")
    for k in ("products", "customers", "invoices", "invoice_items", "invoice_returns", "purchases",
              "stock_movements", "sessions"):
        print(f"   {k:<18} {stats.get(k, 0):>8,}")
    print(f"   أحداث نفاد مخزون  {stockouts:>8,}")
    print(f"   شذوذات مزروعة     {len(g.anomalies):>8}  → {db_path.name}.anomalies.json")
    if not os.getenv("DEMO_PASSWORD"):
        print(f"   كلمة سر الحسابات  → {cred_file.name}")
    print(f"   فحص السلامة: {result}")
    if any(result.values()):
        sys.exit("❌ فشل فحص السلامة")


if __name__ == "__main__":
    main()
