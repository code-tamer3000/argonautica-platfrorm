import { useEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { useReadVisible, useUnreadMessages, type UnreadMessage } from '../../api/messages'

const position = (m: UnreadMessage) => m.thread_root_id ?? m.id

export function useViewportReads(roomId: number, container: RefObject<HTMLDivElement>) {
  const { data, isError } = useUnreadMessages(roomId)
  const { mutateAsync } = useReadVisible(roomId)
  const pending = useRef(new Set<number>())
  const retryAfter = useRef(0)
  const [submitted, setSubmitted] = useState<number[]>([])
  const [above, setAbove] = useState<UnreadMessage[]>([])
  const unread = useMemo(() => {
    const hidden = new Set(submitted)
    return data?.filter(item => !hidden.has(item.id)).sort(
      (a, b) => position(a) - position(b) || a.id - b.id,
    )
  }, [data, submitted])

  useEffect(() => {
    const el = container.current
    if (!el || !unread) return
    let frame = 0
    function measure() {
      if (!el || !unread || document.hidden) return
      const viewport = el.getBoundingClientRect()
      const bounds = new Map<number, DOMRect>()
      for (const node of el.querySelectorAll<HTMLElement>('[data-swipe][data-msg-id]')) {
        bounds.set(Number(node.dataset.msgId), node.getBoundingClientRect())
      }
      const oldest = Number(el.querySelector<HTMLElement>('[data-feed-id]')?.dataset.feedId)
      const visible: number[] = []
      const earlier: UnreadMessage[] = []
      for (const item of unread) {
        const rect = bounds.get(item.id)
        const anchor = rect ?? bounds.get(position(item))
        if (anchor ? anchor.bottom <= viewport.top : position(item) < oldest) {
          earlier.push(item)
        } else if (rect && rect.bottom > viewport.top && rect.top < viewport.bottom &&
                   Date.now() >= retryAfter.current && !pending.current.has(item.id)) {
          visible.push(item.id)
        }
      }
      setAbove(old => old.length === earlier.length && old[0]?.id === earlier[0]?.id ? old : earlier)
      for (let i = 0; i < visible.length; i += 100) {
        const ids = visible.slice(i, i + 100)
        ids.forEach(id => pending.current.add(id))
        setSubmitted(Array.from(pending.current))
        void mutateAsync(ids).catch(() => { retryAfter.current = Date.now() + 5000 }).finally(() => {
          ids.forEach(id => pending.current.delete(id))
          setSubmitted(Array.from(pending.current))
        })
      }
    }
    const schedule = () => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(measure)
    }
    const size = new ResizeObserver(schedule)
    const observeRows = () => {
      size.disconnect()
      size.observe(el)
      for (const row of el.children) size.observe(row)
      schedule()
    }
    observeRows()
    const rows = new MutationObserver(observeRows)
    rows.observe(el, { childList: true, subtree: true })
    el.addEventListener('scroll', schedule)
    document.addEventListener('visibilitychange', schedule)
    return () => {
      size.disconnect()
      rows.disconnect()
      cancelAnimationFrame(frame)
      el.removeEventListener('scroll', schedule)
      document.removeEventListener('visibilitychange', schedule)
    }
  }, [container, unread, mutateAsync])

  const threads = useMemo(() => {
    const byRoot = new Map<number, UnreadMessage[]>()
    for (const m of unread ?? []) {
      if (m.thread_root_id == null) continue
      const replies = byRoot.get(m.thread_root_id) ?? []
      replies.push(m)
      byRoot.set(m.thread_root_id, replies)
    }
    return byRoot
  }, [unread])
  return { above, threads, ready: data !== undefined, unavailable: isError }
}
