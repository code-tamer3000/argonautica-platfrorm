import type { NotificationOut } from '../../lib/types'

export function newsNotificationLabel(notification: NotificationOut): string {
  if (notification.group_count === 1) return 'опубликовал(а) новый пост'
  return `опубликовал(а) последний из ${notification.group_count} новых постов`
}
