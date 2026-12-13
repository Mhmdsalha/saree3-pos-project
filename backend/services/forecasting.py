"""محرّك التنبؤ بالطلب: دوال حسابية خالصة بلا قاعدة بيانات ولا مكتبات خارجية.

الفكرة لكل منتج:  طلب اليوم المتوقع = مستوى المنتج × معامل يوم الأسبوع

- المستوى: متوسط مرجّح زمنياً (الأيام الأحدث أثقل) بعد إزالة أثر يوم الأسبوع.
- معامل اليوم: منتج واحد بياناته قليلة لتقدير سبعة معاملات، فيُسحب تقديره نحو معامل قسمه،
  والقسم نحو معامل المتجر (shrinkage). المنتج الرائج يُظهر نمطه، والبطيء يستعير نمط قسمه.
- أيام نفاد المخزون ليست طلباً صفرياً: تُستبعد إن كان المنتج غائباً كل اليوم، وتُعامل كحد أدنى إن نفد خلاله.

خط الأساس الذي يجب التفوق عليه: متوسط نفس يوم الأسبوع في آخر 28 يوماً.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta

HISTORY_DAYS = 90
BASELINE_DAYS = 28
# أقل من أسبوعين من الأيام الصالحة: الرقم سيكون تخميناً، فنقول ذلك بدل عرضه
MIN_OBSERVED_DAYS = 14
LEVEL_HALF_LIFE_DAYS = 21
# قوة السحب، بوحدات مبيعات: كم قطعة يجب أن يبيع المنتج قبل أن نثق بنمطه الخاص
PRODUCT_SHRINKAGE = 60.0
CATEGORY_SHRINKAGE = 300.0
# مستوى الخدمة المستهدف لمخزون الأمان، ومعامله النظري (توزيع طبيعي) حين لا تكفي البيانات للمعايرة
SERVICE_LEVEL = 0.95
DEFAULT_SAFETY_FACTOR = 1.645
MAX_SAFETY_FACTOR = 5.0
MIN_CALIBRATION_SAMPLES = 100

MODEL_SMART = "weekday_level"
MODEL_BASELINE = "weekday_average"


@dataclass(frozen=True)
class ProductHistory:
    """مبيعات منتج يومياً. المفاتيح الغائبة من sold تعني صفراً."""

    product_id: int
    category_id: int | None
    first_day: date
    sold: Mapping[date, float]
    # اليوم كله بلا بضاعة: لا نعرف الطلب
    out_days: frozenset[date] = frozenset()
    # نفد خلال اليوم: المبيعات حد أدنى للطلب
    partial_days: frozenset[date] = frozenset()


@dataclass(frozen=True)
class StoreCalendar:
    """أيام لم يبع فيها المتجر شيئاً. الإغلاق الأسبوعي المتكرر يُتوقع، والعارض (عيد، انقطاع) يُتجاهل."""

    closed_days: frozenset[date] = frozenset()
    closed_weekdays: frozenset[int] = frozenset()

    def ignores(self, day: date) -> bool:
        return day in self.closed_days


def build_calendar(open_days: Iterable[date], start: date, end: date) -> StoreCalendar:
    """يوم بلا أي فاتورة في المتجر كله ليس دليلاً على غياب الطلب، ويشمل ذلك ما قبل بدء استخدام النظام."""
    opened = set(open_days)
    closed = {day for day in days_between(start, end) if day not in opened}
    weekly = set()
    # الإغلاق الأسبوعي يُستنتج من أول يوم بيع فقط، وإلا بدا المتجر الجديد مغلقاً كل الأيام
    since_opening = days_between(min(opened), end) if opened else []
    for weekday in range(7):
        same = [day for day in since_opening if day.weekday() == weekday]
        if len(same) >= 3 and sum(day in closed for day in same) / len(same) > 0.5:
            weekly.add(weekday)
    return StoreCalendar(frozenset(closed), frozenset(weekly))


def days_between(start: date, end: date) -> list[date]:
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


@dataclass
class ProductModel:
    product_id: int
    observed_days: int
    level: float = 0.0
    weekday: tuple[float, ...] = (1.0,) * 7
    daily_sd: float = 0.0
    # كم يوماً "فعلياً" بُني عليها المستوى بعد ترجيح الأحدث
    effective_days: float = 1.0
    baseline: tuple[float, ...] = (0.0,) * 7

    @property
    def sufficient(self) -> bool:
        return self.observed_days >= MIN_OBSERVED_DAYS

    def daily(self, day: date, model: str = MODEL_SMART) -> float:
        if model == MODEL_BASELINE:
            return self.baseline[day.weekday()]
        return self.level * self.weekday[day.weekday()]

    def total(self, start: date, days: int, model: str = MODEL_SMART) -> float:
        return sum(self.daily(start + timedelta(days=offset), model) for offset in range(days))

    def spread(self, days: int) -> float:
        """الانحراف المتوقع لمجموع الطلب: تذبذب الأيام + احتمال أن المستوى نفسه مُقدّر خطأً."""
        return self.daily_sd * math.sqrt(days * (1 + days / self.effective_days))


@dataclass
class _Series:
    days: list[date] = field(default_factory=list)
    demand: list[float] = field(default_factory=list)

    @property
    def mean(self) -> float:
        return sum(self.demand) / len(self.demand) if self.demand else 0.0


def _clean(history: ProductHistory, calendar: StoreCalendar, start: date, end: date) -> _Series:
    """الأيام التي تعبّر فعلاً عن الطلب، مع تهذيب القفزات النادرة."""
    series = _Series()
    partial: list[int] = []
    for day in days_between(max(start, history.first_day), end):
        if day in history.out_days or calendar.ignores(day):
            continue
        if day in history.partial_days:
            partial.append(len(series.days))
        series.days.append(day)
        series.demand.append(max(0.0, float(history.sold.get(day, 0.0))))
    if not series.days:
        return series

    # قفزة يوم واحد (زبون جملة، عرض) لا ترفع تنبؤ الشهر كله
    mean = series.mean
    cap = mean + 6 * max(math.sqrt(mean), mean)
    series.demand = [min(value, cap) for value in series.demand]

    if partial and len(partial) < len(series.demand):
        skip = set(partial)
        full = [value for index, value in enumerate(series.demand) if index not in skip]
        typical = sum(full) / len(full)
        for index in partial:
            series.demand[index] = max(series.demand[index], typical)
    return series


def _weekday_totals(series: _Series) -> tuple[list[float], list[float]]:
    """لكل يوم أسبوع: ما بيع فعلاً، وما كان سيباع لو تساوت الأيام."""
    actual, expected = [0.0] * 7, [0.0] * 7
    mean = series.mean
    for day, value in zip(series.days, series.demand, strict=True):
        actual[day.weekday()] += value
        expected[day.weekday()] += mean
    return actual, expected


def _shrink(actual: list[float], expected: list[float], prior: list[float], strength: float) -> list[float]:
    per_day = strength / 7
    return [(a + per_day * p) / (e + per_day) for a, e, p in zip(actual, expected, prior, strict=True)]


def _add(target: tuple[list[float], list[float]], source: tuple[list[float], list[float]]) -> None:
    for index in range(7):
        target[0][index] += source[0][index]
        target[1][index] += source[1][index]


def fit(histories: Iterable[ProductHistory], calendar: StoreCalendar, end: date) -> dict[int, ProductModel]:
    """يبني نموذج كل منتج من البيانات حتى end (شاملاً)."""
    start = end - timedelta(days=HISTORY_DAYS - 1)
    baseline_start = end - timedelta(days=BASELINE_DAYS - 1)
    items = list(histories)
    series = {item.product_id: _clean(item, calendar, start, end) for item in items}
    totals = {product_id: _weekday_totals(value) for product_id, value in series.items()}

    store: tuple[list[float], list[float]] = ([0.0] * 7, [0.0] * 7)
    categories: dict[int | None, tuple[list[float], list[float]]] = {}
    for item in items:
        _add(store, totals[item.product_id])
        _add(categories.setdefault(item.category_id, ([0.0] * 7, [0.0] * 7)), totals[item.product_id])
    flat = [1.0] * 7
    store_index = _shrink(*store, flat, CATEGORY_SHRINKAGE)
    category_index = {key: _shrink(*value, store_index, CATEGORY_SHRINKAGE) for key, value in categories.items()}

    models = {}
    for item in items:
        data = series[item.product_id]
        index = _shrink(*totals[item.product_id], category_index[item.category_id], PRODUCT_SHRINKAGE)
        models[item.product_id] = _fit_product(item.product_id, data, index, calendar, end, baseline_start)
    return models


def _fit_product(
    product_id: int, data: _Series, index: list[float], calendar: StoreCalendar, end: date, baseline_start: date,
) -> ProductModel:
    weighted_demand = weighted_index = 0.0
    weights = []
    for day, value in zip(data.days, data.demand, strict=True):
        weight = 0.5 ** ((end - day).days / LEVEL_HALF_LIFE_DAYS)
        weights.append(weight)
        weighted_demand += weight * value
        weighted_index += weight * index[day.weekday()]
    level = weighted_demand / weighted_index if weighted_index else 0.0

    error = sum(
        weight * (value - level * index[day.weekday()]) ** 2
        for weight, day, value in zip(weights, data.days, data.demand, strict=True)
    )
    total_weight = sum(weights)
    # أرضية بواسون: منتج بيع بانتظام مصادفةً يبقى طلبه عشوائياً
    daily_sd = max(math.sqrt(error / total_weight), math.sqrt(level)) if total_weight else 0.0

    effective_days = total_weight ** 2 / sum(weight * weight for weight in weights) if weights else 1.0

    recent = [(day, value) for day, value in zip(data.days, data.demand, strict=True) if day >= baseline_start]
    overall = sum(value for _, value in recent) / len(recent) if recent else 0.0
    baseline = []
    for weekday in range(7):
        same = [value for day, value in recent if day.weekday() == weekday]
        baseline.append(sum(same) / len(same) if same else overall)

    for weekday in calendar.closed_weekdays:
        index[weekday] = baseline[weekday] = 0.0
    return ProductModel(product_id, len(data.days), level, tuple(index), daily_sd, effective_days, tuple(baseline))


@dataclass(frozen=True)
class Accuracy:
    """الخطأ = مجموع |المتوقع − الفعلي| ÷ الفعلي، بقيمة البيع، لكل منتج في كل أسبوع اختبار."""

    chosen: str
    smart_error: float | None
    baseline_error: float | None
    products: int
    test_days: int

    @property
    def available(self) -> bool:
        return self.smart_error is not None


def backtest(
    histories: Iterable[ProductHistory],
    calendar: StoreCalendar,
    prices: Mapping[int, float],
    end: date,
    *,
    horizon: int = 7,
    folds: int = 2,
) -> Accuracy:
    """يتنبأ بآخر أسبوعين كأننا لا نعرفهما، ويقارن النموذج بخط الأساس.

    النموذج لا يُعتمد إلا إذا كان خطؤه أقل؛ غير ذلك نستخدم خط الأساس نفسه.
    """
    items = list(histories)
    errors = {MODEL_SMART: 0.0, MODEL_BASELINE: 0.0}
    actual_value = 0.0
    tested: set[int] = set()
    for fold in range(folds, 0, -1):
        cutoff = end - timedelta(days=horizon * fold)
        models = fit(items, calendar, cutoff)
        window = [cutoff + timedelta(days=offset) for offset in range(1, horizon + 1)]
        for item in items:
            model = models[item.product_id]
            if not model.sufficient:
                continue
            # يوم نفد فيه المنتج لا يكشف الطلب الحقيقي، فلا نحاكم التنبؤ عليه
            days = [
                day for day in window
                if day not in item.out_days and day not in item.partial_days and not calendar.ignores(day)
            ]
            if not days:
                continue
            price = max(0.01, float(prices.get(item.product_id) or 0.0))
            actual = sum(max(0.0, float(item.sold.get(day, 0.0))) for day in days)
            actual_value += actual * price
            tested.add(item.product_id)
            for name in errors:
                errors[name] += abs(sum(model.daily(day, name) for day in days) - actual) * price
    if actual_value <= 0:
        return Accuracy(MODEL_BASELINE, None, None, 0, horizon * folds)
    smart, baseline = errors[MODEL_SMART] / actual_value, errors[MODEL_BASELINE] / actual_value
    return Accuracy(
        MODEL_SMART if smart < baseline else MODEL_BASELINE, smart, baseline, len(tested), horizon * folds
    )


def calibrate_safety(
    histories: Iterable[ProductHistory], calendar: StoreCalendar, end: date, *, horizon: int, model_name: str, origins: int = 4,
) -> float:
    """معامل الأمان الذي كان سيغطي SERVICE_LEVEL من الحالات في هذا المتجر فعلاً.

    المعامل النظري 1.645 يفترض توزيعاً طبيعياً، والمبيعات ليست كذلك (قفزات، مواسم، شراء بالجملة)
    فيغطي أقل من المعلن. نقيس أخطاء التوقع السابقة ونأخذ المئوي المطلوب منها.
    """
    items = list(histories)
    scores = []
    for origin in range(origins):
        cutoff = end - timedelta(days=horizon + origin * 7)
        models = fit(items, calendar, cutoff)
        window = [cutoff + timedelta(days=offset) for offset in range(1, horizon + 1)]
        for item in items:
            model = models[item.product_id]
            spread = model.spread(horizon)
            # النفاد يخفي الطلب: لا نستخدم نافذة غاب فيها المنتج
            if not model.sufficient or spread <= 0 or any(day in item.out_days or day in item.partial_days for day in window):
                continue
            actual = sum(max(0.0, float(item.sold.get(day, 0.0))) for day in window)
            scores.append((actual - model.total(window[0], horizon, model_name)) / spread)
    if len(scores) < MIN_CALIBRATION_SAMPLES:
        return DEFAULT_SAFETY_FACTOR
    scores.sort()
    measured = scores[min(len(scores) - 1, math.ceil(SERVICE_LEVEL * (len(scores) + 1)) - 1)]
    return min(MAX_SAFETY_FACTOR, max(DEFAULT_SAFETY_FACTOR, measured))
