import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useNotificationIntake } from '../features/app/useNotificationIntake'
import { http } from '../lib/apiClient'
import type { NotificationListOut, NotificationOut } from '../lib/types'
import { dashboardKey } from './dashboard'

export const notificationsKey = ['notifications'] as const

export function useNotifications() {
  const intakeId = useNotificationIntake()
  const query = intakeId == null ? '' : `?intake_id=${intakeId}`
  return useQuery({
    queryKey: [...notificationsKey, intakeId],
    queryFn: () => http.get<NotificationListOut>(`/api/notifications${query}`),
  })
}

// Без строки отмечаем всю ленту. По клику передаём только выбранное уведомление.
export function useMarkNotificationsRead() {
  const qc = useQueryClient()
  const intakeId = useNotificationIntake()
  const query = intakeId == null ? '' : `?intake_id=${intakeId}`
  return useMutation({
    mutationFn: (notification?: Pick<NotificationOut, 'id' | 'message_id'>) =>
      http.post<NotificationListOut>(`/api/notifications/read${query}`, {
        notification_id: notification?.id ?? null,
        message_id: notification?.message_id ?? null,
        all_visible: !notification,
        // Старый API пропускает новые поля. Нулевой курсор защищает от «прочитать всё».
        up_to_id: notification || intakeId != null ? 0 : null,
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: notificationsKey })
      void qc.invalidateQueries({ queryKey: dashboardKey })
    },
  })
}
