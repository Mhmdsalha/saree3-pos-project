import { useCallback, useRef } from 'react'

/**
 * يمنع تكرار عملية الحفظ بنقرة مزدوجة. disabled={isPending} وحده لا يكفي:
 * النقرة الثانية قد تصل قبل أن يعيد React رسم الزر معطّلاً.
 */
export function useSingleFlight() {
  const running = useRef(false)
  return useCallback(async (action: () => Promise<unknown>) => {
    if (running.current) return
    running.current = true
    try {
      await action()
    } catch {
      // الخطأ يُعرض للمستخدم من onError الخاص بالعملية
    } finally {
      running.current = false
    }
  }, [])
}
