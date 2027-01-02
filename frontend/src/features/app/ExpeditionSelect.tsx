import { useQueryClient } from '@tanstack/react-query'
import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import {
  api, ApiError, EXPEDITION_CONTEXT_CHANGED, http, isNetworkError, setExpeditionRevision,
} from '../../lib/apiClient'
import { compactIntakeLabel, intakeLabel, intakeTitle } from '../../lib/intakes'
import { persistQueryCache, restoreQueryCache } from '../../lib/queryPersist'
import { toast } from '../../stores/toast'
import { useUiStore } from '../../stores/ui'
import { useAuth } from '../auth/AuthContext'
import styles from './appshell.module.css'

interface ParticipationList {
  available_participations: Array<{
    id: number
    name: string | null
    starts_on: string
    ends_on: string
  }>
  participation: {
    revision: string
    capabilities: {
      expedition_id: number | null
      can_administer: boolean
      can_review_cabin: boolean
      is_participant: boolean
      is_navigator: boolean
    }
  }
  legacy_revision: string | null
  communications?: { can_create_groups: boolean; graduated_at: string | null } | null
}

type ParticipationState =
  | { status: 'loading' }
  | { status: 'error' }
  | { status: 'ready'; data: ParticipationList; offline: boolean }

interface SelectorContext {
  state: ParticipationState
  busy: boolean
  change: (expeditionId: number) => Promise<void>
  retry: () => void
}

const Selection = createContext<SelectorContext | null>(null)
const listPath = '/api/auth/participations'

export function useParticipation() {
  const context = useContext(Selection)
  if (!context) throw new Error('Participation gate is missing')
  return context
}

export function useChatUser() {
  const { user } = useAuth()
  const { state } = useParticipation()
  const data = state.status === 'ready' ? state.data : null
  return useMemo(() => {
    const communications = data?.communications
    if (!user || !data || !communications) return user
    const capabilities = data.participation.capabilities
    const expedition = data.available_participations.find((e) => e.id === capabilities.expedition_id)
    return {
      ...user,
      role: capabilities.can_administer ? 'admin' as const : 'participant' as const,
      intake_id: capabilities.expedition_id,
      intake_starts_on: expedition?.starts_on ?? null,
      is_navigator: capabilities.is_navigator,
      can_create_groups: communications.can_create_groups,
      graduated_at: communications.graduated_at,
    }
  }, [data, user])
}

function leaveOpenObject() {
  const section = window.location.pathname.split('/')[1]
  const target = ['chats', 'diaries', 'tasks', 'kb', 'torch', 'argonauts', 'admin'].includes(section)
    ? '/' + section
    : window.location.pathname === '/profile' ? '/profile' : '/'
  window.location.replace(target)
}

export function ExpeditionGate({ accountId, children }: { accountId: number; children: ReactNode }) {
  const qc = useQueryClient()
  const [state, setState] = useState<ParticipationState>({ status: 'loading' })
  const [busy, setBusy] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const switching = useRef(false)
  const cacheKey = `participation.v3.${accountId}`
  const switchKey = `participation.switched.${accountId}`

  function reloadContext() {
    setState({ status: 'loading' })
    try {
      sessionStorage.removeItem(cacheKey)
    } catch {
      // The next load can still fetch the current context from the server.
    }
    leaveOpenObject()
  }

  useEffect(() => {
    let active = true
    let rechecking = false
    let switchedFrom: string | null = null
    let current: ParticipationList | undefined
    let stopPersisting: (() => void) | undefined

    function remember(data: ParticipationList) {
      try {
        sessionStorage.setItem(cacheKey, JSON.stringify(data))
      } catch {
        // Storage can be disabled. The live context remains available.
      }
    }

    async function load() {
      let data: ParticipationList
      let offline = false
      try {
        data = await http.get<ParticipationList>(listPath)
      } catch (error) {
        if (!isNetworkError(error)) throw error
        const cached = sessionStorage.getItem(cacheKey)
        if (!cached) throw error
        data = JSON.parse(cached) as ParticipationList
        offline = true
      }
      if (!active) return
      if (data.participation.revision === switchedFrom) {
        reloadContext()
        return
      }
      current = data
      if (!offline) remember(data)
      const id = data.participation.capabilities.expedition_id
      const scope = [cacheKey, id ?? 'none', data.participation.revision, data.legacy_revision].join('.')
      setExpeditionRevision(data.legacy_revision, data.participation.revision)
      useUiStore.getState().setAdminCurrentIntakeId(data.legacy_revision ? id : null)
      qc.clear()
      await restoreQueryCache(qc, scope, () => active).catch(() => {})
      if (!active) return
      stopPersisting = persistQueryCache(qc, scope)
      setState({ status: 'ready', data, offline })
    }

    async function recheck() {
      if (!current || rechecking || switching.current) return
      rechecking = true
      try {
        const data = await http.get<ParticipationList>(listPath)
        if (!active || switching.current) return
        if (
          data.participation.revision !== current.participation.revision ||
          data.legacy_revision !== current.legacy_revision
        ) {
          reloadContext()
          return
        }
        current = data
        remember(data)
        setState({ status: 'ready', data, offline: false })
      } catch (error) {
        if (!active || switching.current) return
        if (isNetworkError(error)) {
          setState({ status: 'ready', data: current, offline: true })
        } else {
          setState({ status: 'error' })
        }
      } finally {
        rechecking = false
      }
    }

    function onSwitch(event: StorageEvent) {
      if (event.key !== switchKey || !event.newValue) return
      switchedFrom = event.newValue
      if (switchedFrom === current?.participation.revision) reloadContext()
    }

    void load().catch(() => { if (active) setState({ status: 'error' }) })
    window.addEventListener('focus', recheck)
    window.addEventListener('online', recheck)
    window.addEventListener('storage', onSwitch)
    window.addEventListener(EXPEDITION_CONTEXT_CHANGED, reloadContext)
    return () => {
      active = false
      stopPersisting?.()
      qc.clear()
      setExpeditionRevision(null)
      useUiStore.getState().setAdminCurrentIntakeId(null)
      window.removeEventListener('focus', recheck)
      window.removeEventListener('online', recheck)
      window.removeEventListener('storage', onSwitch)
      window.removeEventListener(EXPEDITION_CONTEXT_CHANGED, reloadContext)
    }
  }, [attempt, cacheKey, qc, switchKey])

  async function change(expeditionId: number) {
    if (state.status !== 'ready' || state.offline || switching.current) return
    const { revision, capabilities } = state.data.participation
    if (expeditionId === capabilities.expedition_id) return
    switching.current = true
    setBusy(true)
    try {
      await api('/api/auth/participation', {
        method: 'PUT',
        headers: { 'X-Expedition-Revision': revision },
        body: JSON.stringify({ expedition_id: expeditionId }),
      })
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        reloadContext()
        return
      }
      toast(
        error instanceof ApiError && error.status === 403
          ? 'Эта экспедиция больше недоступна'
          : 'Не удалось переключить экспедицию',
        'error',
      )
      switching.current = false
      setBusy(false)
      if (error instanceof ApiError && error.status === 403) {
        setState({ status: 'loading' })
        setAttempt((value) => value + 1)
      }
      return
    }
    try {
      localStorage.setItem(switchKey, revision)
    } catch {
      // Other tabs also recheck when they regain focus.
    }
    reloadContext()
  }

  return (
    <Selection.Provider value={{
      state, busy, change,
      retry: () => {
        setState({ status: 'loading' })
        setAttempt((value) => value + 1)
      },
    }}>
      {children}
    </Selection.Provider>
  )
}

export function ExpeditionSelect({ id, className, header }: {
  id?: string
  className?: string
  header?: boolean
}) {
  const { state, busy, change } = useParticipation()
  const data = state.status === 'ready' ? state.data : undefined
  const selected = data?.participation.capabilities.expedition_id
  const intakes = data?.available_participations ?? []
  const current = intakes.find((intake) => intake.id === selected)
  const label = busy ? 'Переключение…'
    : state.status === 'loading' ? 'Загрузка экспедиций…'
    : state.status === 'error' ? 'Экспедиции недоступны'
    : current ? intakeTitle(current)
    : intakes.length > 0 ? 'Выберите экспедицию' : 'Нет доступных экспедиций'
  const disabled = state.status !== 'ready' || state.offline || busy || intakes.length === 0

  return <>
    {header && (
      <span className={styles.currentExpedition} role="status">
        {label}{disabled ? '' : ' ▾'}
      </span>
    )}
    <select
      id={id} aria-label="Текущая экспедиция" className={header ? styles.headerSelect : className}
      disabled={disabled} value={current?.id ?? ''}
      onChange={(event) => void change(Number(event.target.value))}
    >
      {!current && <option value="" disabled>{label}</option>}
      {intakes.map((intake) => (
        <option key={intake.id} value={intake.id}>
          {header ? compactIntakeLabel(intake) : intakeLabel(intake)}
        </option>
      ))}
    </select>
  </>
}
