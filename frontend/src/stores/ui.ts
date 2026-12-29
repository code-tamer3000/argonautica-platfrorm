// Эфемерное UI-состояние: активная комната, «печатает», presence.
import { create } from 'zustand'
import type { MessageOut } from '../lib/types'

// Раздел дневника, «заряженный» в композер личного канала: следующая отправка
// (текст/вложение/голос/стикер) публикуется как запись этого раздела. `category` —
// ключ раздела активного задания; roomId — чтобы не переносить выбор между комнатами
// (композер сверяет со своим roomId).
export interface PendingJournal {
  roomId: number
  category: string
}

// Пересылка, «зажатая» в композере: держим исходную комнату, само сообщение и
// комнату-цель, пока пользователь в целевом чате дописывает к пересылке комментарий.
// targetRoomId нужен, чтобы композер держал пересылку ТОЛЬКО в выбранной комнате
// (пересылать можно в любую доступную для записи комнату, не только в новости).
export interface PendingForward {
  sourceRoomId: number
  targetRoomId: number
  message: MessageOut
}

// Цитата, «зажатая» в композере (Telegram-style «ответить»): держим roomId, чтобы
// композер другой комнаты (переключились чатом) не подхватил чужую цитату — тот же
// приём, что targetRoomId у PendingForward. Стор, а не локальный useState ChatPane:
// цитировать можно и из InlineThread (свой useMessageMenu), не только из основной
// ленты — общий держатель нужен обоим местам.
export interface PendingQuote {
  roomId: number
  message: MessageOut
}

// Сообщение, «зажатое» в композере для правки (взамен прежнего инлайн-редактора в
// ленте): текст и вложения подставляются в поле композера, отправка уходит через
// PATCH, а не POST (см. Composer submit). roomId — тот же приём, что у PendingQuote/
// PendingForward: композер другой комнаты не подхватывает чужую правку.
export interface PendingEdit {
  roomId: number
  message: MessageOut
}

interface UiState {
  activeRoomId: number | null
  setActiveRoom: (id: number | null) => void

  // Пересылка, ожидающая отправки (см. PendingForward).
  pendingForward: PendingForward | null
  setPendingForward: (f: PendingForward | null) => void

  // Цитата, ожидающая отправки (см. PendingQuote).
  pendingQuote: PendingQuote | null
  setPendingQuote: (q: PendingQuote | null) => void

  // Вопрос комнаты (`rooms.prompt_text`, ARG-171), «прицепленный» к родному композеру:
  // следующее сообщение уйдёт с заголовком-вопросом; крестик в композере снимает.
  pendingPrompt: { roomId: number; text: string } | null
  setPendingPrompt: (p: { roomId: number; text: string } | null) => void

  // Правка, ожидающая сохранения (см. PendingEdit).
  pendingEdit: PendingEdit | null
  setPendingEdit: (e: PendingEdit | null) => void

  // Черновик, «заряженный» в композер комнаты (напр. шапка ответа админа на
  // обращение из техподдержки). Композер той же комнаты подставляет text один раз
  // и сбрасывает — дальше админ дописывает и отправляет сам.
  pendingDraft: { roomId: number; text: string } | null
  setPendingDraft: (v: { roomId: number; text: string } | null) => void

  // Категория дневника, «заряженная» в композер (см. PendingJournal).
  pendingJournal: PendingJournal | null
  setPendingJournal: (j: PendingJournal | null) => void

  // «Свободная запись» в личном дневнике: roomId канала, где пользователь выбрал
  // писать без формата. В личном дневнике композер скрыт, пока не выбран режим —
  // либо раздел задания (pendingJournal), либо свободная запись (этот флаг).
  journalFreeEntry: number | null
  setJournalFreeEntry: (roomId: number | null) => void

  // roomId -> userIds, печатающие прямо сейчас (с авто-истечением)
  typing: Record<number, number[]>
  // userId онлайн
  online: number[]

  // Пир личного чата (API не отдаёт состав dm — выводим из сообщений/создания).
  dmPeers: Record<number, number>
  setDmPeer: (roomId: number, userId: number) => void

  markTyping: (roomId: number, userId: number) => void
  setOnline: (userId: number, on: boolean) => void

  // «Текущий поток» админа (ARG-104): общий контекст для разделов Задачи/КБ/Чаты
  // в админке — задаёт поток по умолчанию в списках.
  // null = «все потоки» (фильтр выключен). Загружается из контекста сессии.
  adminCurrentIntakeId: number | null
  setAdminCurrentIntakeId: (id: number | null) => void
}

const timers: Record<string, ReturnType<typeof setTimeout>> = {}

export const useUiStore = create<UiState>((set) => ({
  activeRoomId: null,
  setActiveRoom: (id) => set({ activeRoomId: id }),

  pendingForward: null,
  setPendingForward: (f) => set({ pendingForward: f }),

  pendingQuote: null,
  setPendingQuote: (q) => set({ pendingQuote: q }),

  pendingPrompt: null,
  setPendingPrompt: (p) => set({ pendingPrompt: p }),

  pendingEdit: null,
  setPendingEdit: (e) => set({ pendingEdit: e }),

  pendingDraft: null,
  setPendingDraft: (v) => set({ pendingDraft: v }),

  pendingJournal: null,
  setPendingJournal: (j) => set({ pendingJournal: j }),

  journalFreeEntry: null,
  setJournalFreeEntry: (roomId) => set({ journalFreeEntry: roomId }),

  typing: {},
  online: [],

  dmPeers: {},
  setDmPeer: (roomId, userId) =>
    set((s) => (s.dmPeers[roomId] === userId ? s : { dmPeers: { ...s.dmPeers, [roomId]: userId } })),

  markTyping: (roomId, userId) => {
    const key = `${roomId}:${userId}`
    if (timers[key]) clearTimeout(timers[key])
    set((s) => {
      const cur = s.typing[roomId] ?? []
      return cur.includes(userId)
        ? s
        : { typing: { ...s.typing, [roomId]: [...cur, userId] } }
    })
    timers[key] = setTimeout(() => {
      set((s) => ({
        typing: { ...s.typing, [roomId]: (s.typing[roomId] ?? []).filter((u) => u !== userId) },
      }))
    }, 4000)
  },

  setOnline: (userId, on) =>
    set((s) => ({
      online: on
        ? s.online.includes(userId)
          ? s.online
          : [...s.online, userId]
        : s.online.filter((u) => u !== userId),
    })),

  adminCurrentIntakeId: null,
  setAdminCurrentIntakeId: (id) => set({ adminCurrentIntakeId: id }),
}))
