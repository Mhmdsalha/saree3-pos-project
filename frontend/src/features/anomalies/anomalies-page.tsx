import { useState } from 'react'
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { CircleAlert, Info, TriangleAlert } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Dialog } from '@/components/ui/dialog'
import { apiGet, apiRequest } from '@/lib/api-client'
import { publishNotice } from '@/lib/notice-center'
import { formatMoneyWithCurrency } from '@/lib/storefront'
import { formatHebronDayLabel, formatHebronShortDateTime } from '@/lib/time'
import type { AnomalyAlert, AnomalyEvidence, AnomalyReport, AnomalyStatus } from '@/types/api'

const PAGE_SIZE = 200

const TABS: Array<{ status: AnomalyStatus; label: string; empty: string }> = [
  { status: 'open', label: 'بانتظار المراجعة', empty: 'لا توجد حركات بانتظار مراجعتك.' },
  { status: 'confirmed', label: 'مشكلات مؤكدة', empty: 'لم تؤكد أي مشكلة بعد.' },
  { status: 'normal', label: 'لها سبب عادي', empty: 'لا توجد حركات صنّفتها كعادية بعد.' },
]

const SEVERITIES = {
  high: { label: 'مهم', icon: CircleAlert, tone: 'bg-red-50 text-red-700' },
  medium: { label: 'متوسط', icon: TriangleAlert, tone: 'bg-amber-50 text-amber-800' },
  info: { label: 'للعلم', icon: Info, tone: 'bg-slate-100 text-slate-700' },
}

const SAVED_MESSAGES: Record<AnomalyStatus, string> = {
  confirmed: 'حُفظت كمشكلة مؤكدة.',
  normal: 'حُفظت كحركة لها سبب عادي.',
  open: 'أُعيدت إلى قائمة المراجعة.',
}

export function AnomaliesPage() {
  const [status, setStatus] = useState<AnomalyStatus>('open')
  const [selected, setSelected] = useState<AnomalyAlert | null>(null)
  const query = useQuery({
    queryKey: ['anomalies', status],
    queryFn: () => apiGet<AnomalyReport>(`/anomalies?status=${status}&size=${PAGE_SIZE}`),
    placeholderData: keepPreviousData,
  })
  const report = query.data
  const tab = TABS.find((item) => item.status === status) ?? TABS[0]

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 overflow-y-auto pb-4 pr-1">
      <Card className="flex shrink-0 flex-wrap items-center gap-2 p-4">
        {TABS.map((item) => (
          <button
            key={item.status}
            type="button"
            aria-pressed={item.status === status}
            onClick={() => setStatus(item.status)}
            className={`rounded-2xl border px-4 py-2 text-sm font-bold ${
              item.status === status ? 'border-slate-800 bg-slate-800 text-white' : 'border-[var(--line)] bg-white hover:bg-[var(--muted)]'
            }`}
          >
            {item.label} ({report?.counts[item.status] ?? 0})
          </button>
        ))}
        <span className="mr-auto text-xs text-[var(--text-muted)]">
          {report?.scanned_through ? `آخر يوم فُحص: ${formatHebronDayLabel(report.scanned_through)}` : ''}
        </span>
      </Card>

      <p className="shrink-0 px-2 text-sm leading-7 text-[var(--text-muted)]">
        يقارن النظام كل يوم مكتمل بما هو معتاد في متجرك. التنبيه لا يعني وجود خطأ، فراجع الحركات قبل أن تحكم.
      </p>

      {query.isError ? (
        <Card className="p-8 text-center text-red-700">{query.error.message}</Card>
      ) : !report ? (
        <Card className="p-8 text-center text-[var(--text-muted)]">جارٍ التحميل...</Card>
      ) : !report.scanned_through ? (
        <Card className="p-8 text-center text-[var(--text-muted)]">لم يبدأ الفحص الأول بعد. يعمل تلقائياً بعد دقيقة من تشغيل النظام.</Card>
      ) : report.items.length ? (
        report.items.map((alert) => <AlertCard key={alert.id} alert={alert} onOpen={() => setSelected(alert)} />)
      ) : (
        <Card className="p-8 text-center text-[var(--text-muted)]">{tab.empty}</Card>
      )}
      {report && report.total > report.items.length ? (
        <p className="text-center text-sm text-[var(--text-muted)]">تظهر أحدث {report.items.length} من {report.total}.</p>
      ) : null}

      <Dialog open={selected !== null} onClose={() => setSelected(null)} className="max-w-3xl">
        {selected ? <ReviewDialog key={selected.id} alert={selected} onClose={() => setSelected(null)} /> : null}
      </Dialog>
    </div>
  )
}

function AlertCard({ alert, onOpen }: { alert: AnomalyAlert; onOpen: () => void }) {
  return (
    <Card className="flex shrink-0 items-start gap-4 p-4">
      <div className="min-w-0 flex-1">
        <AlertHeading alert={alert} />
        <p className="mt-2 text-sm leading-7">{alert.summary}</p>
        {alert.reviewed_at ? (
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            راجعه {alert.reviewed_by ?? 'مستخدم محذوف'}، {formatHebronShortDateTime(alert.reviewed_at)}
            {alert.note ? `: ${alert.note}` : ''}
          </p>
        ) : null}
      </div>
      <Button type="button" onClick={onOpen} aria-label={`مراجعة: ${alert.title} ${alert.user_name ?? alert.product_name ?? ''}`}>
        {alert.status === 'open' ? 'مراجعة' : 'عرض'}
      </Button>
    </Card>
  )
}

function AlertHeading({ alert }: { alert: AnomalyAlert }) {
  const severity = SEVERITIES[alert.severity]
  const Icon = severity.icon
  const subject = alert.user_name ?? alert.product_name
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <span className={`inline-flex items-center gap-1 rounded-full px-3 py-1 text-xs font-bold ${severity.tone}`}>
        <Icon className="h-3.5 w-3.5" aria-hidden />
        {severity.label}
      </span>
      <span className="text-lg font-black">
        {alert.title}
        {subject ? <span className="font-bold">: {subject}</span> : null}
      </span>
      <span className="text-sm text-[var(--text-muted)]">{formatHebronDayLabel(alert.date)}</span>
    </div>
  )
}

function ReviewDialog({ alert, onClose }: { alert: AnomalyAlert; onClose: () => void }) {
  const queryClient = useQueryClient()
  const [note, setNote] = useState(alert.note ?? '')
  const evidenceQuery = useQuery({
    queryKey: ['anomalies', 'evidence', alert.id],
    queryFn: () => apiGet<{ items: AnomalyEvidence[] }>(`/anomalies/${alert.id}/evidence`),
  })
  const review = useMutation({
    mutationFn: (status: AnomalyStatus) =>
      apiRequest<AnomalyAlert>(`/anomalies/${alert.id}/review`, { method: 'POST', body: JSON.stringify({ status, note }) }),
    onSuccess: (_, status) => {
      publishNotice(SAVED_MESSAGES[status], 'success')
      void queryClient.invalidateQueries({ queryKey: ['anomalies'] })
      onClose()
    },
    onError: (error: Error) => publishNotice(error.message, 'error'),
  })

  return (
    <div className="space-y-4" role="dialog" aria-modal="true" aria-label={alert.title}>
      <AlertHeading alert={alert} />
      <p className="text-sm leading-7">{alert.summary}</p>

      {evidenceQuery.isError ? (
        <p className="text-sm text-red-700">{evidenceQuery.error.message}</p>
      ) : !evidenceQuery.data ? (
        <p className="text-sm text-[var(--text-muted)]">جارٍ تحميل الحركات...</p>
      ) : evidenceQuery.data.items.length ? (
        <EvidenceTable items={evidenceQuery.data.items} />
      ) : alert.kind === 'price_drop' ? (
        <p className="text-sm text-[var(--text-muted)]">لا يوجد في سجل التدقيق تغيير سعر لهذا المنتج في تلك الأيام.</p>
      ) : null}

      <label className="block text-sm font-bold">
        ملاحظة (اختياري)
        <textarea
          className="mt-2 w-full rounded-2xl border border-[var(--line)] bg-white px-4 py-3 text-sm font-normal outline-none focus:border-[var(--ring)]"
          rows={2}
          maxLength={1000}
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
      </label>

      <div className="flex flex-wrap gap-2">
        {alert.status === 'open' ? (
          <>
            <Button type="button" disabled={review.isPending} onClick={() => review.mutate('normal')}>
              لها سبب عادي
            </Button>
            <Button type="button" disabled={review.isPending} onClick={() => review.mutate('confirmed')}>
              مشكلة مؤكدة
            </Button>
          </>
        ) : (
          <>
            <Button type="button" disabled={review.isPending} onClick={() => review.mutate(alert.status)}>
              حفظ الملاحظة
            </Button>
            <Button type="button" variant="ghost" disabled={review.isPending} onClick={() => review.mutate('open')}>
              إعادة إلى المراجعة
            </Button>
          </>
        )}
        <Button type="button" variant="ghost" className="mr-auto" onClick={onClose}>
          إغلاق
        </Button>
      </div>
    </div>
  )
}

function EvidenceTable({ items }: { items: AnomalyEvidence[] }) {
  const has = (key: keyof AnomalyEvidence) => items.some((item) => item[key] !== null)
  return (
    <div className="max-h-[340px] overflow-auto rounded-2xl border border-[var(--line)]">
      <table className="w-full text-right text-sm">
        <thead className="sticky top-0 bg-[var(--muted)]">
          <tr>
            <th className="px-4 py-3">الوقت</th>
            {has('invoice_id') ? <th className="px-4 py-3">الفاتورة</th> : null}
            {has('product_name') ? <th className="px-4 py-3">المنتج</th> : null}
            {has('quantity') ? <th className="px-4 py-3">الكمية</th> : null}
            {has('amount') ? <th className="px-4 py-3">المبلغ</th> : null}
            <th className="px-4 py-3">نفّذها</th>
            {has('note') ? <th className="px-4 py-3">السبب أو التفاصيل</th> : null}
          </tr>
        </thead>
        <tbody>
          {items.map((item, index) => (
            <tr key={index} className="border-t border-[var(--line)]">
              <td className="whitespace-nowrap px-4 py-2">{formatHebronShortDateTime(item.at)}</td>
              {has('invoice_id') ? <td className="px-4 py-2">#{item.invoice_id}</td> : null}
              {has('product_name') ? <td className="px-4 py-2">{item.product_name}</td> : null}
              {has('quantity') ? <td className="px-4 py-2">{item.quantity}</td> : null}
              {has('amount') ? (
                <td className="whitespace-nowrap px-4 py-2">
                  <bdi>{item.amount === null ? '' : formatMoneyWithCurrency(item.amount)}</bdi>
                </td>
              ) : null}
              <td className="px-4 py-2">{item.user_name ?? 'غير مسجل'}</td>
              {has('note') ? <td className="px-4 py-2">{item.note}</td> : null}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
