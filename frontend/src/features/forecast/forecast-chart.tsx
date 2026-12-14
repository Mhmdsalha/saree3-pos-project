import type { ReactNode } from 'react'
import { Bar, CartesianGrid, ComposedChart, Line, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import type { ProductForecast } from '@/types/api'

// الفعلي والمتوقع نفس المقياس، فاللون واحد والتقطيع هو ما يميّز التوقع
const SERIES = '#2563eb'
const STOCKOUT = '#cbd5e1'
const GRID = '#e6edf7'
const AXIS = '#708197'

type Point = { date: string; sold?: number; expected?: number; stockout?: boolean; closed?: boolean }

export function ForecastChart({ data }: { data: ProductForecast }) {
  const points: Point[] = [...data.history, ...data.forecast]
  const hasStockouts = data.history.some((day) => day.stockout)
  const today = data.forecast[0]?.date

  return (
    <div className="space-y-3">
      {!data.sufficient ? (
        <div className="rounded-2xl bg-amber-50 px-4 py-3 text-sm font-bold text-amber-800">
          بيانات غير كافية للتوقع: لدينا {data.observed_days} من 14 يوم بيع على الأقل.
        </div>
      ) : null}
      <div className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
        <LegendItem label={`المبيع الفعلي (${data.unit})`}>
          <line x1="0" y1="6" x2="24" y2="6" stroke={SERIES} strokeWidth="2" />
        </LegendItem>
        {data.forecast.length ? (
          <LegendItem label="المتوقع">
            <line x1="0" y1="6" x2="24" y2="6" stroke={SERIES} strokeWidth="2" strokeDasharray="5 4" />
          </LegendItem>
        ) : null}
        {hasStockouts ? (
          <LegendItem label="المخزون نافد (لا يُحسب كطلب صفر)">
            <rect x="2" width="20" height="12" fill={STOCKOUT} />
          </LegendItem>
        ) : null}
      </div>
      {/* الزمن من اليسار لليمين كباقي رسوم التقارير */}
      <div className="h-[320px]" dir="ltr">
        <ResponsiveContainer width="100%" height="100%">
          <ComposedChart data={points} barCategoryGap={0} margin={{ top: 12, right: 12, bottom: 0, left: 0 }}>
            <CartesianGrid stroke={GRID} vertical={false} />
            <XAxis dataKey="date" stroke={AXIS} tickLine={false} tickFormatter={shortDate} minTickGap={28} fontSize={12} />
            <YAxis stroke={AXIS} tickLine={false} axisLine={false} width={44} fontSize={12} />
            {/* خلفية بارتفاع الرسم كله لكل يوم نفاد، ولها محور مخفي لأنها ليست كمية */}
            <YAxis yAxisId="band" hide domain={[0, 1]} />
            <Bar yAxisId="band" dataKey={(point: Point) => (point.stockout ? 1 : 0)} fill={STOCKOUT} fillOpacity={0.6} isAnimationActive={false} />
            {today ? (
              <ReferenceLine
                x={today}
                stroke={AXIS}
                strokeDasharray="2 3"
                label={{ value: 'اليوم', position: 'insideTopLeft', fill: '#162031', fontSize: 12 }}
              />
            ) : null}
            <Tooltip
              content={({ active, payload }) =>
                active && payload?.length ? <PointTooltip point={payload[0].payload as Point} unit={data.unit} /> : null
              }
            />
            <Line dataKey="sold" stroke={SERIES} strokeWidth={2} dot={false} activeDot={{ r: 4 }} isAnimationActive={false} />
            <Line dataKey="expected" stroke={SERIES} strokeWidth={2} strokeDasharray="5 4" dot={false} activeDot={{ r: 4 }} isAnimationActive={false} />
          </ComposedChart>
        </ResponsiveContainer>
      </div>
      {data.forecast.length ? (
        <p className="text-sm">
          المتوقع للأيام السبعة القادمة: <b>{Math.round(data.forecast.slice(0, 7).reduce((sum, day) => sum + day.expected, 0))}</b> {data.unit}
        </p>
      ) : null}
    </div>
  )
}

function PointTooltip({ point, unit }: { point: Point; unit: string }) {
  const value = point.sold ?? point.expected ?? 0
  return (
    <div dir="rtl" className="rounded-2xl border border-[var(--line)] bg-white px-3 py-2 text-sm shadow-[var(--soft-shadow)]">
      <div className="text-xs text-[var(--text-muted)]">{longDate(point.date)}</div>
      <div className="mt-1 font-bold">
        {point.sold === undefined ? 'متوقع' : 'بيع'} {Number.isInteger(value) ? value : value.toFixed(1)} {unit}
      </div>
      {point.stockout ? <div className="mt-1 text-xs text-[var(--text-muted)]">نفد المخزون هذا اليوم</div> : null}
      {point.closed ? <div className="mt-1 text-xs text-[var(--text-muted)]">لا مبيعات في المتجر هذا اليوم</div> : null}
    </div>
  )
}

function LegendItem({ label, children }: { label: string; children: ReactNode }) {
  return (
    <span className="flex items-center gap-2">
      <svg width="24" height="12" aria-hidden="true">
        {children}
      </svg>
      {label}
    </span>
  )
}

function shortDate(value: string) {
  const [, month, day] = value.split('-')
  return `${Number(day)}/${Number(month)}`
}

function longDate(value: string) {
  return new Intl.DateTimeFormat('ar-PS', { weekday: 'long', day: 'numeric', month: 'long' }).format(new Date(`${value}T12:00:00`))
}
