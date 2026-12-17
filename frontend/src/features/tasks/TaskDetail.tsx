import { useState, type KeyboardEvent } from 'react'
import { Link, useParams } from 'react-router-dom'
import { marked } from 'marked'
import DOMPurify from 'dompurify'
import { format } from 'date-fns'
import { ru } from 'date-fns/locale'
import {
  useAdminAssignments,
  useCreateSubmissionComment,
  useDeleteTaskComment,
  useReview,
  useSubmissionComments,
  useTask,
  useTaskSubmissions,
  useUpdateAssignmentDeadline,
  type AdminAssignmentOut,
  type SubmissionOut,
  type TaskTrackOut,
  type TaskType,
} from '../../api/tasks'
import { useUsersMap } from '../../api/users'
import { Avatar } from '../../components/Avatar'
import { Button } from '../../components/Button'
import { IconBook, IconSend } from '../../components/icons'
import { Spinner } from '../../components/Spinner'
import { Badge } from '../../components/Badge'
import { Chip, type ChipKind } from '../../components/Chip'
import { Modal } from '../../components/Overlay'
import { PageHeader } from '../../components/PageHeader'
import { dateTimeMsk } from '../../lib/format'
import { useIsOfflineFailure } from '../../hooks/useOfflineEmpty'
import { toast } from '../../stores/toast'
import { useAuth } from '../auth/AuthContext'
import { PlaylistCard } from '../../components/PlaylistCard'
import { Attachment } from '../chat/Attachment'
import { PairPanel } from './PairPanel'
import { StreamPanel } from './stream/StreamPanel'
import { TaskComposer } from './TaskComposer'
import { StructurePanel } from './StructurePanel'
import { isoToLocalInput, localInputToIso } from './TaskForm'
import styles from './tasks.module.css'

const ROSTER_STATUS_LABEL: Record<string, string> = {
  assigned: 'Назначена',
  submitted: 'На проверке',
  returned: 'Возвращена',
  accepted: 'Принята',
}

// Эффективный дедлайн строки (override ?? дедлайн задачи, см. AdminAssignmentOut)
// совпадает с дедлайном самой задачи, если override не задан — сравниваем по
// значению, а не по наличию override-флага (его отдельно бэкенд и не отдаёт).
function hasDeadlineOverride(rowDeadlineAt: string | null, taskDeadlineAt: string | null): boolean {
  if (rowDeadlineAt == null && taskDeadlineAt == null) return false
  if (rowDeadlineAt == null || taskDeadlineAt == null) return true
  return new Date(rowDeadlineAt).getTime() !== new Date(taskDeadlineAt).getTime()
}

// Полный ростер видящих общую задачу (не только тех, у кого уже есть строка
// назначения) + продление срока одному конкретному участнику (ARG-133).
// Свёрнут по умолчанию (список часто длиннее самого задания) и разбит на
// сдавших/не сдавших — иначе те, кого ещё нужно поторопить, тонут в общем
// списке. Личный срок показываем только там, где он реально отличается от
// общего (иначе дедлайн задачи дублировался бы в каждой строке без пользы);
// «Продлить срок» — только не сдавшим (сданное продление не меняет), «Сбросить» —
// только там, где отличие и правда есть (что и сбрасывать иначе).
function RosterSection({ taskId, taskDeadlineAt }: { taskId: number; taskDeadlineAt: string | null }) {
  const { data: rows = [], isLoading } = useAdminAssignments(taskId)
  const updateDeadline = useUpdateAssignmentDeadline(taskId)
  const [editingUserId, setEditingUserId] = useState<number | null>(null)
  const [draft, setDraft] = useState('')
  const [open, setOpen] = useState(false)

  if (isLoading) return null
  if (rows.length === 0) return null

  function startEdit(row: AdminAssignmentOut) {
    setEditingUserId(row.user_id)
    setDraft(isoToLocalInput(row.deadline_at))
  }

  function save(userId: number) {
    updateDeadline.mutate(
      { userId, deadlineAt: localInputToIso(draft) },
      {
        onSuccess: () => {
          toast('Срок обновлён')
          setEditingUserId(null)
        },
        onError: (err: unknown) => toast(err instanceof Error ? err.message : 'Ошибка', 'error'),
      },
    )
  }

  function resetToTaskDeadline(userId: number) {
    updateDeadline.mutate(
      { userId, deadlineAt: null },
      {
        onSuccess: () => toast('Срок сброшен к общему'),
        onError: (err: unknown) => toast(err instanceof Error ? err.message : 'Ошибка', 'error'),
      },
    )
  }

  function renderRow(row: AdminAssignmentOut) {
    const overridden = hasDeadlineOverride(row.deadline_at, taskDeadlineAt)
    return (
      <div key={row.user_id} className={styles.rosterRow}>
        <Avatar url={row.avatar_url} name={row.display_name} size={28} />
        <span className={styles.rosterName}>{row.display_name}</span>
        <Chip kind={row.status === 'accepted' ? 'accepted' : row.status === 'returned' ? 'returned' : 'neutral'}>
          {row.status ? ROSTER_STATUS_LABEL[row.status] ?? row.status : 'Не сдавал'}
        </Chip>
        {row.late && <Chip kind="late">Сдано позже</Chip>}
        {editingUserId === row.user_id ? (
          <>
            <input
              className={styles.composerInput}
              type="datetime-local"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
            />
            <Button variant="outline" onClick={() => save(row.user_id)} disabled={updateDeadline.isPending}>
              Сохранить
            </Button>
            <Button variant="outline" onClick={() => setEditingUserId(null)}>
              Отмена
            </Button>
          </>
        ) : (
          <div className={styles.rosterActions}>
            {overridden && row.deadline_at && (
              <span className={styles.rosterDeadline}>{dateTimeMsk(row.deadline_at)}</span>
            )}
            {row.status == null && (
              <Button variant="outline" onClick={() => startEdit(row)}>
                Продлить срок
              </Button>
            )}
            {overridden && (
              <Button variant="outline" onClick={() => resetToTaskDeadline(row.user_id)}>
                Сбросить
              </Button>
            )}
          </div>
        )}
      </div>
    )
  }

  const notSubmitted = rows.filter((r) => r.status == null)
  const submitted = rows.filter((r) => r.status != null)

  return (
    <section className={styles.section}>
      <button
        type="button"
        className={styles.sectionToggle}
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
      >
        {open ? '▾' : '▸'} Участники
        <span className={styles.sectionCount}>{rows.length}</span>
      </button>
      {open && (
        <div className={styles.rosterList}>
          {notSubmitted.length > 0 && (
            <>
              <h4 className={styles.rosterGroupTitle}>Не сдали ({notSubmitted.length})</h4>
              {notSubmitted.map(renderRow)}
            </>
          )}
          {submitted.length > 0 && (
            <>
              <h4 className={styles.rosterGroupTitle}>Сдали ({submitted.length})</h4>
              {submitted.map(renderRow)}
            </>
          )}
        </div>
      )}
    </section>
  )
}

const TYPE_LABEL: Record<TaskType, string> = {
  common: 'Общая',
  individual: 'Индивидуальная',
  pair: 'Парная',
  stream: 'Поток',
  structure: 'Структура',
}

const TRACK_STATUS_LABEL: Record<string, string> = {
  assigned: 'Назначена',
  submitted: 'На проверке',
  returned: 'Возвращена',
  accepted: 'Принята',
}

const commentTime = (iso: string) => format(new Date(iso), 'd MMM, HH:mm', { locale: ru })

function trackChipKind(status: string): ChipKind {
  if (status === 'accepted') return 'accepted'
  if (status === 'returned') return 'returned'
  return 'neutral'
}

export function TaskDetail() {
  const { taskId } = useParams<{ taskId: string }>()
  const id = Number(taskId ?? '0')
  const { user } = useAuth()
  const { data: task, isLoading, isError, error } = useTask(id)
  const { data: tracks } = useTaskSubmissions(id)
  // «Не найдена» — это конкретный ApiError-статус (404/403) от сервера. NetworkError
  // (запрос не долетел) или отсутствие сети сейчас — другая причина, честно
  // говорим «нет сети», а не «задачи не существует» (ARG-151).
  const offlineFailure = useIsOfflineFailure(error)

  // isError отдельно от !task: без него 403/404 (доступ закрыли задним числом,
  // напр. сменой тарифа) с retry на query держал экран на спиннере, а не на
  // «не найдена» — данных никогда не будет, ждать нечего.
  if (isError) {
    return (
      <div className="center grow muted">
        {offlineFailure ? 'Нет сети — не можем загрузить задачу.' : 'Задача не найдена'}
      </div>
    )
  }
  if (isLoading) return <div className="center grow"><Spinner /></div>
  if (!task) {
    return (
      <div className="center grow muted">
        {offlineFailure ? 'Нет сети — не можем загрузить задачу.' : 'Задача не найдена'}
      </div>
    )
  }

  const isAdmin = user?.role === 'admin'
  // Экспедиция пройдена: новые сдачи закрыты, КРОМЕ дозадачи — задание, ещё не
  // сданное/возвращённое на момент выпуска, остаётся доступным для сдачи
  // бессрочно (ARG-157, `GRADUATE_BACKFILLABLE_STATUSES` на бэкенде).
  const isGraduated = !!user?.graduated_at
  const bodyHtml = task.body ? DOMPurify.sanitize(marked.parse(task.body) as string) : ''

  // Автор перекрёстной задачи (участник, выдавший её партнёру внутри пары) —
  // он видит трек партнёра и вправе принять/вернуть, как админ по обычной задаче.
  const isCrossTask = task.pair_id != null
  const isCrossAuthor = isCrossTask && task.created_by === user?.id
  const canReview = isAdmin || isCrossAuthor

  const list = tracks ?? []
  // Индивидуальная задача участнику показывает только его трек; общая — все публичные.
  // Автор перекрёстной задачи видит трек партнёра (для проверки).
  const visibleTracks = canReview
    ? list
    : list.filter((t) => t.user_id === user?.id || task.type === 'common')
  const myTrack = list.find((t) => t.user_id === user?.id) ?? null
  // ARG-157: у выпускника композер открыт, только пока его назначение ещё
  // assigned/returned — как только он доздал (submitted/accepted), задание
  // закрывается на запись так же, как обычное сданное.
  // ARG-159: назначения может не быть вовсе — обязательное для артефакта
  // задание, которое выпускник не успел открыть до выпуска (снимок
  // required_task_ids на анкете). Бэкенд уже пустил его на страницу без 403
  // (см. assert_task_visible) — тут просто зеркалим то же условие, иначе
  // страница открывается, а сдать нечем.
  const canBackfill =
    myTrack?.status === 'assigned' ||
    myTrack?.status === 'returned' ||
    (myTrack == null && task.required_for_graduation)

  // Возвращённую работу уже показываем прямо в композере (ReturnedFeedback, ниже,
  // рядом с формой пересдачи) — не дублируем тот же трек ещё раз в общем списке.
  const showsOwnReturnedAbove = !canReview && myTrack?.status === 'returned'
  const sectionTracks = showsOwnReturnedAbove
    ? visibleTracks.filter((t) => t.assignment_id !== myTrack!.assignment_id)
    : visibleTracks

  return (
    <div className={styles.viewer}>
      <PageHeader title={task.title} />
      <div className={styles.viewerHead}>
        <div className={styles.headChips}>
          <Badge tone="accent">{TYPE_LABEL[task.type]}</Badge>
          {/* Открыть черновик может только админ (остальным — 404), но открыв,
              он должен видеть, что задание ещё не опубликовано. */}
          {task.is_draft && <Chip kind="unreviewed">Черновик</Chip>}
          {task.my_status === 'accepted' && (
            <Chip kind="accepted">Принята</Chip>
          )}
          {task.my_status === 'returned' && (
            <Chip kind="returned">Возвращена на доработку</Chip>
          )}
          {task.deadline_soon && <Chip kind="soon">Подходит срок</Chip>}
        </div>
        {task.deadline_at && (
          <div className={styles.articleMeta}>Дедлайн: {dateTimeMsk(task.deadline_at)}</div>
        )}
        {task.kb_item_id != null && (
          <Link className={styles.kbLink} to={`/kb/${task.kb_item_id}`}>
            <IconBook size={15} /> Материал в базе знаний
          </Link>
        )}
      </div>

      {bodyHtml && (
        <div className={styles.articleBody} dangerouslySetInnerHTML={{ __html: bodyHtml }} />
      )}

      {/* Медиа условия задачи (прикреплённое админом) — видно всем, кто видит задачу. */}
      {task.attachments.length > 0 && (
        <div className={styles.submissionMedia}>
          {task.attachments.map((att) => (
            <Attachment key={att.asset_id} attachment={att} />
          ))}
        </div>
      )}
      {task.playlist && (
        <div className={styles.submissionMedia}>
          <PlaylistCard playlist={task.playlist} />
        </div>
      )}

      {/* Ростер видящих общую задачу для админа (ARG-133) — кто сдал/не сдал,
          продление срока одному конкретному участнику. */}
      {isAdmin && task.type === 'common' && (
        <RosterSection taskId={id} taskDeadlineAt={task.deadline_at} />
      )}

      {/* Парное задание: панель пары(-ей) вместо стандартной сдачи/треков.
          Сама сдача/приёмка живёт в перекрёстных задачах (открываются по ссылке). */}
      {task.type === 'structure' && (
        <StructurePanel task={task} tracks={list} isAdmin={isAdmin} canWrite={!isGraduated} />
      )}
      {task.type === 'pair' && (
        <PairPanel taskId={id} pairs={task.pairs ?? []} isAdmin={isAdmin} />
      )}

      {/* Поток: турнирная сетка со своей лестницей стадий. Сдача и треки не нужны —
          работа участника это его версии текста внутри сетки. */}
      {task.type === 'stream' && task.stream && (
        <StreamPanel taskId={id} stream={task.stream} isAdmin={isAdmin} />
      )}

      {/* Участник: композер сдачи + свой статус (админ и автор перекрёстной задачи
          сами её не сдают — только проверяют). */}
      {(task.type === 'common' || task.type === 'individual') && !canReview && (
        <section className={styles.section}>
          {myTrack && (
            <div className={styles.myStatusRow}>
              <span className={styles.myStatusLabel}>Статус:</span>
              <Chip kind={trackChipKind(myTrack.status)}>
                {TRACK_STATUS_LABEL[myTrack.status] ?? myTrack.status}
              </Chip>
              {myTrack.late && <Chip kind="late">Сдано позже</Chip>}
            </div>
          )}
          {/* Возвращена — комментарий проверяющего и предыдущая сдача прямо тут,
              рядом с формой пересдачи, а не где-то ниже среди всех треков. */}
          {showsOwnReturnedAbove && myTrack && <ReturnedFeedback track={myTrack} />}
          {/* Выпускник дозадаёт, пока назначение assigned/returned (ARG-157) —
              дальше, как и активный участник после сдачи, видит только статус. */}
          {(!isGraduated || canBackfill) && (
            <TaskComposer taskId={id} status={myTrack?.status} />
          )}
        </section>
      )}

      {/* Треки со сдачами: общая — все публичные, индивидуальная — только свой.
          Для парного задания треков нет (сдачи — в перекрёстных задачах).
          Проверяющему делим на «на проверке» и «принятые», чтобы новые сдачи было
          сразу видно и они не тонули среди уже принятых. Свой возвращённый трек уже
          показан выше (ReturnedFeedback) — секцию для него не дублируем; если после
          фильтра участнику показывать больше нечего, секцию не рендерим вовсе. */}
      {(task.type === 'common' || task.type === 'individual') && (canReview || sectionTracks.length > 0) && (
        <TracksSection
          title={task.type === 'common' && !isAdmin ? 'Работы участников' : 'Сдачи'}
          tracks={sectionTracks}
          taskId={id}
          canReview={canReview}
          isCrossTask={isCrossTask}
        />
      )}
    </div>
  )
}

// Возврат на доработку: комментарий проверяющего — самое важное, поэтому сверху;
// прошлая сдача — под ним, свёрнута в <details> (важно, что она никуда не делась,
// но перечитывать её целиком заново не обязательно). Обе — про ОДНУ последнюю
// сдачу трека: комментарий пишется именно на неё (см. review_assignment).
function ReturnedFeedback({ track }: { track: TaskTrackOut }) {
  const latest = track.submissions[track.submissions.length - 1]
  if (!latest) return null
  const bodyHtml = latest.body ? DOMPurify.sanitize(marked.parse(latest.body) as string) : ''

  return (
    <div className={styles.returnedPanel}>
      <div className={styles.returnedPanelTitle}>Комментарий проверяющего</div>
      {/* track.status === 'returned' здесь всегда (precondition showsOwnReturnedAbove) —
          та же дозадаваемая ветка, что и у выпускника (ARG-157), писать можно. */}
      <SubmissionComments submissionId={latest.id} canComment />
      <details className={styles.returnedPrev}>
        <summary className={styles.returnedPrevSummary}>
          Твоя предыдущая сдача · {dateTimeMsk(latest.created_at)}
        </summary>
        {bodyHtml && (
          <div className={styles.submissionBody} dangerouslySetInnerHTML={{ __html: bodyHtml }} />
        )}
        {latest.attachments.length > 0 && (
          <div className={styles.submissionMedia}>
            {latest.attachments.map((att) => (
              <Attachment key={att.asset_id} attachment={att} />
            ))}
          </div>
        )}
      </details>
    </div>
  )
}

function TracksSection({
  title,
  tracks,
  taskId,
  canReview,
  isCrossTask,
}: {
  title: string
  tracks: TaskTrackOut[]
  taskId: number
  canReview: boolean
  isCrossTask: boolean
}) {
  if (tracks.length === 0) {
    return (
      <section className={styles.section}>
        <h2 className={styles.sectionTitle}>{title}</h2>
        <div className={styles.emptyNote}>Пока никто ничего не сдал.</div>
      </section>
    )
  }

  const isPending = ({ status }: TaskTrackOut) =>
    status === 'submitted' || (!isCrossTask && status === 'returned')
  const pending = tracks.filter(isPending)
  const accepted = tracks.filter((t) => t.status === 'accepted')
  const other = tracks.filter(
    (t) => !isPending(t) && t.status !== 'accepted',
  )

  return (
    <>
      {pending.length > 0 && (
        <section className={styles.section}>
          <h2 className={styles.sectionTitle}>На проверке ({pending.length})</h2>
          {pending.map((track) => (
            <TrackCard
              key={track.assignment_id}
              track={track}
              taskId={taskId}
              isAdmin={canReview}
              isCrossTask={isCrossTask}
            />
          ))}
        </section>
      )}

      {canReview && other.length > 0 && (
        <section className={styles.section}>
          <h2 className={styles.sectionTitle}>Ожидают сдачи ({other.length})</h2>
          {other.map((track) => (
            <TrackCard
              key={track.assignment_id}
              track={track}
              taskId={taskId}
              isAdmin={canReview}
              isCrossTask={isCrossTask}
            />
          ))}
        </section>
      )}

      {accepted.length > 0 && (
        <section className={styles.section}>
          <h2 className={styles.sectionTitle}>Принятые ({accepted.length})</h2>
          {accepted.map((track) => (
            <TrackCard
              key={track.assignment_id}
              track={track}
              taskId={taskId}
              isAdmin={canReview}
              defaultCollapsed
            />
          ))}
        </section>
      )}
    </>
  )
}

// Экспортирован — переиспользуется в ReviewQueuePanel.tsx (раздел «Проверка»,
// ARG-134), чтобы не дублировать разметку/логику приёма-возврата сдачи.
export function TrackCard({
  track,
  taskId,
  isAdmin,
  isCrossTask = false,
  defaultCollapsed = false,
}: {
  track: TaskTrackOut
  taskId: number
  isAdmin: boolean
  isCrossTask?: boolean
  defaultCollapsed?: boolean
}) {
  const users = useUsersMap()
  const { user } = useAuth()
  const review = useReview()
  const [comment, setComment] = useState('')
  const [returnOpen, setReturnOpen] = useState(false)
  // Принятые сдачи по умолчанию свёрнуты — раскрываются по клику на заголовок.
  const [collapsed, setCollapsed] = useState(defaultCollapsed)
  const submitter = users.get(track.user_id)
  const name = submitter?.display_name ?? `Участник #${track.user_id}`
  // ARG-157: у выпускника комментарии открыты, только пока ЭТОТ трек ещё
  // дозадаётся (assigned/returned) — тот же принцип, что и у композера сдачи.
  const canComment =
    !user?.graduated_at || track.status === 'assigned' || track.status === 'returned'
  const waitingForResubmission = isAdmin && isCrossTask && track.status === 'returned'
  const showReviewActions = isAdmin && (
    isCrossTask ? track.status === 'submitted' : track.status !== 'accepted'
  )

  function accept() {
    if (review.isPending) return
    review.mutate(
      { assignmentId: track.assignment_id, taskId, action: 'accept' },
      {
        onSuccess: () => toast('Принято'),
        onError: (err: unknown) => toast(err instanceof Error ? err.message : 'Ошибка', 'error'),
      },
    )
  }

  function returnWithComment() {
    if (review.isPending) return
    const value = comment.trim()
    review.mutate(
      { assignmentId: track.assignment_id, taskId, action: 'return', comment: value || undefined },
      {
        onSuccess: () => {
          setComment('')
          setReturnOpen(false)
          toast('Возвращено на доработку')
        },
        onError: (err: unknown) => toast(err instanceof Error ? err.message : 'Ошибка', 'error'),
      },
    )
  }

  return (
    <div className={styles.track}>
      <div
        className={styles.trackHead}
        onClick={() => setCollapsed((v) => !v)}
        style={{ cursor: 'pointer' }}
        role="button"
        tabIndex={0}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault()
            setCollapsed((v) => !v)
          }
        }}
      >
        <span className={styles.trackToggle} aria-hidden>{collapsed ? '▸' : '▾'}</span>
        <Avatar name={name} url={submitter?.avatar_url} size={32} />
        <span className={styles.trackName}>{name}</span>
        <div className={styles.trackChips}>
          <Chip
            kind={trackChipKind(track.status)}
            className={waitingForResubmission ? styles.waitingForResubmission : undefined}
          >
            {waitingForResubmission
              ? 'Возвращено на доработку · ждём новую сдачу'
              : TRACK_STATUS_LABEL[track.status] ?? track.status}
          </Chip>
          {track.late && <Chip kind="late">Сдано позже</Chip>}
        </div>
      </div>

      {!collapsed && (
        <>
          {track.submissions.length === 0 && (
            <div className={styles.emptyNote}>Нет сдач.</div>
          )}
          {track.submissions.map((sub) => (
            <SubmissionBlock key={sub.id} sub={sub} name={name} canComment={canComment} />
          ))}

          {isAdmin && track.status === 'accepted' && (
            <div className={styles.emptyNote}>Задача принята.</div>
          )}

          {showReviewActions && (
            <div className={styles.reviewActions}>
              <Button type="button" onClick={accept} disabled={review.isPending}>
                Принять
              </Button>
              <Button
                type="button"
                variant="outline"
                onClick={() => setReturnOpen(true)}
                disabled={review.isPending}
              >
                Вернуть / Не принять
              </Button>
            </div>
          )}
        </>
      )}

      {returnOpen && showReviewActions && (
        <Modal title="Вернуть на доработку" onClose={() => setReturnOpen(false)} closeOnBackdrop={false}>
          <p className={styles.emptyNote}>
            Сдача не будет засчитана, участник сможет отправить её повторно.
          </p>
          <textarea
            className={styles.composerInput}
            placeholder="Комментарий (необязательно)…"
            value={comment}
            onChange={(e) => setComment(e.target.value)}
            rows={3}
            autoFocus
          />
          <div className={styles.reviewActions} style={{ marginTop: 'var(--space-3)' }}>
            <Button type="button" onClick={returnWithComment} disabled={review.isPending}>
              Вернуть
            </Button>
            <Button type="button" variant="outline" onClick={() => setReturnOpen(false)} disabled={review.isPending}>
              Отмена
            </Button>
          </div>
        </Modal>
      )}
    </div>
  )
}

function SubmissionBlock({
  sub,
  name,
  canComment,
}: {
  sub: SubmissionOut
  name: string
  canComment: boolean
}) {
  const bodyHtml = sub.body ? DOMPurify.sanitize(marked.parse(sub.body) as string) : ''
  return (
    <div className={styles.submission}>
      <div className={styles.submissionHead}>
        <span className={styles.submissionAuthor}>{name}</span>
        <span className={styles.submissionTime}>{dateTimeMsk(sub.created_at)}</span>
      </div>
      {bodyHtml && (
        <div className={styles.submissionBody} dangerouslySetInnerHTML={{ __html: bodyHtml }} />
      )}
      {sub.attachments.length > 0 && (
        <div className={styles.submissionMedia}>
          {sub.attachments.map((att) => (
            <Attachment key={att.asset_id} attachment={att} />
          ))}
        </div>
      )}
      <SubmissionComments submissionId={sub.id} canComment={canComment} />
    </div>
  )
}

function SubmissionComments({
  submissionId,
  canComment,
}: {
  submissionId: number
  canComment: boolean
}) {
  const { data: comments } = useSubmissionComments(submissionId)
  const users = useUsersMap()
  const { user } = useAuth()
  const create = useCreateSubmissionComment(submissionId)
  const del = useDeleteTaskComment(submissionId)
  const [text, setText] = useState('')

  function submit() {
    const value = text.trim()
    if (!value || create.isPending) return
    create.mutate(value, {
      onSuccess: () => setText(''),
      onError: (err: unknown) => toast(err instanceof Error ? err.message : 'Не удалось отправить', 'error'),
    })
  }

  function onKey(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      submit()
    }
  }

  function remove(id: number) {
    if (!window.confirm('Удалить комментарий?')) return
    del.mutate(id, {
      onError: (err: unknown) => toast(err instanceof Error ? err.message : 'Не удалось удалить', 'error'),
    })
  }

  const list = comments ?? []

  return (
    <div className={styles.comments}>
      {canComment && (
      <div className={styles.commentForm}>
        <textarea
          className={styles.commentInput}
          placeholder="Комментарий…"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={onKey}
          rows={1}
        />
        {!!text.trim() && (
          <button
            className={styles.commentSend}
            type="button"
            onClick={submit}
            disabled={create.isPending}
            title="Отправить"
            aria-label="Отправить"
          >
            <IconSend size={16} />
          </button>
        )}
      </div>
      )}

      <ul className={styles.commentList}>
        {list.map((c) => {
          const author = users.get(c.author_id)
          const authorName = author?.display_name ?? `Участник #${c.author_id}`
          const canDelete = canComment && (c.author_id === user?.id || user?.role === 'admin')
          return (
            <li key={c.id} className={styles.commentItem}>
              <Avatar name={authorName} url={author?.avatar_url} size={28} />
              <div className={styles.commentBody}>
                <div className={styles.commentHead}>
                  <span className={styles.commentAuthor}>{authorName}</span>
                  <span className={styles.commentTime}>{commentTime(c.created_at)}</span>
                  {canDelete && (
                    <button
                      className={styles.commentDelete}
                      onClick={() => remove(c.id)}
                      title="Удалить"
                      aria-label="Удалить комментарий"
                    >
                      ✕
                    </button>
                  )}
                </div>
                <div className={styles.commentText}>{c.body}</div>
              </div>
            </li>
          )
        })}
      </ul>
    </div>
  )
}
