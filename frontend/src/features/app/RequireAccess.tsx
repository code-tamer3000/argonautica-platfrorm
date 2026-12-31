import { Navigate, Outlet } from 'react-router-dom'
import { useAuth } from '../auth/AuthContext'
import { useParticipation } from './ExpeditionSelect'

/**
 * Единая точка входа для правил доступа к разделам приложения. Раньше было три
 * механизма для одного понятия «доступ» (тернарник в роуте, тернарник с Navigate,
 * ранний return в компоненте) — теперь одно правило из routes.tsx решает и что
 * рендерить на маршруте, и виден ли пункт в наве (см. isRouteVisible).
 */
export type Access =
  | { kind: 'public' }
  | { kind: 'requiresCabinGrant' }
  | { kind: 'adminOnly' }
  | { kind: 'rosterAccess' }
  | { kind: 'torchAccess' }

export interface AccessContext {
  canCabin: boolean
  isAdmin: boolean
  canRoster: boolean
  // Грот виден админам и выпускникам потоков, для которых он включён.
  canTorch: boolean
}

export function useAccessContext(): AccessContext {
  const { user } = useAuth()
  const { state } = useParticipation()
  const capabilities = state.status === 'ready' ? state.data.participation.capabilities : undefined
  const isAdmin = user?.role === 'admin' && !!capabilities?.can_administer
  return {
    canCabin: isAdmin || !!user?.can_access_cabin ||
      (!!user?.can_view_cabin_entries && !!capabilities?.can_review_cabin),
    isAdmin,
    canRoster: !user?.is_cheap_tariff,
    canTorch: isAdmin || (!!user?.graduated_at && !user.intake_torch_hidden),
  }
}

export function isRouteVisible(access: Access, ctx: AccessContext): boolean {
  switch (access.kind) {
    case 'public':
      return true
    case 'requiresCabinGrant':
      return ctx.canCabin
    case 'adminOnly':
      return ctx.isAdmin
    case 'rosterAccess':
      return ctx.canRoster
    case 'torchAccess':
      return ctx.canTorch
  }
}

export function RequireAccess({ access }: { access: Access }) {
  const ctx = useAccessContext()
  if (isRouteVisible(access, ctx)) return <Outlet />
  return <Navigate to="/" replace />
}
