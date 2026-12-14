"""قواعد كشف الحركات غير المعتادة: دوال حسابية خالصة بلا قاعدة بيانات.

كل قاعدة تقارن يوماً واحداً بما سبقه فقط، وتُرجع الأرقام التي بُني عليها الحكم. النتيجة "يحتاج مراجعة" لا اتهام:
يوم المرتجعات الكثيرة قد يكون منتجاً تالفاً، والقرار للمدير.

- مرتجعات وإلغاءات وخصومات لكل مستخدم: كم المتوقع منه حسب حجم عمله وسجله (مسحوباً نحو معدل المتجر إن كان جديداً)،
  وما احتمال أن يصل العدد إلى ما رأيناه مصادفةً (توزيع سالب ذو الحدين).
- نقص المخزون والأسعار والمبيعات: مقارنة بالوسيط، فلا تُفسد القيم الشاذة السابقة خط المقارنة.
"""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median

HISTORY_DAYS = 60
# قبل أسبوعين من العمل لا نعرف ما هو المعتاد
MIN_HISTORY_DAYS = 14

RETURNS = "returns"
CANCELLATIONS = "cancellations"
DISCOUNTS = "discounts"
STOCK_LOSS = "stock_loss"
PRICE_DROP = "price_drop"
SALES_DROP = "sales_drop"
DEMAND_SPIKE = "demand_spike"

HIGH, MEDIUM, INFO = "high", "medium", "info"

# احتمال المصادفة الذي ننبّه تحته. مع نحو 15 فحصاً يومياً يعني إنذاراً كاذباً كل شهرين تقريباً على الأكثر
ALPHA = 1e-3
HIGH_ALPHA = 1e-6
MIN_EVENTS = 3
# وزن معدل المتجر في تقدير المستخدم الجديد، بعدد الفواتير
PRIOR_INVOICES = 300.0
# مبالغ أصغر من هذه النسبة من مبيعات يوم عادي لا تستحق وقت المدير
MIN_AMOUNT_SHARE = 0.005
HIGH_AMOUNT_SHARE = 0.10
LARGE_DISCOUNT_PERCENT = 10.0
QUICK_RETURN_MINUTES = 30
PRICE_DROP_RATIO = 0.8
# خفض السعر ثم إعادته نادر ومقصود، فيكفيه حد أصغر بكثير من حد المبالغ الأخرى
MIN_PRICE_LOSS_SHARE = 0.001
# مئات المنتجات تُفحص كل يوم، فاحتمال المصادفة هنا أصغر
SPIKE_ALPHA = 1e-6
SPIKE_MIN_BUYERS = 8
SPIKE_RATIO = 2.5
SALES_DROP_RATIO = 0.6
# أكثر من هذا العدد في يوم واحد يعني جرداً شاملاً، فيُجمع في تنبيه واحد
MAX_PRODUCTS_PER_DAY = 5
MAX_REFERENCES = 50


@dataclass(frozen=True)
class Event:
    """مرتجع أو إلغاء أو خصم واحد."""

    user_id: int
    day: date
    invoice_id: int
    amount: float
    percent: float = 0.0
    # للمرتجع: دقائق بين البيع والإرجاع إن كان البائع نفسه هو من أرجع نقداً
    self_return_minutes: float | None = None
    # للإلغاء: من نفّذه (البائع هو user_id)
    actor_id: int | None = None


@dataclass(frozen=True)
class StockLoss:
    product_id: int
    day: date
    movement_type: str
    quantity: float
    value: float
    user_id: int | None = None


@dataclass
class Activity:
    """ما يلزم القواعد من بيانات، من بداية التاريخ حتى آخر يوم يُفحص."""

    # فواتير كل مستخدم في كل يوم
    invoices: dict[int, dict[date, int]] = field(default_factory=dict)
    # صافي مبيعات المتجر وعدد فواتيره في كل يوم
    sales: dict[date, float] = field(default_factory=dict)
    returns: list[Event] = field(default_factory=list)
    cancellations: list[Event] = field(default_factory=list)
    discounts: list[Event] = field(default_factory=list)
    losses: list[StockLoss] = field(default_factory=list)
    # لكل منتج في كل يوم: كم بيع منه بكل سعر
    prices: dict[int, dict[date, dict[float, float]]] = field(default_factory=dict)
    current_price: dict[int, float] = field(default_factory=dict)
    # عدد الفواتير التي فيها المنتج في كل يوم
    buyers: dict[int, dict[date, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.store_invoices: dict[date, int] = defaultdict(int)
        for days in self.invoices.values():
            for day, count in days.items():
                self.store_invoices[day] += count


@dataclass(frozen=True)
class Finding:
    kind: str
    day: date
    severity: str
    facts: dict
    user_id: int | None = None
    product_id: int | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.day.isoformat()}:u{self.user_id or 0}:p{self.product_id or 0}"


def tail_probability(count: int, shape: float, rate_exposure: float, exposure: float) -> float:
    """احتمال رؤية count حدثاً أو أكثر، عندما يكون المعدل نفسه غير مؤكد (غاما) والعدد بواسون."""
    if count <= 0:
        return 1.0
    if exposure <= 0:
        return 1.0
    success = exposure / (rate_exposure + exposure)
    log_success = math.log(success)
    # نجمع الذيل نفسه لا مكمّله: 1 - (مجموع قريب من 1) يفقد كل دقته عند الاحتمالات الصغيرة
    log_term = (
        math.lgamma(count + shape) - math.lgamma(shape) - math.lgamma(count + 1)
        + shape * math.log1p(-success) + count * log_success
    )
    total, term, n = 0.0, math.exp(log_term), count
    while n < count + 10_000:
        total += term
        n += 1
        term *= (n - 1 + shape) / n * success
        if term < total * 1e-12:
            break
    return min(1.0, total)


def scan(activity: Activity, start: date, end: date, known: Iterable[str] = ()) -> list[Finding]:
    """يفحص كل يوم من start إلى end.

    known: مفاتيح تنبيهات سابقة لم يقل المدير إنها عادية؛ أيامها لا تدخل في "المعتاد" وإلا تعلّم النظام أن التلاعب طبيعي.
    """
    findings: list[Finding] = []
    flagged = set(known)
    day = start
    while day <= end:
        history = [past for past in _previous_days(day) if activity.store_invoices.get(past)]
        if activity.store_invoices.get(day) and len(history) >= MIN_HISTORY_DAYS:
            typical_sales = median(activity.sales.get(past, 0.0) for past in history)
            today = [
                *_user_findings(activity, day, history, typical_sales, flagged),
                *_stock_losses(activity, day, typical_sales),
                *_price_drops(activity, day, typical_sales, flagged),
                *_sales_drop(activity, day, history),
                *_demand_spikes(activity, day, history, flagged),
            ]
            flagged.update(finding.key for finding in today)
            findings.extend(today)
        day += timedelta(days=1)
    return findings


def _previous_days(day: date) -> list[date]:
    return [day - timedelta(days=back) for back in range(HISTORY_DAYS, 0, -1)]


def _severity(probability: float, amount: float, typical_sales: float) -> str:
    return HIGH if probability < HIGH_ALPHA or amount >= HIGH_AMOUNT_SHARE * typical_sales else MEDIUM


# ── المستخدمون ───────────────────────────────────────────────────────────────

def _user_findings(activity: Activity, day: date, history: list[date], typical_sales: float, flagged: set[str]) -> list[Finding]:
    store = {user: activity.store_invoices for user in activity.invoices}
    findings = []

    # المرتجع قد ينفذه مشرف لم يبع شيئاً، فيُقاس على فواتير المتجر كله لا على فواتيره
    for user, events, test in _unusual(RETURNS, activity.returns, store, activity.store_invoices, day, history, flagged):
        quick = [event for event in events if event.self_return_minutes is not None and event.self_return_minutes <= QUICK_RETURN_MINUTES]
        findings.append(_user_finding(RETURNS, day, user, events, test, typical_sales, quick_self_returns=len(quick)))

    by_seller = list(_unusual(CANCELLATIONS, activity.cancellations, activity.invoices, None, day, history, flagged))
    covered = {event.invoice_id for _, events, _ in by_seller for event in events}
    for user, events, test in by_seller:
        actors = sorted({event.actor_id for event in events if event.actor_id})
        findings.append(_user_finding(CANCELLATIONS, day, user, events, test, typical_sales, role="seller", cancelled_by=actors))
    # مشرف يلغي فواتير كاشيرين مختلفين: لا يظهر عند أي بائع وحده
    by_actor = [
        Event(event.actor_id, event.day, event.invoice_id, event.amount)
        for event in activity.cancellations if event.actor_id
    ]
    for user, events, test in _unusual(CANCELLATIONS, by_actor, store, activity.store_invoices, day, history, flagged):
        if sum(event.invoice_id in covered for event in events) < 0.5 * len(events):
            findings.append(_user_finding(CANCELLATIONS, day, user, events, test, typical_sales, role="canceller", cancelled_by=[user]))

    # خصومات كبيرة، أو خصومات صغيرة لكن على عدد غير معتاد من الفواتير: نأخذ الأوضح منهما
    history_set = set(history)
    previous = sorted(event.percent for event in activity.discounts if event.day in history_set)
    large_from = max(LARGE_DISCOUNT_PERCENT, previous[int(0.95 * (len(previous) - 1))] if previous else 0.0)
    large = [event for event in activity.discounts if event.percent > large_from]
    best: dict[int, tuple[list[Event], dict]] = {}
    for events_list in (large, activity.discounts):
        for user, events, test in _unusual(DISCOUNTS, events_list, activity.invoices, None, day, history, flagged):
            if user not in best or test["probability"] < best[user][1]["probability"]:
                best[user] = (events, test)
    for user, (events, test) in best.items():
        percent = sum(event.percent for event in events) / len(events)
        findings.append(_user_finding(DISCOUNTS, day, user, events, test, typical_sales, average_percent=round(percent, 1)))
    return [finding for finding in findings if finding.facts["amount"] >= MIN_AMOUNT_SHARE * typical_sales]


def _user_finding(kind: str, day: date, user: int, events: list[Event], test: dict, typical_sales: float, **facts) -> Finding:
    amount = sum(event.amount for event in events)
    return Finding(kind, day, _severity(test["probability"], amount, typical_sales), {
        "count": len(events),
        "expected": round(test["expected"], 2),
        "amount": round(amount, 2),
        "invoices_that_day": test["exposure"],
        "invoice_ids": [event.invoice_id for event in events][:MAX_REFERENCES],
        **facts,
    }, user_id=user)


def _unusual(
    kind: str, events: Iterable[Event], exposure: Mapping[int, Mapping[date, int]], fallback: Mapping[date, int] | None,
    day: date, history: list[date], flagged: set[str],
):
    """المستخدمون الذين تجاوز عدد أحداثهم اليوم ما يُتوقع منهم."""
    counts: dict[int, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    today: dict[int, list[Event]] = defaultdict(list)
    for event in events:
        counts[event.user_id][event.day] += 1
        if event.day == day:
            today[event.user_id].append(event)
    if not today:
        return

    def clean_total(user: int) -> tuple[int, int]:
        total_events = total_exposure = 0
        days = exposure.get(user, fallback or {})
        for past in history:
            if f"{kind}:{past.isoformat()}:u{user}:p0" in flagged:
                continue
            total_events += counts[user].get(past, 0) if user in counts else 0
            total_exposure += days.get(past, 0)
        return total_events, total_exposure

    totals = {user: clean_total(user) for user in {*exposure, *counts}}
    store_events = sum(total for total, _ in totals.values())
    store_exposure = sum(total for _, total in totals.values())
    store_rate = (store_events + 0.5) / max(1, store_exposure)

    for user, user_events in today.items():
        invoices = exposure.get(user, fallback or {}).get(day, 0)
        # إلغاء اليوم لفواتير باعها في أيام سابقة: عدد الأحداث نفسه أقل حجم عمل ممكن
        invoices = max(invoices, len(user_events))
        own_events, own_exposure = totals[user]
        shape = store_rate * PRIOR_INVOICES + own_events
        rate_exposure = PRIOR_INVOICES + own_exposure
        if len(user_events) < MIN_EVENTS:
            continue
        probability = tail_probability(len(user_events), shape, rate_exposure, invoices)
        if probability < ALPHA:
            yield user, user_events, {
                "probability": probability, "expected": shape / rate_exposure * invoices, "exposure": invoices,
            }


# ── المخزون والأسعار والمبيعات ───────────────────────────────────────────────

def _stock_losses(activity: Activity, day: date, typical_sales: float) -> list[Finding]:
    since = day - timedelta(days=HISTORY_DAYS)
    previous: dict[str, list[float]] = defaultdict(list)
    today: dict[tuple[str, int], list[StockLoss]] = defaultdict(list)
    for loss in activity.losses:
        if loss.day == day:
            today[loss.movement_type, loss.product_id].append(loss)
        elif since <= loss.day < day and loss.value > 0:
            previous[loss.movement_type].append(math.log(loss.value))

    findings = []
    for (movement_type, product_id), losses in today.items():
        value = sum(loss.value for loss in losses)
        limit = 0.02 * typical_sales
        logs = previous[movement_type]
        usual = math.exp(median(logs)) if logs else 0.0
        if len(logs) >= 10:
            centre = median(logs)
            spread = max(0.5, 1.4826 * median(abs(item - centre) for item in logs))
            limit = max(limit, math.exp(centre + 3.5 * spread))
        if value < limit:
            continue
        findings.append(Finding(STOCK_LOSS, day, HIGH if value >= HIGH_AMOUNT_SHARE * typical_sales else MEDIUM, {
            "movement_type": movement_type,
            "quantity": round(sum(loss.quantity for loss in losses), 3),
            "amount": round(value, 2),
            "usual_amount": round(usual, 2),
            "recorded_by": sorted({loss.user_id for loss in losses if loss.user_id}),
        }, product_id=product_id))
    if len(findings) <= MAX_PRODUCTS_PER_DAY:
        return _one_per_product(findings)

    findings.sort(key=lambda finding: -finding.facts["amount"])
    return [Finding(STOCK_LOSS, day, HIGH, {
        "movement_type": "many",
        "products": len(findings),
        "amount": round(sum(finding.facts["amount"] for finding in findings), 2),
        "product_ids": [finding.product_id for finding in findings][:MAX_REFERENCES],
        "recorded_by": sorted({user for finding in findings for user in finding.facts["recorded_by"]}),
    })]


def _one_per_product(findings: list[Finding]) -> list[Finding]:
    """نقص جرد وإتلاف لنفس المنتج في يوم واحد لهما مفتاح واحد: نبقي الأكبر."""
    best: dict[int | None, Finding] = {}
    for finding in findings:
        current = best.get(finding.product_id)
        if current is None or finding.facts["amount"] > current.facts["amount"]:
            best[finding.product_id] = finding
    return list(best.values())


def _price_drops(activity: Activity, day: date, typical_sales: float, flagged: set[str]) -> list[Finding]:
    """بيع بأقل من السعر المعتاد ثم عودة السعر: كل سعر يُفحص وحده، فبيعة واحدة رخيصة لا تختفي في متوسط اليوم."""
    findings = []
    yesterday = day - timedelta(days=1)
    since = day - timedelta(days=HISTORY_DAYS)
    for product_id, days in activity.prices.items():
        if day not in days:
            continue
        before = [max(prices, key=prices.get) for past, prices in days.items() if since <= past < day]
        if len(before) < 5:
            continue
        usual = median(before)
        low = {price: quantity for price, quantity in days[day].items() if price < PRICE_DROP_RATIO * usual}
        # السعر المنخفض هو السعر الرسمي الآن: تخفيض مقصود وليس بيعاً ثم إرجاعاً للسعر
        if not low or activity.current_price.get(product_id, usual) <= max(low) * 1.02:
            continue
        lost = sum((usual - price) * quantity for price, quantity in low.items())
        if lost < MIN_PRICE_LOSS_SHARE * typical_sales:
            continue
        # عرض يمتد أياماً: تنبيه واحد في أوله يكفي
        if f"{PRICE_DROP}:{yesterday.isoformat()}:u0:p{product_id}" in flagged:
            flagged.add(f"{PRICE_DROP}:{day.isoformat()}:u0:p{product_id}")
            continue
        findings.append(Finding(PRICE_DROP, day, HIGH if lost >= HIGH_AMOUNT_SHARE * typical_sales else MEDIUM, {
            "price": round(min(low), 2), "usual_price": round(usual, 2),
            "quantity": round(sum(low.values()), 3), "amount": round(lost, 2),
        }, product_id=product_id))
    return findings


def _sales_drop(activity: Activity, day: date, history: list[date]) -> list[Finding]:
    same_weekday = [past for past in history if past.weekday() == day.weekday()]
    if len(same_weekday) < 2:
        return []
    usual = median(activity.store_invoices[past] for past in same_weekday)
    ratios = [activity.store_invoices[past] / usual for past in same_weekday]
    count = activity.store_invoices[day]
    # متجر متذبذب بطبيعته يحتاج هبوطاً أكبر من أسوأ ما اعتاده
    if count >= SALES_DROP_RATIO * usual or count / usual >= min(ratios) * 0.9 or usual - count < 3 * math.sqrt(usual):
        return []
    amount = median(activity.sales.get(past, 0.0) for past in same_weekday) - activity.sales.get(day, 0.0)
    return [Finding(SALES_DROP, day, INFO, {"count": count, "expected": usual, "amount": round(max(0.0, amount), 2)})]


def _demand_spikes(activity: Activity, day: date, history: list[date], flagged: set[str]) -> list[Finding]:
    """إقبال غير معتاد بعدد الزبائن لا بعدد القطع: زبون واحد يشتري كرتونة ليس موجة شراء."""
    findings = []
    recent = history[-28:]
    for product_id, days in activity.buyers.items():
        buyers = days.get(day, 0)
        if buyers < SPIKE_MIN_BUYERS:
            continue
        # أيام بلا بيع قد تكون نفاداً، فالمعتاد من أيام البيع وحدها
        past = [days[previous] for previous in recent if days.get(previous)]
        if len(past) < 7:
            continue
        expected = sum(past) / len(past)
        if buyers < SPIKE_RATIO * expected or tail_probability(buyers, sum(past) + 0.5, len(past), 1) >= SPIKE_ALPHA:
            continue
        # موجة شراء تستمر أياماً: تنبيه واحد في أولها يكفي
        if any(f"{DEMAND_SPIKE}:{(day - timedelta(days=back)).isoformat()}:u0:p{product_id}" in flagged for back in range(1, 8)):
            continue
        findings.append(Finding(DEMAND_SPIKE, day, INFO, {
            "count": buyers, "expected": round(expected, 2),
            "quantity": round(sum(activity.prices.get(product_id, {}).get(day, {}).values()), 3),
        }, product_id=product_id))
    return findings
