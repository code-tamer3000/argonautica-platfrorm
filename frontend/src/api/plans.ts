import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, http } from '../lib/apiClient'
import type { PlanOut, PlanPublicOut } from '../lib/types'

export const adminPlansKey = ['admin', 'plans'] as const

/** Все тарифы (включая неактивные) — только админ. */
export function useAdminPlans(enabled = true) {
  return useQuery({
    queryKey: adminPlansKey,
    enabled,
    queryFn: () => http.get<PlanOut[]>('/api/admin/plans'),
  })
}

export interface PlanCreateBody {
  name: string
  price: number
  description?: string
  is_active?: boolean
  discipline_tracked?: boolean
}

export interface PlanUpdateBody {
  name?: string
  price?: number
  description?: string
  is_active?: boolean
  discipline_tracked?: boolean
}

export interface ExpeditionPlanScope {
  expeditionId: number
  revision: string
}

function planListKey(scope: ExpeditionPlanScope | null) {
  return scope
    ? ['admin', 'expedition-plans', scope.expeditionId, scope.revision] as const
    : adminPlansKey
}

function requestPlan<T>(
  scope: ExpeditionPlanScope | null,
  method: 'GET' | 'POST' | 'PATCH' | 'DELETE',
  body?: PlanCreateBody | PlanUpdateBody,
  planId?: number,
) {
  const path = scope
    ? `/api/admin/expeditions/${scope.expeditionId}/plans`
    : '/api/admin/plans'
  return api<T>(planId === undefined ? path : `${path}/${planId}`, {
    method,
    body: body === undefined ? undefined : JSON.stringify(body),
    headers: scope ? { 'X-Expedition-Revision': scope.revision } : undefined,
  })
}

export function useExpeditionPlans(scope: ExpeditionPlanScope | null) {
  return useQuery({
    queryKey: scope ? planListKey(scope) : ['admin', 'expedition-plans'],
    queryFn: () => requestPlan<PlanOut[] | null>(scope, 'GET'),
    enabled: scope !== null,
  })
}

export function useCreatePlan(scope: ExpeditionPlanScope | null) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: PlanCreateBody) => requestPlan<PlanOut>(scope, 'POST', body),
    onSuccess: () => qc.invalidateQueries({ queryKey: planListKey(scope) }),
  })
}

export function useUpdatePlan(scope: ExpeditionPlanScope | null) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ...body }: { id: number } & PlanUpdateBody) =>
      requestPlan<PlanOut>(scope, 'PATCH', body, id),
    onSuccess: () => qc.invalidateQueries({ queryKey: planListKey(scope) }),
  })
}

export function useDeletePlan(scope: ExpeditionPlanScope | null) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (id: number) => requestPlan<null>(scope, 'DELETE', undefined, id),
    onSuccess: () => qc.invalidateQueries({ queryKey: planListKey(scope) }),
  })
}

export const plansKey = ['plans'] as const

/** Все тарифы, включая отключённые в боте, отсортированы по цене (любой активный
 * пользователь, id+name без цены/описания) — группировка «Все дневники» по
 * тарифу владельца. Не фильтрует по is_active: участник, купивший тариф до его
 * деактивации, не должен терять подпись своей группы. */
export function usePlans() {
  return useQuery({
    queryKey: plansKey,
    queryFn: () => http.get<PlanPublicOut[]>('/api/plans'),
  })
}
