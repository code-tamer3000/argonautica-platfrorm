import type { NotificationKind, NotificationOut } from '../../lib/types'
import { newsNotificationLabel } from './newsNotification'

const KIND_LABEL: Record<NotificationKind, string> = {
  dm: 'написал(а) вам',
  reply: 'ответил(а) на ваше сообщение',
  news: '',
  mention: 'упомянул(а) вас',
  cabin_granted: '',
  admin: '',
  task_comment: '',
  task_returned: '',
  survey_submitted: '',
  torch_granted: '',
}

// Склонение «N сообщений» для схлопнутого DM-бёрста (group_count > 1).
function messagesWord(n: number): string {
  const mod10 = n % 10
  const mod100 = n % 100
  if (mod10 === 1 && mod100 !== 11) return 'сообщение'
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return 'сообщения'
  return 'сообщений'
}

// Склонение «N анкет» для схлопнутого survey-бёрста (group_count > 1).
function surveysWord(n: number): string {
  const mod10 = n % 10
  const mod100 = n % 100
  if (mod10 === 1 && mod100 !== 11) return 'новая анкета'
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return 'новые анкеты'
  return 'новых анкет'
}

function kindLabel(n: NotificationOut): string {
  if (n.kind === 'dm' && n.group_count > 1) {
    return `написал(а) вам ${n.group_count} ${messagesWord(n.group_count)}`
  }
  if (n.kind === 'news') return newsNotificationLabel(n)
  if (n.kind === 'survey_submitted') {
    return n.group_count > 1 ? `${n.group_count} ${surveysWord(n.group_count)}` : 'сдал(а) анкету'
  }
  return KIND_LABEL[n.kind]
}

const KIND_FALLBACK: Record<NotificationKind, string> = {
  dm: 'Новое сообщение',
  reply: 'Новый ответ',
  news: 'Смотреть в новостях',
  mention: 'Вас упомянули',
  cabin_granted: 'Вам открыт доступ к разделу «Каюта»',
  admin: 'Уведомление от администрации',
  task_comment: 'Новый комментарий к вашей сдаче',
  task_returned: 'Задача возвращена на доработку. Вы можете отправить сдачу повторно.',
  survey_submitted: 'Посмотреть ответы в разделе «Анкета»',
  torch_granted: 'Вам открыт доступ к разделу «Грот»',
}

// Заголовок системного уведомления (без автора). admin — берём из n.title.
const SYSTEM_TITLE: Partial<Record<NotificationKind, string>> = {
  cabin_granted: 'Каюта',
  task_comment: 'Задачи',
  task_returned: 'Задачи',
  survey_submitted: 'Анкета',
  torch_granted: 'Грот',
}

export function notificationText(n: NotificationOut) {
  const title = n.actor_id == null
    ? n.kind === 'admin'
      ? (n.title ?? 'Администрация')
      : (SYSTEM_TITLE[n.kind] ?? 'Система')
    : n.actor_name
  return { title, action: kindLabel(n), preview: n.preview ?? KIND_FALLBACK[n.kind] }
}
