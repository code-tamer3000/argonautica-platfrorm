import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useState, type ReactNode } from 'react'
import { useAdminIntakes } from '../../api/admin'
import { expeditionRevision, http, isNetworkError, setExpeditionRevision } from '../../lib/apiClient'
import { restoreQueryCache } from '../../lib/queryPersist'
import { useAuth } from '../auth/AuthContext'
import { compactIntakeLabel, intakeLabel, intakeTitle } from '../../lib/intakes'
import { toast } from '../../stores/toast'
import { useUiStore } from '../../stores/ui'
import styles from './appshell.module.css'

interface Context {
  intake_id: number | null
  revision: string
}

const path = '/api/admin/expedition-context'

function leaveOpenObject() {
  const section = window.location.pathname.split('/')[1]
  const target = ['chats', 'diaries', 'tasks', 'kb', 'torch', 'argonauts'].includes(section)
    ? '/' + section
    : section === 'admin' ? window.location.pathname : '/'
  window.location.replace(target)
}

export function ExpeditionGate({ children }: { children: ReactNode }) {
  const qc = useQueryClient()
  const { user } = useAuth()
  const userId = user?.id
  const [ready, setReady] = useState(false)
  const [error, setError] = useState(false)
  useEffect(() => {
    let active = true
    let revision: string | undefined
    const cacheKey = `expedition.context.${userId}`
    async function load() {
      try {
        const context = await http.get<Context>(path)
        if (active) sessionStorage.setItem(cacheKey, JSON.stringify(context))
        return context
      } catch (error) {
        const cached = sessionStorage.getItem(cacheKey)
        if (isNetworkError(error) && cached) return JSON.parse(cached) as Context
        throw error
      }
    }
    void load().then(async (context) => {
      if (!active) return
      revision = context.revision
      setExpeditionRevision(revision)
      qc.clear()
      await restoreQueryCache(qc, () => active).catch(() => {})
      if (!active) return
      useUiStore.getState().setAdminCurrentIntakeId(context.intake_id)
      setReady(true)
    }).catch(() => { if (active) setError(true) })
    function onSwitch(event: StorageEvent) {
      if (event.key === 'expedition.switched' && event.newValue === revision) leaveOpenObject()
    }
    window.addEventListener('storage', onSwitch)
    return () => {
      active = false
      qc.clear()
      setExpeditionRevision(null)
      useUiStore.getState().setAdminCurrentIntakeId(null)
      window.removeEventListener('storage', onSwitch)
    }
  }, [qc, userId])
  if (error) return <button onClick={() => window.location.reload()}>Не удалось загрузить экспедицию. Повторить</button>
  return ready ? children : <p role="status">Загрузка экспедиции…</p>
}

export function ExpeditionSelect({ id, className, header }: {
  id?: string
  className?: string
  header?: boolean
}) {
  const { data: intakes } = useAdminIntakes()
  const selected = useUiStore((s) => s.adminCurrentIntakeId)
  const [busy, setBusy] = useState(false)
  async function change(value: string) {
    setBusy(true)
    try {
      await http.put<Context>(path, { intake_id: value === 'all' ? null : Number(value) })
      try {
        if (expeditionRevision) localStorage.setItem('expedition.switched', expeditionRevision)
      } finally {
        leaveOpenObject()
      }
    } catch (error) {
      toast(error instanceof Error ? error.message : 'Не удалось переключить экспедицию', 'error')
      setBusy(false)
    }
  }
  const current = intakes?.find((i) => i.id === selected)
  return <>
    {header && <span className={styles.currentExpedition}>{current ? (current.name?.trim() || intakeTitle(current)) : selected === null ? 'Все экспедиции' : 'Загрузка…'} ▾</span>}
    <select id={id} aria-label="Текущая экспедиция" className={header ? styles.headerSelect : className}
      disabled={!intakes || busy} value={selected ?? 'all'} onChange={(e) => void change(e.target.value)}>
      <option value="all">Все экспедиции</option>
      {intakes?.map((intake) => <option key={intake.id} value={intake.id}>{header ? compactIntakeLabel(intake) : intakeLabel(intake)}</option>)}
    </select>
  </>
}
