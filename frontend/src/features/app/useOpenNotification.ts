import { useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import { useRooms } from '../../api/rooms'
import type { NotificationKind } from '../../lib/types'

type NotificationTarget = { kind: NotificationKind; room_id: number | null; task_id?: number | null }

export function useNotificationPath() {
  const { data: rooms } = useRooms()
  return useCallback((n: NotificationTarget) => {
    switch (n.kind) {
      case 'cabin_granted': return '/cabin'
      case 'torch_granted': return '/torch'
      case 'survey_submitted': return '/admin/survey'
      case 'news': return '/news'
      case 'task_returned':
      case 'task_comment':
        if (n.task_id != null) return `/tasks/${n.task_id}`
    }
    if (n.room_id == null) return null
    const room = rooms?.find((r) => r.id === n.room_id)
    const segment = room?.type === 'channel' ? 'diaries' : 'chats'
    return `/${segment}/${n.room_id}`
  }, [rooms])
}

export function useOpenNotification() {
  const navigate = useNavigate()
  const notificationPath = useNotificationPath()
  return useCallback((n: NotificationTarget) => {
    const path = notificationPath(n)
    if (path) navigate(path)
  }, [navigate, notificationPath])
}
