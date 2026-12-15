# واجهة سريع (FlowPOS)

واجهة الكاشير والإدارة، وواجهة الجوال كقارئ باركود: React 19 وTypeScript وVite وTailwind CSS 4 وTanStack Query.

| الصفحة | الملف | يقدّمها السيرفر على |
|---|---|---|
| الكاشير والإدارة | `index.html` ← `src/main.tsx` | `/frontend-react/` |
| الجوال | `mobile.html` ← `src/mobile-main.tsx` | `/mobile-react/` |

## التطوير

```powershell
npm ci
npm run dev
```

افتح `http://localhost:3001/frontend-react/`. طلبات الـ API تُحوَّل إلى السيرفر على `http://localhost:8000`
(القائمة في [`vite.config.ts`](vite.config.ts)؛ أي مسار API جديد يُضاف إليها).

## البناء

```powershell
npm run build
```

الناتج في `dist/`، والسيرفر يقدّمه مباشرة، ومثبّت ويندوز يضمّه داخله.

## أين تجد الأشياء

```
src/
  features/      صفحة لكل قسم: cashier وinventory وforecast وanomalies وassistant...
  components/    ui/ عناصر عامة، layout/ الإطار والقائمة الجانبية
  lib/           api-client للطلبات، auth للجلسة، offline-db لفواتير انقطاع الاتصال
  types/api.ts   أنواع ردود الـ API
  mobile/        واجهة الجوال
```

`npx eslint .` يُظهر حالياً 22 ملاحظة قديمة، فلا تُضف عليها.
