import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { http } from '../lib/apiClient'
import type { NotificationListOut, NotificationOut } from '../lib/types'
import { dashboardKey } from './dashboard'

export const notificationsKey = ['notifications'] as const

export function useNotifications() {
  return useQuery({
    queryKey: notificationsKey,
    queryFn: () => http.get<NotificationListOut>('/api/notifications'),
  })
}

// Без строки отмечаем всю ленту. По клику передаём только выбранное уведомление.
export function useMarkNotificationsRead() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (notification?: Pick<NotificationOut, 'id' | 'message_id'>) =>
      http.post<NotificationListOut>('/api/notifications/read', {
        notification_id: notification?.id ?? null,
        message_id: notification?.message_id ?? null,
        // Старый API пропускает новые поля. Нулевой курсор защищает от «прочитать всё».
        up_to_id: notification ? 0 : null,
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: notificationsKey })
      void qc.invalidateQueries({ queryKey: dashboardKey })
    },
  })
}
