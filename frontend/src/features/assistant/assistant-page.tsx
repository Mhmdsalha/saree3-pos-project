import { useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Send, Settings2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Dialog } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { apiGet, apiRequest } from '@/lib/api-client'
import { publishNotice } from '@/lib/notice-center'
import { formatMoneyWithCurrency } from '@/lib/storefront'
import { formatHebronDayLabel } from '@/lib/time'
import type { AssistantAnswer, AssistantColumn, AssistantStatus } from '@/types/api'

const STATUS_KEY = ['assistant', 'status']
const MAX_QUESTION_LENGTH = 400
const NUMERIC_KINDS: Array<AssistantColumn['kind']> = ['money', 'quantity', 'count', 'percent']

export function AssistantPage() {
  const [question, setQuestion] = useState('')
  const [settingsOpen, setSettingsOpen] = useState(false)
  const statusQuery = useQuery({ queryKey: STATUS_KEY, queryFn: () => apiGet<AssistantStatus>('/assistant/status') })
  const ask = useMutation({
    mutationFn: (text: string) =>
      apiRequest<AssistantAnswer>('/assistant/ask', { method: 'POST', body: JSON.stringify({ question: text }) }),
  })
  const status = statusQuery.data
  const provider = status?.providers.find((item) => item.id === status.provider)

  const submit = (text: string) => {
    const trimmed = text.trim()
    if (trimmed.length < 3 || ask.isPending) return
    setQuestion(trimmed)
    ask.mutate(trimmed)
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 overflow-y-auto pb-4 pr-1">
      <Card className="shrink-0 space-y-4 p-4">
        <form
          className="flex gap-2"
          onSubmit={(event: FormEvent) => {
            event.preventDefault()
            submit(question)
          }}
        >
          <Input
            aria-label="سؤالك"
            className="h-12 text-base"
            placeholder="مثال: كم بعنا قهوة الأسبوع الماضي؟"
            maxLength={MAX_QUESTION_LENGTH}
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
          />
          <Button type="submit" className="h-12 px-5 text-sm" disabled={ask.isPending || question.trim().length < 3}>
            <Send className="h-4 w-4" aria-hidden />
            {ask.isPending ? 'جارٍ البحث...' : 'اسأل'}
          </Button>
        </form>

        {status ? (
          <div>
            <h3 className="text-sm font-bold">أسئلة جاهزة، تعمل دون إنترنت</h3>
            <div className="mt-2 flex flex-wrap gap-2">
              {status.ready_questions.map((item) => (
                <button
                  key={item}
                  type="button"
                  disabled={ask.isPending}
                  onClick={() => submit(item)}
                  className="rounded-2xl border border-[var(--line)] bg-white px-3 py-2 text-sm hover:bg-[var(--muted)] disabled:opacity-60"
                >
                  {item}
                </button>
              ))}
            </div>
          </div>
        ) : statusQuery.isError ? (
          <p className="text-sm text-red-700">{statusQuery.error.message}</p>
        ) : null}

        {status ? (
          <div className="flex flex-wrap items-center gap-3 border-t border-[var(--line)] pt-3 text-sm leading-7 text-[var(--text-muted)]">
            <p className="min-w-0 flex-1">
              {provider
                ? `أسئلتك المكتوبة تمر عبر ${provider.label}. يُرسل نص السؤال فقط، وتبقى أرقام متجرك على هذا الجهاز.`
                : 'لتكتب أسئلتك بنفسك، أضف مفتاحاً مجانياً مرة واحدة.'}
            </p>
            <Button type="button" variant={provider ? 'ghost' : 'default'} onClick={() => setSettingsOpen(true)}>
              <Settings2 className="h-4 w-4" aria-hidden />
              {provider ? 'إعداد الخدمة' : 'إضافة المفتاح'}
            </Button>
          </div>
        ) : null}
      </Card>

      <div aria-live="polite" className="shrink-0">
        {ask.isPending ? (
          <Card className="p-8 text-center text-[var(--text-muted)]">جارٍ البحث في بيانات متجرك...</Card>
        ) : ask.isError ? (
          <Card className="p-8 text-center text-red-700">{ask.error.message}</Card>
        ) : ask.data ? (
          <AnswerCard answer={ask.data} />
        ) : null}
      </div>

      <Dialog open={settingsOpen} onClose={() => setSettingsOpen(false)}>
        {status ? <SettingsDialog status={status} onClose={() => setSettingsOpen(false)} /> : null}
      </Dialog>
    </div>
  )
}

function AnswerCard({ answer }: { answer: AssistantAnswer }) {
  if (!answer.answerable) {
    return (
      <Card className="space-y-2 p-5">
        <h3 className="text-lg font-black">{answer.question}</h3>
        <p className="leading-7">{answer.explanation || 'بيانات المتجر لا تجيب عن هذا السؤال.'}</p>
      </Card>
    )
  }
  return (
    <Card className="space-y-4 p-5">
      <div>
        <h3 className="text-sm font-bold text-[var(--text-muted)]">{answer.question}</h3>
        {answer.answer ? <p className="mt-2 text-xl font-black leading-9">{answer.answer}</p> : null}
        {!answer.rows.length ? <p className="mt-2 text-xl font-black">لا توجد نتائج مطابقة.</p> : null}
      </div>
      {answer.rows.length ? <ResultTable answer={answer} /> : null}
      {answer.truncated ? (
        <p className="text-sm text-[var(--text-muted)]">تظهر أول {answer.rows.length} نتيجة فقط. حدّد السؤال أكثر لترى الباقي.</p>
      ) : null}
      <details className="text-sm leading-7 text-[var(--text-muted)]">
        <summary className="cursor-pointer font-bold">كيف حُسبت؟</summary>
        <p className="mt-2">{answer.explanation}</p>
        {answer.source === 'model' ? <p>كتب الاستعلام نموذج ذكاء اصطناعي وقد يخطئ، فتأكد منه قبل قرار مهم.</p> : null}
        <pre dir="ltr" className="mt-2 overflow-x-auto whitespace-pre-wrap rounded-2xl bg-[var(--muted)] p-4 text-left text-xs leading-6">
          {answer.sql}
        </pre>
      </details>
    </Card>
  )
}

function ResultTable({ answer }: { answer: AssistantAnswer }) {
  return (
    <div className="max-h-[28rem] overflow-auto rounded-2xl border border-[var(--line)]">
      <table className="w-full text-right text-sm">
        <thead className="sticky top-0 bg-[var(--muted)]">
          <tr>
            {answer.columns.map((column) => (
              <th key={column.name} scope="col" className="whitespace-nowrap px-4 py-3">
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {answer.rows.map((row, index) => (
            <tr key={index} className="border-t border-[var(--line)]">
              {answer.columns.map((column, position) => (
                <td
                  key={column.name}
                  className={`px-4 py-2 ${NUMERIC_KINDS.includes(column.kind) ? 'whitespace-nowrap tabular-nums' : ''}`}
                >
                  <bdi>{formatCell(row[position], column.kind)}</bdi>
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function formatCell(value: string | number | null, kind: AssistantColumn['kind']) {
  if (value === null) return 'غير محدد'
  if (typeof value === 'string') {
    return kind === 'date' && /^\d{4}-\d{2}-\d{2}$/.test(value) ? formatHebronDayLabel(value) : value
  }
  if (kind === 'money') return formatMoneyWithCurrency(value)
  if (kind === 'text') return String(value)
  const text = value.toLocaleString('en-US', { maximumFractionDigits: 2 })
  return kind === 'percent' ? `${text}%` : text
}

function SettingsDialog({ status, onClose }: { status: AssistantStatus; onClose: () => void }) {
  const queryClient = useQueryClient()
  const [providerId, setProviderId] = useState(status.provider ?? status.providers[0].id)
  const [model, setModel] = useState(status.model ?? '')
  const [apiKey, setApiKey] = useState('')
  const provider = status.providers.find((item) => item.id === providerId) ?? status.providers[0]
  const hasSavedKey = status.provider === providerId

  const finish = (next: AssistantStatus, message: string) => {
    queryClient.setQueryData(STATUS_KEY, next)
    publishNotice(message, 'success')
    onClose()
  }
  const save = useMutation({
    mutationFn: () =>
      apiRequest<AssistantStatus>('/assistant/settings', {
        method: 'PUT',
        body: JSON.stringify({ provider: providerId, model: model.trim() || null, api_key: apiKey.trim() || null }),
      }),
    onSuccess: (next) => finish(next, 'المفتاح يعمل، وحُفظ.'),
  })
  const remove = useMutation({
    mutationFn: () => apiRequest<AssistantStatus>('/assistant/settings', { method: 'DELETE' }),
    onSuccess: (next) => finish(next, 'حُذف المفتاح من هذا الجهاز.'),
  })
  const busy = save.isPending || remove.isPending
  const error = save.error ?? remove.error

  return (
    <form
      className="space-y-4"
      role="dialog"
      aria-modal="true"
      aria-label="إعداد خدمة الذكاء الاصطناعي"
      onSubmit={(event) => {
        event.preventDefault()
        save.mutate()
      }}
    >
      <h3 className="text-xl font-black">إعداد خدمة الذكاء الاصطناعي</h3>

      <fieldset className="flex gap-2">
        <legend className="mb-2 text-sm font-bold">الخدمة</legend>
        {status.providers.map((item) => (
          <button
            key={item.id}
            type="button"
            aria-pressed={item.id === providerId}
            onClick={() => {
              setProviderId(item.id)
              setModel(item.id === status.provider ? (status.model ?? '') : '')
              setApiKey('')
            }}
            className={`flex-1 rounded-2xl border px-4 py-2 text-sm font-bold ${
              item.id === providerId ? 'border-slate-800 bg-slate-800 text-white' : 'border-[var(--line)] bg-white hover:bg-[var(--muted)]'
            }`}
          >
            {item.label}
          </button>
        ))}
      </fieldset>

      <p className="text-sm leading-7 text-[var(--text-muted)]">
        أنشئ مفتاحاً مجانياً من{' '}
        <a href={provider.key_url} target="_blank" rel="noreferrer" className="font-bold underline" dir="ltr">
          {new URL(provider.key_url).host}
        </a>{' '}
        ثم الصقه هنا. يُحفظ مشفّراً على جهاز الخادم فقط.
        {providerId === 'gemini' ? ' قد تستخدم Google نصوص الأسئلة المجانية لتحسين خدماتها.' : ''}
      </p>

      <label className="block text-sm font-bold">
        المفتاح
        <Input
          className="mt-2 font-normal"
          dir="ltr"
          type="password"
          autoComplete="off"
          value={apiKey}
          placeholder={hasSavedKey ? 'محفوظ. اتركه فارغاً لإبقائه' : ''}
          onChange={(event) => setApiKey(event.target.value)}
        />
      </label>

      <label className="block text-sm font-bold">
        النموذج (اختياري)
        <Input
          className="mt-2 font-normal"
          dir="ltr"
          value={model}
          placeholder={provider.default_model}
          onChange={(event) => setModel(event.target.value)}
        />
      </label>

      {error ? <p role="alert" className="text-sm text-red-700">{error.message}</p> : null}

      <div className="flex flex-wrap gap-2">
        <Button type="submit" disabled={busy || (!apiKey.trim() && !hasSavedKey)}>
          {save.isPending ? 'جارٍ التحقق...' : 'تحقق واحفظ'}
        </Button>
        {status.configured ? (
          <Button type="button" variant="ghost" disabled={busy} onClick={() => remove.mutate()}>
            حذف المفتاح
          </Button>
        ) : null}
        <Button type="button" variant="ghost" className="mr-auto" onClick={onClose}>
          إغلاق
        </Button>
      </div>
    </form>
  )
}
