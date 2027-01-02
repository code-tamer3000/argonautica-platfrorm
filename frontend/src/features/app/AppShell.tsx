import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ExpeditionGate, ExpeditionSelect, useParticipation } from './ExpeditionSelect'
import { Link, Navigate, NavLink, Route, Routes, useLocation } from 'react-router-dom'
import { useAuth } from '../auth/AuthContext'
import { useRooms } from '../../api/rooms'
import { GlobalPlayer } from '../../components/GlobalPlayer'
import { StarSpark } from '../../components/StarSpark'
import { Toasts } from '../../components/Toasts'
import { useRealtime } from '../../hooks/useRealtime'
import { useOutbox } from '../../hooks/useOutbox'
import { wsClient } from '../../lib/wsClient'
import { useUiStore } from '../../stores/ui'
import { ConnectionBanner } from './ConnectionBanner'
import { NotificationBell } from './NotificationBell'
import { GraduationPopup } from './GraduationPopup'
import { LimboPopup } from './LimboPopup'
import { WelcomePopup } from './WelcomePopup'
import { ProfileMenu } from './ProfileMenu'
import { RequireAccess, isRouteVisible, useAccessContext } from './RequireAccess'
import { findNewsRoom } from './newsRoom'
import { routes } from './routes'
import { useNavBadges } from './useNavBadges'
import styles from './appshell.module.css'

export function AppShell() {
  const { user } = useAuth()
  if (!user) return null
  return (
    <ExpeditionGate key={user.id} accountId={user.id}>
      <ParticipationShell />
    </ExpeditionGate>
  )
}

function Header({ notifications = false }: { notifications?: boolean }) {
  return (
    <header className={styles.topbar}>
      <span className={styles.brand}>
        <span className={styles.brandLine}>
          <img className={styles.brandMark} src="/media/monogram.png" alt="" aria-hidden />
          <span className={styles.wordmark}>Аргонавтика</span>
          <span className={styles.brandStar} aria-hidden><StarSpark size={16} variant="icon" /></span>
        </span>
        <ExpeditionSelect header />
      </span>
      <div className={styles.headerActions}>
        {notifications && <NotificationBell />}
        <ProfileMenu />
      </div>
    </header>
  )
}

function ParticipationShell() {
  const { user } = useAuth()
  const { state, busy, retry } = useParticipation()
  const capabilities = state.status === 'ready' ? state.data.participation.capabilities : undefined
  const expeditionId = capabilities?.expedition_id
  // The domain screens still use the legacy admin filter or the participant's
  // home intake. Mount them only when their scope matches the selected role.
  const canOpenSections = expeditionId != null && (user?.role === 'admin'
    ? capabilities?.can_administer && state.status === 'ready' && !!state.data.legacy_revision
    : capabilities?.is_participant && expeditionId === user?.intake_id)

  if (canOpenSections && !busy) return <Shell />
  if (expeditionId != null && state.status === 'ready' && state.data.communications && !busy) {
    return <Shell communicationsOnly />
  }

  return (
    <div className={`col ${styles.shell}`}>
      <Header />
      <ConnectionBanner />
      <main className={`center grow ${styles.content}`}>
        {state.status === 'error' && (
          <button type="button" onClick={retry}>Повторить загрузку экспедиций</button>
        )}
        {!busy && state.status === 'ready' && expeditionId != null && (
          <p>Разделы для этого участия пока недоступны.</p>
        )}
        <Toasts />
      </main>
    </div>
  )
}

function Shell({ communicationsOnly = false }: { communicationsOnly?: boolean }) {
  const location = useLocation()
  const badges = useNavBadges(communicationsOnly)
  const visibleRoutes = communicationsOnly
    ? routes.filter((route) => route.path === '/chats' || route.path === '/news')
    : routes
  const accessCtx = useAccessContext()

  // Для подсветки нава: /news резолвится в /chats/:id или /diaries/:id, и без
  // знания id новостной комнаты её адрес неотличим от обычной (см. routes.tsx).
  const { data: rooms } = useRooms()
  const currentIntakeId = useUiStore((s) => s.adminCurrentIntakeId)
  const newsRoomId = useMemo(
    () => findNewsRoom(rooms, accessCtx.isAdmin, currentIntakeId)?.id ?? null,
    [rooms, accessCtx.isAdmin, currentIntakeId],
  )

  // Реалтайм-соединение живёт, пока юзер залогинен (авто-реконнект внутри).
  useEffect(() => {
    wsClient.start()
    return () => wsClient.stop()
  }, [])

  // Проводка WS-событий в кэш (один раз в корне).
  useRealtime()

  // Outbox: отправка сообщений с переживанием офлайна/перезагрузки (один раз в корне).
  useOutbox()

  // «Живой» золотой индикатор: один общий элемент, который переезжает под
  // активную вкладку (а не отдельная подсветка на каждой ссылке). Меряем
  // геометрию активного пункта и позиционируем glider — CSS-transition даёт
  // эффект «пробегающей» золотой штучки между вкладками. Работает и для
  // вертикального сайднава (десктоп), и для горизонтального таб-бара (мобила):
  // берём offsetLeft/Top/Width/Height относительно nav (его offsetParent).
  const navRef = useRef<HTMLElement>(null)
  const [glider, setGlider] = useState<{ x: number; y: number; w: number; h: number } | null>(null)

  // Десктоп vs мобила решает поведение индикатора (см. ниже): на десктопе он не
  // «перебегает» между вкладками, а появляется прямо в целевом разделе; на мобиле
  // тонкая черта плавно скользит по низу таб-бара.
  const [isDesktop, setIsDesktop] = useState(
    () => typeof window !== 'undefined' && window.matchMedia('(min-width: 769px)').matches,
  )
  useEffect(() => {
    const mq = window.matchMedia('(min-width: 769px)')
    const onChange = () => setIsDesktop(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  useLayoutEffect(() => {
    const nav = navRef.current
    if (!nav) return
    const measure = () => {
      const active = nav.querySelector<HTMLElement>('[aria-current="page"]')
      if (!active) return setGlider(null)
      setGlider({ x: active.offsetLeft, y: active.offsetTop, w: active.offsetWidth, h: active.offsetHeight })
    }
    measure()
    // Пересчёт при смене ориентации/раскладки (десктоп↔мобила, ресайз).
    const ro = new ResizeObserver(measure)
    ro.observe(nav)
    return () => ro.disconnect()
  }, [location.pathname, accessCtx.isAdmin])

  // Мобильный таб-бар прокручивается горизонтально, когда вкладок больше, чем
  // влезает на экран — но по умолчанию это никак не видно и люди не догадываются
  // свайпать. Подсвечиваем «есть ещё» краевыми fade-градиентами: ставим на nav
  // data-scroll-start/end, когда с той стороны есть скрытый контент. Градиенты
  // рисует CSS (::before/::after), а лёгкое «покачивание» бара при первом показе
  // (см. navHint ниже) намекает на жест.
  useEffect(() => {
    const nav = navRef.current
    if (!nav) return
    const update = () => {
      const overflow = nav.scrollWidth - nav.clientWidth
      // 2px допуск на субпиксельные округления.
      const atStart = nav.scrollLeft <= 2
      const atEnd = nav.scrollLeft >= overflow - 2
      nav.dataset.scrollStart = String(overflow > 2 && !atStart)
      nav.dataset.scrollEnd = String(overflow > 2 && !atEnd)
    }
    update()

    // Одноразовый (за сессию) намёк-«покачивание», если бар реально
    // прокручивается. Только на мобиле — на десктопе сайднав вертикальный и
    // никогда не переполняется по X. Класс снимаем после проигрывания, чтобы не
    // блокировать transform клавиатуры (translateY при data-kb='open').
    if (
      !isDesktop &&
      nav.scrollWidth - nav.clientWidth > 2 &&
      !sessionStorage.getItem('navScrollHintShown')
    ) {
      sessionStorage.setItem('navScrollHintShown', '1')
      nav.classList.add(styles.navHint)
      const done = () => nav.classList.remove(styles.navHint)
      nav.addEventListener('animationend', done, { once: true })
    }

    nav.addEventListener('scroll', update, { passive: true })
    const ro = new ResizeObserver(update)
    ro.observe(nav)
    return () => {
      nav.removeEventListener('scroll', update)
      ro.disconnect()
    }
  }, [accessCtx.isAdmin, accessCtx.canCabin, isDesktop])

  return (
    <div className={`col ${styles.shell}`}>
      <Header notifications={!communicationsOnly} />
      <ConnectionBanner />
      <div className={styles.body}>
        <nav ref={navRef} className={styles.sidenav}>
          {glider && (
            <span
              // На десктопе key меняется на каждый переход → индикатор
              // перемонтируется и заново проигрывает анимацию «вылезания» в целевом
              // разделе (не едет через весь экран). На мобиле key постоянный →
              // элемент живёт и его черта плавно скользит по низу бара.
              key={isDesktop ? location.pathname : 'glider'}
              className={styles.navGlider}
              style={{ transform: `translate(${glider.x}px, ${glider.y}px)`, width: glider.w, height: glider.h }}
            />
          )}
          {visibleRoutes.filter((cfg) => !cfg.hidden && isRouteVisible(cfg.access, accessCtx)).map((cfg) => {
            const badgeValue = cfg.badgeKey ? badges[cfg.badgeKey] : 0
            const content = (
              <>
                <span className={styles.navIcon}><cfg.icon /></span>
                <span className={styles.navLabel}>{cfg.label}</span>
                {badgeValue > 0 && <span className={styles.navBadge}>{badgeValue > 99 ? '99+' : badgeValue}</span>}
              </>
            )
            if (cfg.isNavActive) {
              const active = cfg.isNavActive({ pathname: location.pathname, newsRoomId })
              return (
                <Link
                  key={cfg.path}
                  to={cfg.path}
                  className={active ? styles.navLinkActive : styles.navLink}
                  aria-current={active ? 'page' : undefined}
                >
                  {content}
                </Link>
              )
            }
            return (
              <NavLink
                key={cfg.path}
                to={cfg.path}
                end={cfg.end}
                className={({ isActive }) => isActive ? styles.navLinkActive : styles.navLink}
              >
                {content}
              </NavLink>
            )
          })}
        </nav>
        <main className={styles.content}>
          <Routes>
            {visibleRoutes.map((cfg) => (
              <Route key={cfg.path} element={<RequireAccess access={cfg.access} />}>
                {cfg.renderRoutes ? cfg.renderRoutes() : (
                  <>
                    {cfg.Component && <Route path={cfg.path} element={<cfg.Component />} />}
                    {cfg.children?.map((child) => (
                      <Route key={child.path} path={child.path} element={<child.Component />} />
                    ))}
                  </>
                )}
              </Route>
            ))}
            {communicationsOnly && <Route path="*" element={<Navigate to="/chats" replace />} />}
          </Routes>
        </main>
      </div>
      {!communicationsOnly && <>
        <WelcomePopup />
        <LimboPopup />
        <GraduationPopup />
      </>}
      <GlobalPlayer />
      <Toasts />
    </div>
  )
}
