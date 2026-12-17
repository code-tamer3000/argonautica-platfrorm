import { useMemo } from 'react'
import { useRooms } from '../../api/rooms'
import { useTasks } from '../../api/tasks'
import { useUiStore } from '../../stores/ui'
import { useAuth } from '../auth/AuthContext'
import { findNewsRoom } from './newsRoom'

export interface NavBadges {
  chats: number // Σ непрочитанных по личкам и группам
  channels: number // Σ по каналам (кроме новостей)
  news: number // непрочитанные в новостном канале
  rubka: number // общий бейдж «Рубки» = chats + channels
  torch: number // непрочитанные в чатах раздела «Грот» (torch_scope), только когда раздел открыт
  tasks: number // задачи, требующие внимания (attention_count из GET /api/tasks)
}

// Агрегированные счётчики для бейджей навигации. Считаются из уже загруженных комнат
// (useRooms) — отдельный бэкенд не нужен, unread_count там уже есть. Бейдж задач
// берём из того же useTasks(), что и экран «Задачи» — общий кэш react-query.
export function useNavBadges(): NavBadges {
  const { user } = useAuth()
  const isAdmin = user?.role === 'admin'
  const isObserver = !!user?.is_observer
  const { data: rooms } = useRooms()
  const currentIntakeId = useUiStore((s) => s.adminCurrentIntakeId)
  // Наблюдателю задачи закрыты — эндпоинт не дёргаем (иначе 403), бейдж всё равно скрыт.
  const { data: tasks } = useTasks({ enabled: !isObserver })
  return useMemo(() => {
    let chats = 0
    let channels = 0
    let torch = 0
    const news = findNewsRoom(rooms, isAdmin, currentIntakeId)?.unread_count ?? 0
    // Чаты раздела «Грот» (torch_scope) считаем на его пункт меню, а не на «Рубку» —
    // но только когда раздел самому пользователю открыт: пока он закрыт заглушкой,
    // такие комнаты (заявка) живут в Рубке (см. RoomList.torchLocked).
    const torchOpen = isAdmin || !!user?.torch_unlocked
    for (const r of rooms ?? []) {
      if (r.is_news) continue
      if (r.torch_scope && torchOpen) torch += r.unread_count
      else if (r.type === 'dm' || r.type === 'group') chats += r.unread_count
      else if (r.type === 'channel') channels += r.unread_count
    }
    // Админ задачи не выполняет — бейдж «Задачи» для него всегда пуст.
    const taskBadge = isAdmin ? 0 : (tasks?.attention_count ?? 0)
    return { chats, channels, news, rubka: chats + channels, torch, tasks: taskBadge }
  }, [rooms, tasks, isAdmin, currentIntakeId, user?.torch_unlocked])
}
