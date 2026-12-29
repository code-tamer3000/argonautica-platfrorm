import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useMemo } from 'react'
import { http } from '../lib/apiClient'
import type { AdminExpeditionLockOut, AdminUserOut, Element, IntakeOut, StageIn, UserOut } from '../lib/types'
import { usersKey } from './users'

export const adminUsersKey = ['admin', 'users'] as const
export const adminIntakesKey = ['admin', 'intakes'] as const

export interface CreateUserBody {
  username: string
  display_name: string
  email?: string | null
  role?: 'participant' | 'admin'
  /** Набор обязателен: от его даты старта считается окно Динамики участника. */
  intake_id: number
}

export interface CreateUserResult {
  id: number
  username: string
  one_time_password: string
}

export interface PatchAdminUserBody {
  can_create_groups?: boolean
  can_access_cabin?: boolean
  can_view_cabin_entries?: boolean
  is_observer?: boolean
  is_navigator?: boolean
  diary_public?: boolean
  role?: 'participant' | 'admin'
  display_name?: string
  email?: string | null
  intake_id?: number
  /** Смена тарифа задним числом (напр. понижение до самого дешёвого, или
   * восстановление обратно). `null` — снять тариф вовсе. Живые проверки
   * (дневники/контакты/задачи/КБ по тарифу) пересчитываются на каждый запрос —
   * кроме уже сданных общих задач, те остаются видны владельцу и админам
   * независимо от тарифа. dm-членства сервер сам синхронизирует с новым
   * кругом в обе стороны (пропавший чат при понижении сам вернётся при
   * восстановлении тарифа). Групповые тариф-чаты — нет, убирать вручную. */
  plan_id?: number | null
}

/**
 * Список участников. `intakeId` фильтрует по набору на сервере; `undefined` — все
 * наборы сразу (режим «показать все» в админке). `enabled=false` — не стрелять
 * запросом вовсе (нужно для мест вне гарантированно-админского экрана, см.
 * `useAdminUsersMap`, где вызывающая сторона решает по роли текущего юзера).
 */
export function useAdminUsers(intakeId?: number, enabled = true) {
  return useQuery({
    queryKey: [...adminUsersKey, intakeId ?? 'all'] as const,
    queryFn: () =>
      http.get<AdminUserOut[]>(
        intakeId === undefined
          ? '/api/admin/users'
          : `/api/admin/users?intake_id=${intakeId}`,
      ),
    enabled,
  })
}

/**
 * Все участники (без фильтра по набору) в виде `id → участник`. Нужен там, где надо
 * показать имя уже назначенного человека, даже если его набор сейчас отфильтрован.
 * `enabled=false` для экранов, где вызывающий не гарантированно admin (эндпоинт
 * `/api/admin/users` иначе 403 для обычного участника).
 */
export function useAdminUsersMap(enabled = true): Map<number, AdminUserOut> {
  const { data } = useAdminUsers(undefined, enabled)
  return useMemo(() => {
    const m = new Map<number, AdminUserOut>()
    for (const u of data ?? []) m.set(u.id, u)
    return m
  }, [data])
}

/**
 * Наборы по убыванию starts_on. Для фильтров активный выбирается через
 * activePlatformIntake; первый в списке может быть будущим набором intake-бота.
 * `enabled=false` — не стрелять запросом там, где вызывающий не гарантированно
 * admin (эндпоинт иначе 403 для обычного участника), тот же приём, что в
 * `useAdminUsersMap`.
 */
export function useAdminIntakes(enabled = true) {
  return useQuery({
    queryKey: adminIntakesKey,
    queryFn: () => http.get<IntakeOut[]>('/api/admin/intakes'),
    enabled,
  })
}

export function useCreateIntake() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: { starts_on: string; ends_on: string; name?: string }) =>
      http.post<IntakeOut>('/api/admin/intakes', body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: adminIntakesKey })
    },
  })
}

/** Подвинуть дату закрытия набора (ARG-96). `starts_on` без API — см. ARG-89. */
export function useUpdateIntake() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ends_on }: { id: number; ends_on: string }) =>
      http.patch<IntakeOut>(`/api/admin/intakes/${id}`, { ends_on }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: adminIntakesKey })
    },
  })
}

/** «Факел» потока (ARG-169): тексты окна выпускника/заглушки и мост к БЗ другого потока.
 * Пустая строка/null — сброс на общее поведение. */
export function useUpdateIntakeTorch() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({
      id,
      ...body
    }: {
      id: number
      graduation_popup_text: string | null
      torch_stub_text: string | null
      torch_kb_intake_id: number | null
      torch_hidden: boolean
    }) => http.patch<IntakeOut>(`/api/admin/intakes/${id}/torch`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: adminIntakesKey })
    },
  })
}

// --- Круг Экспедиции: расписание этапов потока ------------------------------

export const intakeStagesKey = (intakeId: number) => ['admin', 'intakes', intakeId, 'stages'] as const

// Ответ бэкенда (schemas.expedition.StageOut) структурно совпадает с StageIn
// (kind/air_date/air_time/task_id) — отдельный тип на фронте не заводим.
/** Расписание этапов потока. Пустой список — не заведено (см. StagesUpdate). */
export function useIntakeStages(intakeId: number | null) {
  return useQuery({
    queryKey: intakeStagesKey(intakeId ?? -1),
    queryFn: () => http.get<StageIn[]>(`/api/admin/intakes/${intakeId}/stages`),
    enabled: intakeId != null,
  })
}

/** Заменяет расписание целиком — ровно шесть этапов, один раз каждой стихии. */
export function useSetIntakeStages() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ intakeId, stages }: { intakeId: number; stages: StageIn[] }) =>
      http.put<StageIn[]>(`/api/admin/intakes/${intakeId}/stages`, { stages }),
    onSuccess: (_data, { intakeId }) => {
      qc.invalidateQueries({ queryKey: intakeStagesKey(intakeId) })
    },
  })
}

export const adminExpeditionLocksKey = (element: Element, intakeId?: number) =>
  ['admin', 'expedition', 'locks', element, intakeId ?? 'all'] as const

/**
 * Кто уже ввёл гейт стихии `element` — просмотр для админского `LockDialog`.
 * `intakeId` фильтрует по набору, как `useAdminUsers`; `enabled=false` для мест,
 * где вызывающий не гарантированно admin.
 */
export function useAdminExpeditionLocks(element: Element, intakeId?: number, enabled = true) {
  return useQuery({
    queryKey: adminExpeditionLocksKey(element, intakeId),
    queryFn: () =>
      http.get<AdminExpeditionLockOut[]>(
        intakeId === undefined
          ? `/api/admin/expedition/locks/${element}`
          : `/api/admin/expedition/locks/${element}?intake_id=${intakeId}`,
      ),
    enabled,
  })
}

export function useCreateUser() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: CreateUserBody) =>
      http.post<CreateUserResult>('/api/admin/users', body),
    onSuccess: () => {
      // Новый участник обязан сразу появиться в своей группе, а счётчик набора — вырасти.
      qc.invalidateQueries({ queryKey: adminUsersKey })
      qc.invalidateQueries({ queryKey: adminIntakesKey })
      qc.invalidateQueries({ queryKey: usersKey })
    },
  })
}

export function usePatchAdminUser() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ...body }: { id: number } & PatchAdminUserBody) =>
      http.patch<UserOut>(`/api/admin/users/${id}`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: usersKey })
      qc.invalidateQueries({ queryKey: adminUsersKey })
      qc.invalidateQueries({ queryKey: adminIntakesKey })
    },
  })
}

/** Ручной вход в Междумирье (ARG-132) — из кнопки в AdminDynamics, не через
 * форму редактирования тарифа. Инвалидирует и обзор Динамики: там же живёт
 * кнопка и оттуда видно, что участник уже переведён. */
export function useSendToLimbo() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (userId: number) =>
      http.post<UserOut>(`/api/admin/users/${userId}/limbo`, {}),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: usersKey })
      qc.invalidateQueries({ queryKey: adminUsersKey })
      qc.invalidateQueries({ queryKey: ['dynamics', 'admin'] })
    },
  })
}

export function useDeleteUser() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (id: number) => http.del<void>(`/api/admin/users/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: adminUsersKey })
      qc.invalidateQueries({ queryKey: adminIntakesKey })
      qc.invalidateQueries({ queryKey: usersKey })
    },
  })
}
