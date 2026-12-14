import { useDeferredValue, useState } from 'react'
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Dialog } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { ForecastChart } from '@/features/forecast/forecast-chart'
import { apiGet, apiRequest } from '@/lib/api-client'
import { publishNotice } from '@/lib/notice-center'
import { formatMoneyWithCurrency } from '@/lib/storefront'
import { hebronDateKey } from '@/lib/time'
import { useSingleFlight } from '@/lib/use-single-flight'
import type {
  ProductForecast,
  PurchaseCreatePayload,
  PurchaseDetail,
  ReplenishmentItem,
  ReplenishmentReport,
  ReplenishmentSupplier,
  Supplier,
} from '@/types/api'

const SETTINGS_KEY = 'flowpos:replenishment-settings'
const DEFAULT_SETTINGS = { leadDays: 2, orderEveryDays: 7 }

type Settings = typeof DEFAULT_SETTINGS
// ما غيّره المدير فقط: الكمية المعدّلة، أو 0 لمنتج استبعده
type Edits = Record<number, number>

function clampDays(value: number, min: number) {
  return Number.isFinite(value) ? Math.min(30, Math.max(min, Math.round(value))) : min
}

function readSettings(): Settings {
  try {
    const saved = JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}') as Partial<Settings>
    return {
      leadDays: clampDays(saved.leadDays ?? DEFAULT_SETTINGS.leadDays, 0),
      orderEveryDays: clampDays(saved.orderEveryDays ?? DEFAULT_SETTINGS.orderEveryDays, 1),
    }
  } catch {
    return DEFAULT_SETTINGS
  }
}

export function ForecastPage({ onOpenPurchases }: { onOpenPurchases: () => void }) {
  const [settings, setSettings] = useState(readSettings)
  const [urgentOnly, setUrgentOnly] = useState(false)
  const [chartProduct, setChartProduct] = useState<{ id: number; name: string } | null>(null)
  const applied = useDeferredValue(settings)

  const reportQuery = useQuery({
    queryKey: ['forecast', 'replenishment', applied],
    queryFn: () =>
      apiGet<ReplenishmentReport>(`/forecast/replenishment?lead_days=${applied.leadDays}&order_every_days=${applied.orderEveryDays}`),
    placeholderData: keepPreviousData,
  })
  const suppliersQuery = useQuery({ queryKey: ['suppliers'], queryFn: () => apiGet<Supplier[]>('/suppliers') })

  const updateSettings = (patch: Partial<Settings>) => {
    const next = { ...settings, ...patch }
    setSettings(next)
    localStorage.setItem(SETTINGS_KEY, JSON.stringify(next))
  }

  const report = reportQuery.data
  const groups = (report?.suppliers ?? [])
    .map((group) => ({ ...group, items: urgentOnly ? group.items.filter((item) => item.urgency !== 'soon') : group.items }))
    .filter((group) => group.items.length)
  const urgent = (report?.suppliers ?? []).reduce((sum, group) => sum + group.urgent, 0)
  const nothingKnown = report && report.counts.order + report.counts.ok + report.counts.no_demand === 0

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 overflow-y-auto pb-4 pr-1">
      <Card className="flex flex-wrap items-center gap-x-6 gap-y-3 p-4">
        <DaysField label="أطلب من الموردين كل" value={settings.orderEveryDays} min={1} onChange={(orderEveryDays) => updateSettings({ orderEveryDays })} />
        <DaysField label="البضاعة توصل خلال" value={settings.leadDays} min={0} onChange={(leadDays) => updateSettings({ leadDays })} />
        <label className="flex cursor-pointer items-center gap-2 text-sm font-bold">
          <input type="checkbox" checked={urgentOnly} onChange={(event) => setUrgentOnly(event.target.checked)} />
          العاجل فقط
        </label>
        <span role="status" className="mr-auto text-xs text-[var(--text-muted)]">
          {reportQuery.isFetching ? 'جارٍ الحساب...' : ''}
        </span>
      </Card>

      {reportQuery.isError ? (
        <Card className="p-8 text-center text-red-700">{reportQuery.error.message}</Card>
      ) : !report ? (
        <Card className="p-8 text-center text-[var(--text-muted)]">جارٍ حساب الطلب المتوقع...</Card>
      ) : nothingKnown ? (
        <Card className="space-y-2 p-8 text-center">
          <div className="text-xl font-black">بيانات غير كافية للتوقع بعد</div>
          <p className="text-sm text-[var(--text-muted)]">
            يحتاج كل منتج إلى 14 يوم بيع على الأقل. استمر بالبيع عبر النظام وستظهر الاقتراحات هنا تلقائياً.
          </p>
        </Card>
      ) : (
        <>
          <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
            <Stat title="منتجات يلزم طلبها" value={String(report.counts.order)} />
            <Stat title="عاجل: نفد أو ينفد قبل التوصيل" value={String(urgent)} tone={urgent ? 'text-red-700' : undefined} />
            <Stat title="كلفة الاقتراح كاملاً" value={formatMoneyWithCurrency(report.total_cost)} />
            <Stat title="بيانات غير كافية" value={String(report.counts.insufficient_data)} />
          </div>
          <AccuracyNote report={report} />
          {groups.length ? (
            groups.map((group) => (
              <SupplierCard
                key={group.supplier_id ?? 'none'}
                group={group}
                suppliers={suppliersQuery.data ?? []}
                onOpenChart={(item) => setChartProduct({ id: item.product_id, name: item.name })}
                onOpenPurchases={onOpenPurchases}
              />
            ))
          ) : (
            <Card className="p-8 text-center text-[var(--text-muted)]">
              {urgentOnly ? 'لا يوجد شيء عاجل الآن.' : 'المخزون يكفي حتى الطلبية القادمة، لا يلزم شراء شيء الآن.'}
            </Card>
          )}
        </>
      )}

      {report?.low_without_data.length ? (
        <Card className="shrink-0 overflow-hidden p-0">
          <div className="border-b border-[var(--line)] px-4 py-4">
            <div className="text-lg font-black">تحت الحد الأدنى وبياناتها غير كافية</div>
            <div className="mt-1 text-sm text-[var(--text-muted)]">لا نستطيع توقع الكمية لهذه المنتجات بعد، فقدّرها أنت.</div>
          </div>
          <ul className="divide-y divide-[var(--line)]">
            {report.low_without_data.map((item) => (
              <li key={item.product_id} className="flex justify-between gap-4 px-4 py-3 text-sm">
                <span className="font-bold">{item.name}</span>
                <span className="text-[var(--text-muted)]">
                  المخزون {formatQuantity(item.stock)} {item.unit} • الحد الأدنى {formatQuantity(item.min_stock)}
                </span>
              </li>
            ))}
          </ul>
        </Card>
      ) : null}

      <Dialog open={chartProduct !== null} onClose={() => setChartProduct(null)} className="max-w-4xl">
        {chartProduct ? <ProductChart product={chartProduct} onClose={() => setChartProduct(null)} /> : null}
      </Dialog>
    </div>
  )
}

function SupplierCard({
  group,
  suppliers,
  onOpenChart,
  onOpenPurchases,
}: {
  group: ReplenishmentSupplier
  suppliers: Supplier[]
  onOpenChart: (item: ReplenishmentItem) => void
  onOpenPurchases: () => void
}) {
  const queryClient = useQueryClient()
  const once = useSingleFlight()
  const [edits, setEdits] = useState<Edits>({})
  const [chosenSupplier, setChosenSupplier] = useState('')
  const supplierId = group.supplier_id ?? (Number(chosenSupplier) || null)

  const quantityOf = (item: ReplenishmentItem) => edits[item.product_id] ?? item.suggested_quantity
  const selected = group.items.filter((item) => quantityOf(item) > 0)
  const total = selected.reduce((sum, item) => sum + quantityOf(item) * item.unit_cost, 0)
  const allSelected = selected.length === group.items.length
  const setQuantity = (item: ReplenishmentItem, quantity: number) => setEdits((current) => ({ ...current, [item.product_id]: quantity }))

  const createDraft = useMutation({
    mutationFn: () => {
      const now = new Date()
      const payload: PurchaseCreatePayload = {
        supplier_id: supplierId as number,
        invoice_number: `طلبية ${hebronDateKey(now)}`,
        purchase_date: now.toISOString(),
        discount_amount: 0,
        notes: 'أُنشئت من اقتراح الشراء',
        items: selected.map((item) => ({
          product_id: item.product_id,
          quantity: quantityOf(item),
          purchase_price: item.unit_cost,
          selling_price: null,
          expiry_date: null,
          batch_number: null,
        })),
      }
      return apiRequest<PurchaseDetail>('/purchases', { method: 'POST', body: JSON.stringify(payload) })
    },
    onSuccess: async (purchase) => {
      publishNotice(`حُفظت مسودة الشراء #${purchase.id}، عدد أصنافها ${purchase.items.length}. راجعها من صفحة المشتريات.`, 'success', 6000)
      void queryClient.invalidateQueries({ queryKey: ['purchases'] })
      // ننتظر الحساب الجديد قبل إعادة تفعيل الزر حتى لا تُحفظ نفس الطلبية مرتين
      await queryClient.invalidateQueries({ queryKey: ['forecast'] })
      setEdits({})
    },
    onError: (error: Error) => publishNotice(error.message, 'error'),
  })

  return (
    <Card className="shrink-0 overflow-hidden p-0">
      <div className="flex flex-wrap items-center gap-3 border-b border-[var(--line)] px-4 py-4">
        <div>
          <div className="text-lg font-black">{group.supplier_name ?? 'منتجات بلا مورد'}</div>
          <div className="mt-1 text-sm text-[var(--text-muted)]">
            {selected.length} من {group.items.length} صنف • <bdi>{formatMoneyWithCurrency(total)}</bdi>
            {group.urgent ? <span className="font-bold text-red-700"> • {group.urgent} عاجل</span> : null}
          </div>
        </div>
        <div className="mr-auto flex items-center gap-2">
          {group.supplier_id === null ? (
            <select
              aria-label="مورد هذه الطلبية"
              className="h-10 rounded-2xl border border-[var(--line)] bg-white px-3 text-sm"
              value={chosenSupplier}
              onChange={(event) => setChosenSupplier(event.target.value)}
            >
              <option value="">اختر المورد</option>
              {suppliers.map((supplier) => (
                <option key={supplier.id} value={supplier.id}>
                  {supplier.name}
                </option>
              ))}
            </select>
          ) : null}
          <Button type="button" variant="ghost" onClick={onOpenPurchases}>
            فتح المشتريات
          </Button>
          <Button type="button" onClick={() => once(() => createDraft.mutateAsync())} disabled={createDraft.isPending || !selected.length || !supplierId}>
            {createDraft.isPending ? 'جارٍ الحفظ...' : 'حفظ كمسودة شراء'}
          </Button>
        </div>
      </div>
      <div className="max-h-[520px] overflow-auto">
        <table className="w-full text-right text-sm">
          <thead className="sticky top-0 z-10 bg-[var(--muted)]">
            <tr className="border-b border-[var(--line)]">
              <th className="px-4 py-3">
                <input
                  type="checkbox"
                  aria-label="تحديد كل الأصناف"
                  checked={allSelected}
                  onChange={() => setEdits(allSelected ? Object.fromEntries(group.items.map((item) => [item.product_id, 0])) : {})}
                />
              </th>
              <th className="px-4 py-3">المنتج</th>
              <th className="px-4 py-3">المخزون</th>
              <th className="px-4 py-3">البيع المتوقع يومياً</th>
              <th className="px-4 py-3">يكفي</th>
              <th className="px-4 py-3">الكمية المقترحة</th>
              <th className="px-4 py-3">الكلفة</th>
            </tr>
          </thead>
          <tbody>
            {group.items.map((item) => {
              const quantity = quantityOf(item)
              return (
                <tr key={item.product_id} className={`border-b border-[var(--line)] ${quantity > 0 ? '' : 'opacity-50'}`}>
                  <td className="px-4 py-3">
                    <input
                      type="checkbox"
                      aria-label={`طلب ${item.name}`}
                      checked={quantity > 0}
                      onChange={() => setQuantity(item, quantity > 0 ? 0 : item.suggested_quantity)}
                    />
                  </td>
                  <td className="px-4 py-3">
                    <button type="button" className="text-right font-bold underline-offset-4 hover:underline" onClick={() => onOpenChart(item)}>
                      {item.name}
                    </button>
                  </td>
                  <td className="px-4 py-3">
                    {formatQuantity(item.stock)} {item.unit}
                    {item.on_order > 0 ? (
                      <div className="text-xs text-[var(--text-muted)]">+ {formatQuantity(item.on_order)} في مسودات</div>
                    ) : null}
                  </td>
                  <td className="px-4 py-3">{formatDemand(item.daily_demand)}</td>
                  <td className="px-4 py-3">
                    <DaysLeft item={item} />
                  </td>
                  <td className="px-4 py-3">
                    <QuantityInput label={`كمية ${item.name}`} value={quantity} onChange={(value) => setQuantity(item, value)} />
                  </td>
                  <td className="px-4 py-3">{formatMoneyWithCurrency(quantity * item.unit_cost)}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </Card>
  )
}

function QuantityInput({ label, value, onChange }: { label: string; value: number; onChange: (value: number) => void }) {
  // النص المكتوب يبقى كما هو أثناء الكتابة ("0." مثلاً)، ونعود للقيمة الفعلية عند الخروج من الحقل
  const [draft, setDraft] = useState<string | null>(null)
  return (
    <Input
      type="number"
      min="0"
      step="any"
      aria-label={label}
      className="w-24 text-center font-bold"
      value={draft ?? String(value)}
      onChange={(event) => {
        setDraft(event.target.value)
        onChange(Math.max(0, Number(event.target.value) || 0))
      }}
      onBlur={() => setDraft(null)}
    />
  )
}

function DaysLeft({ item }: { item: ReplenishmentItem }) {
  const text =
    item.urgency === 'out'
      ? 'نفد'
      : item.days_left === null
        ? 'أكثر من شهرين'
        : item.days_left === 0
          ? 'أقل من يوم'
          : daysText(item.days_left)
  const tone =
    item.urgency === 'out'
      ? 'bg-red-50 text-red-700'
      : item.urgency === 'critical'
        ? 'bg-amber-50 text-amber-800'
        : 'bg-slate-100 text-slate-700'
  return <span className={`whitespace-nowrap rounded-full px-3 py-1 text-xs font-bold ${tone}`}>{text}</span>
}

function AccuracyNote({ report }: { report: ReplenishmentReport }) {
  const { accuracy } = report
  if (!accuracy.available || accuracy.model_error_percent === null || accuracy.baseline_error_percent === null) {
    return <p className="px-2 text-sm text-[var(--text-muted)]">لا توجد بيانات كافية لقياس دقة التوقع بعد، فراجع الكميات قبل الحفظ.</p>
  }
  const usesModel = accuracy.model === 'weekday_level'
  const error = usesModel ? accuracy.model_error_percent : accuracy.baseline_error_percent
  return (
    <p className="px-2 text-sm text-[var(--text-muted)]">
      جرّبنا التوقع على آخر {accuracy.test_days} يوماً: متوسط الخطأ {error}% لكل منتج في الأسبوع
      {usesModel
        ? `، مقابل ${accuracy.baseline_error_percent}% لمتوسط آخر 28 يوماً.`
        : '، وهو متوسط آخر 28 يوماً لأنه كان الأدق في متجرك.'}
    </p>
  )
}

function ProductChart({ product, onClose }: { product: { id: number; name: string }; onClose: () => void }) {
  const query = useQuery({
    queryKey: ['forecast', 'product', product.id],
    queryFn: () => apiGet<ProductForecast>(`/forecast/products/${product.id}`),
  })
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-4">
        <div>
          <div className="text-2xl font-black">{product.name}</div>
          <div className="mt-1 text-sm text-[var(--text-muted)]">المبيع الفعلي آخر 6 أسابيع، والمتوقع للأسبوعين القادمين</div>
        </div>
        <Button type="button" variant="secondary" onClick={onClose}>
          إغلاق
        </Button>
      </div>
      {query.isLoading ? (
        <div className="py-16 text-center text-[var(--text-muted)]">جارٍ التحميل...</div>
      ) : query.isError ? (
        <div className="py-16 text-center text-red-700">{query.error.message}</div>
      ) : query.data ? (
        <ForecastChart data={query.data} />
      ) : null}
    </div>
  )
}

function DaysField({ label, value, min, onChange }: { label: string; value: number; min: number; onChange: (value: number) => void }) {
  const [draft, setDraft] = useState<string | null>(null)
  return (
    <label className="flex items-center gap-2 text-sm font-bold">
      <span className="text-[var(--text-muted)]">{label}</span>
      <Input
        type="number"
        min={min}
        max={30}
        className="w-20 text-center font-bold"
        value={draft ?? String(value)}
        onChange={(event) => {
          setDraft(event.target.value)
          // حقل فارغ أثناء الكتابة ليس رقماً جديداً
          if (event.target.value.trim()) onChange(clampDays(Number(event.target.value), min))
        }}
        onBlur={() => setDraft(null)}
      />
      <span className="text-[var(--text-muted)]">يوم</span>
    </label>
  )
}

function Stat({ title, value, tone }: { title: string; value: string; tone?: string }) {
  return (
    <Card className="p-4">
      <div className="text-sm text-[var(--text-muted)]">{title}</div>
      <div className={`mt-2 text-2xl font-black ${tone ?? ''}`}>{value}</div>
    </Card>
  )
}

function daysText(days: number) {
  return days === 1 ? 'يوم واحد' : days === 2 ? 'يومان' : days <= 10 ? `${days} أيام` : `${days} يوماً`
}

function formatQuantity(value: number) {
  return Number.isInteger(value) ? String(value) : value.toFixed(2)
}

function formatDemand(value: number) {
  return value >= 10 ? String(Math.round(value)) : value.toFixed(1)
}
