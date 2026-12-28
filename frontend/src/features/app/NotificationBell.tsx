import { useEffect, useRef, useState } from 'react'
import { useMarkNotificationsRead, useNotifications } from '../../api/notifications'
import { useUsersMap } from '../../api/users'
import { Avatar } from '../../components/Avatar'
import { EmptyState } from '../../components/EmptyState'
import { IconAlert, IconBell, IconCheck, IconFlame } from '../../components/icons'
import { useIsOfflineEmpty } from '../../hooks/useOfflineEmpty'
import { timeHM } from '../../lib/format'
import type { NotificationOut } from '../../lib/types'
import { notificationText } from './notificationText'
import { useOpenNotification } from './useOpenNotification'
import styles from './notifications.module.css'

export function NotificationBell() {
  const { data, isLoading, isError, dataUpdatedAt } = useNotifications()
  const markRead = useMarkNotificationsRead()
  const users = useUsersMap()
  const openTarget = useOpenNotification()
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)

  // Закрытие по клику вне панели.
  useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    return () => document.removeEventListener('mousedown', onDoc)
  }, [open])

  const items = data?.items ?? []
  const unread = data?.unread_count ?? 0
  const offlineEmpty = useIsOfflineEmpty({ isLoading, isError, dataUpdatedAt, isEmpty: items.length === 0 })

  function onItem(n: NotificationOut) {
    if (!n.read_at) markRead.mutate(n)
    setOpen(false)
    openTarget(n)
  }

  return (
    <div className={styles.bellWrap} ref={ref}>
      <button
        className={styles.bellBtn}
        onClick={() => setOpen((v) => !v)}
        aria-label="Уведомления"
      >
        <IconBell size={20} />
        {unread > 0 && (
          <span className={styles.bellBadge}>{unread > 99 ? '99+' : unread}</span>
        )}
      </button>

      {open && (
        <div className={styles.panel}>
          <div className={styles.panelHead}>
            <span>Уведомления</span>
            {unread > 0 && (
              <button className={styles.markAll} onClick={() => markRead.mutate(undefined)}>
                Прочитать все
              </button>
            )}
          </div>
          <div className={styles.panelList}>
            {items.length === 0 && (
              <EmptyState>{offlineEmpty ? 'Нет сети — не можем загрузить уведомления.' : 'Пока пусто'}</EmptyState>
            )}
            {items.map((n) => {
              const system = n.actor_id == null
              const { title, action, preview } = notificationText(n)
              return (
                <button
                  key={n.id}
                  className={`${styles.item} ${n.read_at ? '' : styles.itemUnread}`}
                  onClick={() => onItem(n)}
                >
                  {system ? (
                    <span className={styles.systemIcon}>
                      {n.kind === 'survey_submitted' ? (
                        <IconCheck size={20} />
                      ) : n.kind === 'torch_granted' ? (
                        <IconFlame size={20} />
                      ) : (
                        <IconAlert size={20} />
                      )}
                    </span>
                  ) : (
                    <Avatar name={n.actor_name ?? '?'} url={users.get(n.actor_id!)?.avatar_url} size={34} />
                  )}
                  <div className={styles.itemBody}>
                    <div className={styles.itemTitle}>
                      <span className={styles.itemActor}>{title}</span>{' '}
                      {action && <span className={styles.itemKind}>{action}</span>}
                    </div>
                    <div className={styles.itemText}>{preview}</div>
                  </div>
                  <span className={styles.itemTime}>{timeHM(n.created_at)}</span>
                  {!n.read_at && <span className={styles.itemDot} />}
                </button>
              )
            })}
          </div>
        </div>
      )}
    </div>
  )
}
