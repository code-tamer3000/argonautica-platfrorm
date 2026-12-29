import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
} from '@tanstack/react-query'
import { http } from '../lib/apiClient'
import { beginRoomOpen, noteRoomHistoryLoaded } from '../lib/metrics'
import type { JournalAnchorOut, JournalSection, MessageOut, RefKind } from '../lib/types'
import { roomsKey } from './rooms'
import { appendMessage } from './cache'

export const messagesKey = (roomId: number) => ['messages', roomId] as const
export type MessagesData = InfiniteData<MessageOut[], number>

const PAGE = 40
export const MAX_MESSAGE_REFS = 6

// Лента: бэкенд отдаёт верхний уровень, newest-first. Курсор `before` = id для старых.
export function useMessages(roomId: number) {
  return useInfiniteQuery({
    queryKey: messagesKey(roomId),
    queryFn: async ({ pageParam }) => {
      const q = new URLSearchParams({ limit: String(PAGE) })
      if (pageParam) q.set('before', String(pageParam))
      const path = `/api/rooms/${roomId}/messages?${q.toString()}`
      // Первая страница = сценарий «открытие комнаты» (RUM): запрос → первый байт →
      // отрисовка (её закрывает ChatPane). Подгрузка старых страниц не в счёт.
      if (!pageParam) beginRoomOpen(roomId)
      const data = await http.get<MessageOut[]>(path)
      if (!pageParam) noteRoomHistoryLoaded(roomId, path)
      return data
    },
    initialPageParam: 0,
    getNextPageParam: (lastPage) =>
      lastPage.length === PAGE ? lastPage[lastPage.length - 1].id : undefined,
  })
}

export interface SendBody {
  content?: string
  sticker_id?: number
  attachment_ids?: number[]
  // Плейлист-вложение (docs/FILES.md «Плейлист») — уже созданный через
  // POST /api/media/playlists, ортогонален attachment_ids.
  playlist_id?: number
  reply_to_message_id?: number
  // Ответ ЦИТАТОЙ (Telegram-style) — ортогонально reply_to_message_id (id корня
  // треда). См. lib/types.ts QuotedMessageOut / docs/MESSAGES.md «Quotes».
  quoted_message_id?: number
  // Упорядоченный список ссылок, полностью заменяет список при отправке.
  refs?: { kind: RefKind; id: number }[]
  // Идемпотентность повторной отправки через outbox (см. lib/outbox.ts): один и тот
  // же UUID на всех попытках одного OutboxItem, включая ручной retry() — сервер
  // дедуплицирует по (sender_id, room_id, client_id) и не создаёт вторую строку,
  // если первый ответ был потерян, но сообщение уже дошло (docs/MESSAGES.md «Send»).
  client_id?: string
}

export function useSendMessage(roomId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: SendBody) => http.post<MessageOut>(`/api/rooms/${roomId}/messages`, body),
    // WS тоже доставит message.new (своё) — appendMessage дедуплицирует по id.
    onSuccess: (msg) => {
      if (msg.thread_root_id === null) appendMessage(qc, roomId, msg)
    },
  })
}

// content/attachment_ids независимы (см. backend EditMessageRequest): передаём
// только то, что реально меняется — composer всегда шлёт оба поля явно (полное
// новое состояние), но хук сам по себе допускает частичную правку.
export interface EditBody {
  content?: string | null
  attachment_ids?: number[]
  refs?: { kind: RefKind; id: number }[]
}

export function useEditMessage(roomId: number) {
  return useMutation({
    mutationFn: ({ id, ...body }: EditBody & { id: number }) =>
      http.patch<MessageOut>(`/api/rooms/${roomId}/messages/${id}`, body),
  })
}

export function useDeleteMessage(roomId: number) {
  return useMutation({
    mutationFn: (id: number) => http.del<null>(`/api/rooms/${roomId}/messages/${id}`),
  })
}

// Переслать сообщение в любую доступную для записи комнату. sourceRoomId — комната-
// источник (в URL), targetRoomId — куда уходит копия. Пост придёт подписчикам целевой
// комнаты по WS message.new — локальный кэш не трогаем. Не-хук: вызывается из submit
// композера.
export const forwardMessage = (
  sourceRoomId: number, id: number, targetRoomId: number
): Promise<MessageOut> =>
  http.post<MessageOut>(
    `/api/rooms/${sourceRoomId}/messages/${id}/repost?target_room_id=${targetRoomId}`,
    {},
  )

// Раздел дневника, «заряженный» в композер: минимум полей buildJournalContent.
// Полный список разделов приходит из активного задания (см. api/journal.ts).
export type JournalSectionMeta = Pick<
  JournalSection,
  'key' | 'emoji' | 'label' | 'heading' | 'input_type'
>

// Собирает content журнальной записи из раздела активного задания: невидимый
// маркер раздела (по нему сервер засчитывает раздел дня, см. backend
// `_journal_category`) + markdown-заголовок + необязательное тело. Тело может быть
// пустым, если запись несёт вложение/голос/стикер.
export function buildJournalContent(section: JournalSectionMeta, text: string): string {
  const value = text.trim()
  const marker = `<!--journal:${section.key}-->`
  if (section.input_type === 'title') {
    // Однострочный ввод сам становится заголовком (как прежний «фильм дня»);
    // без него — подпись раздела как нейтральный дефолт.
    return `${marker}\n\n## ${section.emoji} ${value || section.label}`
  }
  const body = value ? `\n\n${value}` : ''
  return `${marker}\n\n${section.heading}${body}`
}

// Карта {дата: [ключи разделов]} за месяц. День закрыт, когда есть все разделы
// задания, активного в этот день (см. backend get_journal_days).
export type JournalDays = Record<string, string[]>

export function useJournalDays(roomId: number, year: number, month: number, enabled = true) {
  return useQuery({
    queryKey: ['journal-days', roomId, year, month],
    queryFn: () =>
      http.get<JournalDays>(`/api/rooms/${roomId}/journal-days?year=${year}&month=${month}`),
    enabled,
  })
}

// Ближайшая к дате запись дневника — переход из плитки календаря в профиле
// к сообщению в ленте (сначала запись в эту дату, иначе ближайшая предыдущая,
// иначе ближайшая следующая; см. backend get_journal_anchor). Дёргается по клику,
// не как хук — незачем держать это в кэше react-query.
export function fetchJournalAnchor(roomId: number, dateStr: string) {
  return http.get<JournalAnchorOut>(`/api/rooms/${roomId}/journal-anchor?date=${dateStr}`)
}

export interface UnreadMessage {
  id: number
  thread_root_id: number | null
}

export const unreadKey = (roomId: number) => ['unread-messages', roomId] as const

export function useUnreadMessages(roomId: number) {
  return useQuery({
    queryKey: unreadKey(roomId),
    queryFn: () => http.get<UnreadMessage[]>(`/api/rooms/${roomId}/unread`),
  })
}

export function useReadVisible(roomId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (ids: number[]) =>
      http.post<null>(`/api/rooms/${roomId}/read-visible`, { ids }),
    retry: 2,
    onSuccess: async (_, ids) => {
      await qc.cancelQueries({ queryKey: unreadKey(roomId) })
      const seen = new Set(ids)
      qc.setQueryData<UnreadMessage[]>(unreadKey(roomId), old => old?.filter(m => !seen.has(m.id)))
      void qc.invalidateQueries({ queryKey: unreadKey(roomId) })
      void qc.invalidateQueries({ queryKey: roomsKey })
    },
  })
}
