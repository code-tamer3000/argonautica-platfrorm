import { useMemo } from 'react'
import { useAdminUsersMap } from '../../api/admin'
import { useRooms } from '../../api/rooms'
import { useTasks } from '../../api/tasks'
import { useUiStore } from '../../stores/ui'
import { isGrottoRoom, isRoomInIntake } from '../chat/util'
import { useChatUser, useParticipation } from './ExpeditionSelect'
import { findNewsRoom } from './newsRoom'

export interface NavBadges {
  chats: number // лички и группы с непрочитанными
  channels: number // дневники и каналы с непрочитанными, кроме новостей
  news: number // непрочитанные в новостном канале
  rubka: number // общий бейдж «Рубки» = chats + channels
  torch: number // чаты «Грота» с непрочитанными, когда раздел открыт
  tasks: number // задачи, требующие внимания (attention_count из GET /api/tasks)
}

// Агрегированные счётчики для бейджей навигации. Считаются из уже загруженных комнат
// (useRooms) — отдельный бэкенд не нужен, unread_count там уже есть. Бейдж задач
// берём из того же useTasks(), что и экран «Задачи» — общий кэш react-query.
export function useNavBadges(communicationsOnly = false): NavBadges {
  const user = useChatUser()
  const { state } = useParticipation()
  const scoped = state.status === 'ready' && !!state.data.communications
  const isAdmin = user?.role === 'admin'
  const { data: rooms } = useRooms()
  const legacyIntakeId = useUiStore((s) => s.adminCurrentIntakeId)
  const currentIntakeId = scoped ? user?.intake_id ?? null : legacyIntakeId
  const adminUsers = useAdminUsersMap(!scoped && isAdmin && currentIntakeId != null)
  const { data: tasks } = useTasks(!communicationsOnly)
  return useMemo(() => {
    let chats = 0
    let channels = 0
    let torch = 0
    const news = findNewsRoom(rooms, isAdmin, currentIntakeId)?.unread_count ?? 0
    const roomIntakeId = isAdmin ? currentIntakeId : user?.intake_id ?? null
    // Бейдж относится к тому разделу, в котором показывается комната.
    for (const r of rooms ?? []) {
      if (r.is_news || r.unread_count <= 0) continue
      const intakeFilter = r.type === 'channel' && !isAdmin ? null : roomIntakeId
      if (!scoped && !isRoomInIntake(r, intakeFilter, user?.id, adminUsers)) continue
      if (isGrottoRoom(r, user)) torch += 1
      else if (r.type === 'dm' || r.type === 'group') chats += 1
      else if (r.type === 'channel') channels += 1
    }
    // Админ задачи не выполняет — бейдж «Задачи» для него всегда пуст.
    const taskBadge = isAdmin ? 0 : (tasks?.attention_count ?? 0)
    return { chats, channels, news, rubka: chats + channels, torch, tasks: taskBadge }
  }, [rooms, tasks, isAdmin, currentIntakeId, user, adminUsers, scoped])
}
