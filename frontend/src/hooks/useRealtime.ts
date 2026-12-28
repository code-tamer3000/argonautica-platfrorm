import { useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'
import {
  applyReaction,
  appendMessage,
  bumpReplyCount,
  removeMessage,
  replaceMessage,
  updateAttachment,
} from '../api/cache'
import { useAdminUsersMap } from '../api/admin'
import { argonautsKey } from '../api/argonauts'
import { dashboardKey } from '../api/dashboard'
import { journalStructureKey } from '../api/journal'
import { unreadKey, type UnreadMessage } from '../api/messages'
import { notificationsKey } from '../api/notifications'
import { pinsKey } from '../api/pins'
import { roomsKey, useRooms } from '../api/rooms'
import {
  submissionCommentsKey,
  taskKey,
  taskSubmissionsKey,
  tasksKey,
} from '../api/tasks'
import { threadKey } from '../api/threads'
import { useUsersMap } from '../api/users'
import { useAuth } from '../features/auth/AuthContext'
import { isRoomInIntake } from '../features/chat/util'
import { newsNotificationLabel } from '../features/app/newsNotification'
import { useNotificationIntake } from '../features/app/useNotificationIntake'
import { useOpenNotification } from '../features/app/useOpenNotification'
import { http } from '../lib/apiClient'
import { hasPending as outboxHasPending } from '../lib/outbox'
import { wsClient } from '../lib/wsClient'
import type { NotificationKind, RoomOut, WsEvent } from '../lib/types'
import { notify } from '../stores/toast'
import { useUiStore } from '../stores/ui'

const NOTIF_FALLBACK: Record<NotificationKind, string> = {
  dm: 'Новое сообщение',
  reply: 'Ответил(а) на ваше сообщение',
  news: 'Новый пост в новостях',
  mention: 'Вас упомянули',
  cabin_granted: 'Вам открыт доступ к разделу «Каюта»',
  admin: 'Уведомление от администрации',
  task_comment: 'Новый комментарий к вашей сдаче',
  task_returned: 'Задача возвращена на доработку. Вы можете отправить сдачу повторно.',
  survey_submitted: 'Посмотреть ответы в разделе «Анкета»',
  torch_granted: 'Вам открыт доступ к разделу «Грот»',
}

function patchRooms(qc: QueryClient, fn: (rooms: RoomOut[]) => RoomOut[]): void {
  qc.setQueryData<RoomOut[]>(roomsKey, (old) => (old ? fn(old) : old))
}

const incUnread = (qc: QueryClient, roomId: number) =>
  patchRooms(qc, (rs) => rs.map((r) => (r.id === roomId ? { ...r, unread_count: r.unread_count + 1 } : r)))

function bumpRoom(qc: QueryClient, roomId: number): void {
  patchRooms(qc, (rs) => {
    const idx = rs.findIndex((r) => r.id === roomId)
    if (idx <= 0) return rs
    const next = rs.slice()
    const [r] = next.splice(idx, 1)
    next.unshift(r)
    return next
  })
}

// Единая проводка WS-событий в кэш. Вызывается один раз в корне приложения.
export function useRealtime(): void {
  const qc = useQueryClient()
  const { user } = useAuth()
  const { data: rooms } = useRooms()
  const markTyping = useUiStore((s) => s.markTyping)
  const setOnline = useUiStore((s) => s.setOnline)
  const setDmPeer = useUiStore((s) => s.setDmPeer)
  const usersMap = useUsersMap()
  const openNotification = useOpenNotification()
  const notificationIntake = useNotificationIntake()
  const adminUsers = useAdminUsersMap(notificationIntake != null)
  const adminUsersRef = useRef(adminUsers)
  adminUsersRef.current = adminUsers
  const meRef = useRef(user?.id ?? -1)
  meRef.current = user?.id ?? -1
  // Админ не выполняет задачи — ему не шлём тост-уведомления по задачам.
  const isAdminRef = useRef(user?.role === 'admin')
  isAdminRef.current = user?.role === 'admin'
  // Читаем актуальные значения из листенера, не пересоздавая подписку на каждый рендер.
  const usersRef = useRef(usersMap)
  usersRef.current = usersMap
  const openRef = useRef(openNotification)
  openRef.current = openNotification
  const subscribed = useRef<Set<number>>(new Set())

  // Подписка на все комнаты + заполняем dmPeers из peer_id, который отдаёт API.
  useEffect(() => {
    if (!rooms) return
    for (const r of rooms) {
      if (!subscribed.current.has(r.id)) {
        subscribed.current.add(r.id)
        wsClient.subscribe(r.id)
      }
      if (r.type === 'dm' && r.peer_id != null) {
        setDmPeer(r.id, r.peer_id)
      }
    }
  }, [rooms, setDmPeer])

  // Вкладку вернули из фона: пока она спала, мобильный браузер мог тихо оборвать
  // WS, а события — потеряться. Форсируем реконнект (переподписка + рефетч ленты
  // идут по onConnect ниже), чтобы догнать пропущенное и не «терять» сообщения.
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === 'visible') wsClient.reconnectNow()
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [])

  // При каждом реконнекте: сбрасываем локальный трекер и рефетчим комнаты.
  // wsClient сам переподпишет уже известные комнаты в ws.onopen;
  // рефетч нужен чтобы подписаться на комнаты созданные пока WS был оффлайн.
  useEffect(() => {
    return wsClient.onConnect(() => {
      subscribed.current.clear()
      void qc.invalidateQueries({ queryKey: roomsKey })
      void qc.invalidateQueries({ queryKey: notificationsKey })
      void qc.invalidateQueries({ queryKey: dashboardKey })
      // Догнать сообщения, пришедшие пока сокет был оборван: рефетчим ленту
      // открытой комнаты (остальные освежатся при открытии — они и так stale).
      const active = useUiStore.getState().activeRoomId
      void qc.invalidateQueries({ queryKey: ['unread-messages'] })
      void qc.invalidateQueries({ queryKey: ['thread'] })
      if (active != null) void qc.invalidateQueries({ queryKey: ['messages', active] })
    })
  }, [qc])

  // Снепшот онлайн-пользователей при загрузке, чтобы индикаторы не были пустыми.
  useEffect(() => {
    if (!user) return
    http.get<number[]>('/api/users/presence').then((online) => {
      for (const id of online) setOnline(id, true)
    }).catch(() => {})
  }, [user, setOnline])

  useEffect(() => {
    const shownNotifications = new Map<number, number>()
    return wsClient.on((e: WsEvent) => {
      const me = meRef.current
      switch (e.type) {
        case 'message.new': {
          const msg = e.message
          if (msg.thread_root_id === null) {
            // Пропускаем WS-эхо, если это своё сообщение, а в очереди ещё живёт его
            // оптимистичный двойник (temp-id ≠ реальный → дедуп по id не сработает,
            // и на миг виден дубль: серое «отправляется…» + рядом уже не-серое, потом
            // схлопываются). Его вставит путь отправки (resolveOptimistic). На чужом
            // сообщении и на другом устройстве (очереди нет) — добавляем как обычно.
            if (!(msg.sender_id === me && outboxHasPending(msg.room_id))) {
              appendMessage(qc, msg.room_id, msg)
            }
          } else {
            // Ответ в тред: обновить счётчик на корне и открытый тред.
            bumpReplyCount(qc, msg.room_id, msg.thread_root_id, msg.created_at)
            qc.invalidateQueries({ queryKey: threadKey(msg.room_id, msg.thread_root_id) })
          }
          bumpRoom(qc, msg.room_id)
          if (msg.sender_id !== me) {
            incUnread(qc, msg.room_id)
            qc.setQueryData<UnreadMessage[]>(unreadKey(msg.room_id), old =>
              old && !old.some(item => item.id === msg.id)
                ? [...old, { id: msg.id, thread_root_id: msg.thread_root_id }]
                : old)
            void qc.invalidateQueries({ queryKey: unreadKey(msg.room_id) })
          }
          // Дашборд показывает превью последнего поста новостного канала —
          // обновляем только на нём, не на каждом сообщении в приложении.
          if (rooms?.find((r) => r.id === msg.room_id)?.is_news) {
            qc.invalidateQueries({ queryKey: dashboardKey })
          }
          break
        }
        case 'message.edited':
          replaceMessage(qc, e.message.room_id, e.message)
          break
        case 'message.deleted':
          removeMessage(qc, e.room_id, e.message_id)
          void qc.invalidateQueries({ queryKey: unreadKey(e.room_id) })
          void qc.invalidateQueries({ queryKey: ['thread', e.room_id] })
          void qc.invalidateQueries({ queryKey: roomsKey })
          break
        case 'read':
          if (e.user_id === me) {
            void qc.invalidateQueries({ queryKey: unreadKey(e.room_id) })
            void qc.invalidateQueries({ queryKey: roomsKey })
          }
          break
        case 'attachment.updated':
          // Серверный транскод видео готов/провалился — меняем вложение по asset_id
          // в ленте. Тред-ветки держат вложения в своём запросе — обновляем и его
          // (сообщение может быть ответом в треде).
          updateAttachment(qc, e.room_id, e.message_id, e.attachment)
          qc.invalidateQueries({ queryKey: ['thread', e.room_id] })
          break
        case 'pin.added':
        case 'pin.removed':
          qc.invalidateQueries({ queryKey: pinsKey(e.room_id) })
          break
        case 'reaction.added':
        case 'reaction.removed':
          // Патчим ленту (реакция на топ-уровневое сообщение); реакция на ответ в
          // треде живёт в другом кэше (threadKey) — рефетчим его целиком, как и
          // attachment.updated (message_id сам по себе не говорит, чей это тред).
          applyReaction(qc, e.room_id, e.message_id, e.count, e.user_id, me, e.type === 'reaction.added')
          qc.invalidateQueries({ queryKey: ['thread', e.room_id] })
          break
        case 'typing':
          if (e.user_id !== me) markTyping(e.room_id, e.user_id)
          break
        case 'presence':
          setOnline(e.user_id, e.status === 'online')
          break
        case 'journal.structure_changed':
          // Задание дневника поменялось у админа в другой вкладке (ARG-127) — без
          // этого composer/виджет здесь работали бы по устаревшей структуре до
          // фокуса/реконнекта. Событие глобальное (как presence), без payload'а.
          qc.invalidateQueries({ queryKey: journalStructureKey })
          break
        case 'notification.new': {
          const n = e.notification
          // Статус и фильтр выбранной экспедиции вычисляет сервер.
          void qc.invalidateQueries({ queryKey: notificationsKey })
          void qc.invalidateQueries({ queryKey: dashboardKey })
          const { activeRoomId, adminCurrentIntakeId } = useUiStore.getState()
          const scope = isAdminRef.current ? adminCurrentIntakeId : null
          const room = qc.getQueryData<RoomOut[]>(roomsKey)?.find((r) => r.id === n.room_id)
          const inScope = n.room_id == null || (isAdminRef.current && scope == null) ||
            (room != null && isRoomInIntake(room, scope, me, adminUsersRef.current))
          if (inScope && (n.room_id == null || n.room_id !== activeRoomId)) {
            if ((shownNotifications.get(n.id) ?? 0) >= n.group_count) break
            shownNotifications.delete(n.id)
            shownNotifications.set(n.id, n.group_count)
            if (shownNotifications.size > 200) {
              const oldest = shownNotifications.keys().next().value
              if (oldest != null) shownNotifications.delete(oldest)
            }
            notify({
              notificationId: n.id,
              title: n.actor_name ?? n.title ?? 'Уведомление',
              text: n.kind === 'news'
                ? newsNotificationLabel(n)
                : n.preview ?? NOTIF_FALLBACK[n.kind],
              avatarName: n.actor_name ?? undefined,
              avatarUrl: n.actor_id != null ? usersRef.current.get(n.actor_id)?.avatar_url ?? null : null,
              onClick: () => openRef.current(n),
            })
          }
          break
        }
        case 'notification.read':
        case 'notification.removed':
          void qc.invalidateQueries({ queryKey: notificationsKey })
          void qc.invalidateQueries({ queryKey: dashboardKey })
          break
        case 'room.created':
          // Комнату завёл сервер (узел потока) — подтянуть её в список чатов.
          qc.invalidateQueries({ queryKey: roomsKey })
          break
        case 'room.renamed':
          // Владелец/админ переименовал группу (ARG-162) — патчим имя в кэше
          // списка комнат, шапка и список чата обновляются сразу без рефетча.
          patchRooms(qc, (rs) =>
            rs.map((r) => (r.id === e.room_id ? { ...r, name: e.name } : r)),
          )
          qc.invalidateQueries({ queryKey: ['room', e.room_id] })
          break
        case 'room.closed': {
          // Подгруппа потока утвердила фразу — сервер снял членство. Убираем комнату
          // из списка сразу: доступа к ней больше нет, запрос отдал бы 403.
          const closed = qc
            .getQueryData<RoomOut[]>(roomsKey)
            ?.find((r) => r.id === e.room_id)
          patchRooms(qc, (rs) => rs.filter((r) => r.id !== e.room_id))
          qc.invalidateQueries({ queryKey: roomsKey })
          if (closed) notify({ title: closed.name ?? 'Чат', text: 'Этап пройден — чат подгруппы закрыт' })
          break
        }
        case 'task.created':
          qc.invalidateQueries({ queryKey: tasksKey })
          qc.invalidateQueries({ queryKey: dashboardKey })
          if (!isAdminRef.current) notify({ title: 'Задачи', text: 'Новая задача' })
          break
        case 'task.updated':
          qc.invalidateQueries({ queryKey: tasksKey })
          qc.invalidateQueries({ queryKey: taskKey(e.task_id) })
          qc.invalidateQueries({ queryKey: ['dynamics'] })
          qc.invalidateQueries({ queryKey: dashboardKey })
          break
        case 'submission.new':
          qc.invalidateQueries({ queryKey: argonautsKey })
          qc.invalidateQueries({ queryKey: ['admin', 'tasks'] })
          // Новая сдача (для админа/автора общей задачи) — обновить треки и списки.
          qc.invalidateQueries({ queryKey: taskSubmissionsKey(e.task_id) })
          qc.invalidateQueries({ queryKey: taskKey(e.task_id) })
          qc.invalidateQueries({ queryKey: tasksKey })
          qc.invalidateQueries({ queryKey: ['dynamics'] })
          qc.invalidateQueries({ queryKey: dashboardKey })
          break
        case 'submission.status': {
          qc.invalidateQueries({ queryKey: argonautsKey })
          // Ревью прошло: статус назначения изменился (принято/возвращено) — на
          // Круге Экспедиции это может раскрыть замок стихии (см. app/api/expedition.py).
          qc.invalidateQueries({ queryKey: taskSubmissionsKey(e.task_id) })
          qc.invalidateQueries({ queryKey: taskKey(e.task_id) })
          qc.invalidateQueries({ queryKey: tasksKey })
          qc.invalidateQueries({ queryKey: dashboardKey })
          if (!isAdminRef.current) {
            if (e.status === 'accepted') notify({ title: 'Задачи', text: 'Задача принята' })
            else if (e.status === 'returned') notify({ title: 'Задачи', text: 'Задача возвращена на доработку' })
          }
          break
        }
        case 'task.comment.new':
          qc.invalidateQueries({ queryKey: submissionCommentsKey(e.submission_id) })
          qc.invalidateQueries({ queryKey: taskSubmissionsKey(e.task_id) })
          break
        default:
          // pin.added/removed, read, subscribed/unsubscribed, error, pong — фазы 3+
          break
      }
    })
  }, [qc, markTyping, setOnline])
}
