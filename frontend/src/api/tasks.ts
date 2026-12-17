import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { http } from '../lib/apiClient'
import { useAuth } from '../features/auth/AuthContext'
import { useUiStore } from '../stores/ui'
import type { AttachmentOut, PlaylistOut } from '../lib/types'

// --- Контракт бэкенда (поля = ответы API) ---

export type TaskType = 'common' | 'individual' | 'pair' | 'stream' | 'structure'
export type MyTaskStatus = 'in_progress' | 'missed' | 'assigned' | 'submitted' | 'returned' | 'accepted' | null

export interface StructureQuestion {
  id: string
  label: string
  kind: 'text' | 'scale'
}

export interface StructureEntry {
  id: number
  created_at: string
  answers?: Record<string, string | number> | null
}

export interface TaskOut {
  id: number
  type: TaskType
  questions?: StructureQuestion[] | null
  title: string
  body: string | null
  kb_item_id: number | null
  pair_id: number | null // задан только у перекрёстной задачи (взаимное обучение)
  deadline_at: string | null
  // NULL — опубликована сразу. Иначе скрыта от не-админов до этого момента
  // (лениво, без планировщика — см. docs/TASKS.md «Отложенная публикация»).
  publish_at: string | null
  // Черновик: видна только админам, независимо от publish_at.
  is_draft: boolean
  created_by: number
  created_at: string
  attachments: AttachmentOut[]
  // Плейлист-вложение условия задачи (см. PlaylistOut). null/undefined = вложения нет.
  playlist?: PlaylistOut | null
  // Изоляция по потоку/тарифу (ARG-96) — читается только для type='common'.
  intake_id: number | null
  plan_ids: number[]
  // Корень «семейства» переизданий (сама задача, если оригинал; иначе — задача,
  // с которой её склонировали через «База заданий»). null — обычная задача.
  source_task_id: number | null
  // ARG-159: задание обязательно для получения артефакта экспедиции (только
  // type='common'). Только для чтения здесь — редактирование через TaskFormIn.
  required_for_graduation: boolean
}

// Один участник пары в глазах смотрящего + выданная им перекрёстная задача.
export interface PairMemberOut {
  user_id: number
  is_meeting_organizer: boolean
  cross_task_id: number | null
  // Можно ли ещё отредактировать выданную задачу (нет сдач). false, если задачи
  // ещё нет вовсе (cross_task_id === null).
  cross_task_editable: boolean
}

export interface PairOut {
  pair_id: number
  members: PairMemberOut[]
  both_submitted: boolean
  meeting_at: string | null
  viewer_user_id: number | null // чьими глазами смотрим (null у админа-неучастника)
  can_manage_meeting: boolean
}

// --- Поток (турнирная сетка слияний) ---

// Вариант-кандидат общей фразы внутри узла + кто за него уже проголосовал.
export interface StreamOptionOut {
  id: number
  author_id: number
  text: string
  voter_ids: number[]
  created_at: string
}

// Узел сетки ГЛАЗАМИ СМОТРЯЩЕГО: `phrase` приходит, только если она уже открыта,
// `room_id` — только своим членам. Клиент ничего не фильтрует, это делает сервер.
export interface StreamNodeOut {
  id: number
  round: number
  position: number
  side: 'left' | 'right' | null // null у корня (центр канвы)
  parent_id: number | null
  member_ids: number[]
  label: string
  phrase: string | null
  approved: boolean
  approved_by_admin: boolean
  room_id: number | null
  is_mine: boolean
  ready: boolean // все члены сдали текст своего раунда → можно выбирать фразу
  pending_member_ids: number[] // кого ждём (своим членам и админу)
  options: StreamOptionOut[]
  my_vote_option_id: number | null
}

export interface StreamTextOut {
  version: number
  body: string
  updated_at: string
}

export interface StreamParticipantOut {
  user_id: number
  version: number // версию с этим номером участник вправе писать сейчас
  submitted_current: boolean
  done: boolean
}

// Глобальных стадий нет: каждый участник и каждый узел двигаются сами, упираясь
// только в соседей (см. docs/TASKS.md «Поток»).
export interface StreamOut {
  depth: number
  finished: boolean
  deadline_at: string | null
  nodes: StreamNodeOut[]
  participants: StreamParticipantOut[]
  my_version: number
  my_current_text: string | null
  my_waiting_on: number[] // узлы, чьих фраз я жду (пусто — ход мой)
  my_active_node_id: number | null // где я сейчас голосую
  pending_user_ids: number[] | null // только админу
}

export interface TaskWithStatusOut extends TaskOut {
  my_status: MyTaskStatus
  late: boolean
  deadline_soon: boolean
  assignee_count: number | null
  submitted_count: number
  accepted_count: number
  unreviewed_count: number
  total_recipients: number
  // Только для type='pair': пары смотрящего (участник — свою; админ — все).
  pairs: PairOut[] | null
  // Только для type='stream': состояние сетки глазами смотрящего.
  stream: StreamOut | null
}

export interface ProgressOut {
  done: number
  total: number
}

export interface TaskListOut {
  items: TaskWithStatusOut[]
  progress: ProgressOut
  attention_count: number
}

export interface SubmissionOut extends StructureEntry {
  id: number
  assignment_id: number
  user_id: number
  body: string | null
  created_at: string
  attachments: AttachmentOut[]
  /** Сдано после дедлайна — вместе со счётчиком поздних сдач ПОСЛЕ этой (для
   * попапа-предупреждения «ещё N раз — и Междумирье», ARG-131). */
  late: boolean
  late_submissions_count: number
}

export interface TaskTrackOut {
  assignment_id: number
  user_id: number
  status: string
  late: boolean
  reviewed_at: string | null
  submissions: SubmissionOut[]
}

export interface TaskCommentOut {
  id: number
  submission_id: number
  author_id: number
  body: string
  created_at: string
}

export interface AdminAssignmentOut {
  assignment_id: number | null
  user_id: number
  display_name: string
  avatar_url: string | null
  status: MyTaskStatus
  late: boolean
  reviewed_at: string | null
  submission_count: number
  deadline_at: string | null
}

export interface ReviewQueueItemOut {
  assignment_id: number
  task_id: number
  task_title: string
  task_type: TaskType
  user_id: number
  display_name: string
  avatar_url: string | null
  submitted_at: string
  late: boolean
  // Тариф сдавшего на момент просмотра — группировка очереди по тарифам на фронте.
  // null — тарифа нет (напр. ещё не привязан).
  plan_id: number | null
  plan_name: string | null
}

// --- Query keys ---

export const tasksKey = ['tasks'] as const
export const taskKey = (id: number) => ['tasks', id] as const
export const taskSubmissionsKey = (id: number) => ['tasks', id, 'submissions'] as const
export const submissionCommentsKey = (submissionId: number) =>
  ['tasks', 'submissions', submissionId, 'comments'] as const
export const adminAssignmentsKey = (id: number) => ['tasks', id, 'assignments'] as const

// --- Список / деталь ---

export function useTasks(options?: { enabled?: boolean }) {
  // «Текущая экспедиция» админа (ARG-168): сервер учитывает intake_id только для админа.
  const { user } = useAuth()
  const current = useUiStore((s) => s.adminCurrentIntakeId)
  const intakeId = user?.role === 'admin' ? current : null
  return useQuery({
    queryKey: [...tasksKey, 'list', intakeId] as const,
    queryFn: () =>
      http.get<TaskListOut>(intakeId != null ? `/api/tasks?intake_id=${intakeId}` : '/api/tasks'),
    // Наблюдателю раздел «Задачи» закрыт (403) — не дёргаем эндпоинт.
    enabled: options?.enabled ?? true,
  })
}

export function useTask(id: number) {
  return useQuery({
    queryKey: taskKey(id),
    queryFn: () => http.get<TaskWithStatusOut>(`/api/tasks/${id}`),
    enabled: id > 0,
  })
}

// --- Admin CRUD ---

export interface PairInput {
  user_ids: [number, number]
}

export interface TaskCreateBody {
  type: TaskType
  questions?: StructureQuestion[] | null
  title: string
  body?: string | null
  kb_item_id?: number | null
  deadline_at?: string | null
  // NULL/не передано — опубликована сразу.
  publish_at?: string | null
  // true — создать черновиком: видна только админам, пока флаг не снят.
  is_draft?: boolean
  assignee_ids?: number[]
  pairs?: PairInput[]
  // Только для type='stream': участники сетки (её строит сервер).
  participant_ids?: number[]
  media_asset_ids?: number[]
  // Плейлист-вложение условия (docs/FILES.md «Плейлист») — уже созданный через
  // POST /api/media/playlists, ортогонален media_asset_ids.
  playlist_id?: number | null
  // Изоляция по потоку/тарифу (ARG-96) — применяется только к type='common'.
  intake_id?: number | null
  plan_ids?: number[]
}

export interface TaskUpdateBody {
  questions?: StructureQuestion[]
  title?: string
  body?: string | null
  deadline_at?: string | null
  kb_item_id?: number | null
  publish_at?: string | null
  media_asset_ids?: number[]
  // Не передан — плейлист не трогаем; id — прикрепить/заменить; null — отцепить.
  playlist_id?: number | null
  // Не передан — не трогаем; false — опубликовать черновик; true — спрятать.
  is_draft?: boolean
  intake_id?: number | null
  plan_ids?: number[]
  // ARG-159: не передан — не трогаем; true/false — сделать обязательным/снять
  // для получения артефакта экспедиции. Только для общих заданий.
  required_for_graduation?: boolean
}

// Префикс ключа базы заданий (features/admin/AdminTasks) — эти хуки общие с
// обычным /tasks, поэтому после любой правки задачи инвалидируем оба экрана.
const ADMIN_TASK_LIBRARY_PREFIX = ['admin', 'tasks'] as const

export function useCreateTask() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: TaskCreateBody) => http.post<TaskOut>('/api/tasks', body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: tasksKey })
      qc.invalidateQueries({ queryKey: ADMIN_TASK_LIBRARY_PREFIX })
    },
  })
}

export function useUpdateTask() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ...body }: { id: number } & TaskUpdateBody) =>
      http.patch<TaskOut>(`/api/tasks/${id}`, body),
    onSuccess: (task) => {
      qc.invalidateQueries({ queryKey: tasksKey })
      qc.invalidateQueries({ queryKey: taskKey(task.id) })
      qc.invalidateQueries({ queryKey: ADMIN_TASK_LIBRARY_PREFIX })
    },
  })
}

export function useDeleteTask() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (id: number) => http.del<null>(`/api/tasks/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: tasksKey })
      qc.invalidateQueries({ queryKey: ADMIN_TASK_LIBRARY_PREFIX })
    },
  })
}

// --- Сдачи (submissions) ---

export function useTaskSubmissions(id: number) {
  return useQuery({
    queryKey: taskSubmissionsKey(id),
    queryFn: () => http.get<TaskTrackOut[]>(`/api/tasks/${id}/submissions`),
    enabled: id > 0,
  })
}

export function useAddStructureEntry(id: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (answers: Record<string, string | number>) =>
      http.post<SubmissionOut>(`/api/tasks/${id}/entries`, { answers }),
    onSuccess: () => {
      for (const queryKey of [tasksKey, taskKey(id), taskSubmissionsKey(id),
        adminAssignmentsKey(id), ADMIN_TASK_LIBRARY_PREFIX, ['argonauts']]) {
        qc.invalidateQueries({ queryKey })
      }
    },
  })
}

export interface SubmissionCreateBody {
  body?: string | null
  attachment_ids?: number[]
}

export function useCreateSubmission(id: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: SubmissionCreateBody) =>
      http.post<SubmissionOut>(`/api/tasks/${id}/submissions`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: taskSubmissionsKey(id) })
      qc.invalidateQueries({ queryKey: taskKey(id) })
      qc.invalidateQueries({ queryKey: tasksKey })
    },
  })
}

// --- Ревью (admin) ---

export interface ReviewBody {
  assignmentId: number
  taskId: number
  action: 'accept' | 'return'
  comment?: string
}

export function useReview() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ assignmentId, action, comment }: ReviewBody) =>
      http.post<TaskTrackOut>(`/api/tasks/assignments/${assignmentId}/review`, { action, comment }),
    onSuccess: (reviewed, { taskId }) => {
      const submissionsKey = taskSubmissionsKey(taskId)
      qc.setQueryData<TaskTrackOut[]>(submissionsKey, (tracks) =>
        tracks?.map((track) =>
          track.assignment_id === reviewed.assignment_id &&
          track.submissions.length <= reviewed.submissions.length
            ? reviewed
            : track,
        ),
      )
      qc.invalidateQueries({ queryKey: submissionsKey })
      qc.invalidateQueries({ queryKey: adminAssignmentsKey(taskId) })
      qc.invalidateQueries({ queryKey: taskKey(taskId) })
      qc.invalidateQueries({ queryKey: tasksKey })
      qc.invalidateQueries({ queryKey: reviewQueueKey })
    },
  })
}

// --- Комментарии под сдачей (плоские) ---

export function useSubmissionComments(submissionId: number) {
  return useQuery({
    queryKey: submissionCommentsKey(submissionId),
    queryFn: () =>
      http.get<TaskCommentOut[]>(`/api/tasks/submissions/${submissionId}/comments`),
    enabled: submissionId > 0,
  })
}

export function useCreateSubmissionComment(submissionId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: string) =>
      http.post<TaskCommentOut>(`/api/tasks/submissions/${submissionId}/comments`, { body }),
    onSuccess: () => qc.invalidateQueries({ queryKey: submissionCommentsKey(submissionId) }),
  })
}

export function useDeleteTaskComment(submissionId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (commentId: number) => http.del<null>(`/api/tasks/comments/${commentId}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: submissionCommentsKey(submissionId) }),
  })
}

// --- Admin: назначения по задаче ---

export const reviewQueueKey = ['admin', 'review-queue'] as const

/** Все сдачи в статусе «на проверке» по всем задачам сразу (ARG-134) — раздел
 * «Проверка» в админке, вместо обхода карточек задач по очереди. */
export function useReviewQueue() {
  const { user } = useAuth()
  const current = useUiStore((s) => s.adminCurrentIntakeId)
  return useQuery({
    queryKey: [...reviewQueueKey, current] as const,
    enabled: user?.role === 'admin',
    refetchInterval: 30_000,
    queryFn: () =>
      http.get<ReviewQueueItemOut[]>(
        current != null ? `/api/admin/review-queue?intake_id=${current}` : '/api/admin/review-queue',
      ),
  })
}

export function useAdminAssignments(id: number) {
  return useQuery({
    queryKey: adminAssignmentsKey(id),
    queryFn: () => http.get<AdminAssignmentOut[]>(`/api/tasks/${id}/assignments`),
    enabled: id > 0,
  })
}

/** Персональный override дедлайна одному участнику общей задачи (ARG-133).
 * `deadlineAt: null` снимает override — участник возвращается к общему дедлайну. */
export function useUpdateAssignmentDeadline(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ userId, deadlineAt }: { userId: number; deadlineAt: string | null }) =>
      http.patch<AdminAssignmentOut>(
        `/api/tasks/${taskId}/assignments/${userId}/deadline`,
        { deadline_at: deadlineAt },
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: adminAssignmentsKey(taskId) }),
  })
}

// --- Пары (взаимное обучение) ---

function invalidateTask(qc: ReturnType<typeof useQueryClient>, taskId: number) {
  qc.invalidateQueries({ queryKey: tasksKey })
  qc.invalidateQueries({ queryKey: taskKey(taskId) })
}

// Назначить/перенести (meeting_at) или отменить (null) встречу пары.
export function useUpdateMeeting(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ pairId, meetingAt }: { pairId: number; meetingAt: string | null }) =>
      http.patch<null>(`/api/tasks/${taskId}/pairs/${pairId}/meeting`, {
        meeting_at: meetingAt,
      }),
    onSuccess: () => invalidateTask(qc, taskId),
  })
}

export interface CrossTaskBody {
  title: string
  body?: string | null
  deadline_at?: string | null
  media_asset_ids?: number[]
}

// Выдать задачу партнёру (получатель предопределён).
export function useCreateCrossTask(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ pairId, ...body }: { pairId: number } & CrossTaskBody) =>
      http.post<TaskOut>(`/api/tasks/${taskId}/pairs/${pairId}/cross-task`, body),
    onSuccess: () => invalidateTask(qc, taskId),
  })
}

// Править выданную перекрёстную задачу (пока нет сдач).
export function useUpdateCrossTask(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({
      pairId,
      crossTaskId,
      ...body
    }: { pairId: number; crossTaskId: number } & Partial<CrossTaskBody>) =>
      http.patch<TaskOut>(
        `/api/tasks/${taskId}/pairs/${pairId}/cross-task/${crossTaskId}`,
        body,
      ),
    onSuccess: (t) => {
      invalidateTask(qc, taskId)
      qc.invalidateQueries({ queryKey: taskKey(t.id) })
    },
  })
}

// Admin: заменить участника пары (только пока внутри пары ничего не выдано).
export function useReplacePairMember(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({
      pairId,
      oldUserId,
      newUserId,
    }: {
      pairId: number
      oldUserId: number
      newUserId: number
    }) =>
      http.patch<null>(`/api/tasks/${taskId}/pairs/${pairId}`, {
        old_user_id: oldUserId,
        new_user_id: newUserId,
      }),
    onSuccess: () => invalidateTask(qc, taskId),
  })
}

// --- Поток ---

export const streamKey = (id: number) => ['tasks', id, 'stream'] as const
export const streamTextsKey = (id: number, userId: number) =>
  ['tasks', id, 'stream', 'texts', userId] as const

function invalidateStream(qc: ReturnType<typeof useQueryClient>, taskId: number) {
  invalidateTask(qc, taskId)
  qc.invalidateQueries({ queryKey: streamKey(taskId) })
  // Раскрытие стадии меняет и то, какие чужие тексты видны.
  qc.invalidateQueries({ queryKey: ['tasks', taskId, 'stream', 'texts'] })
}

// Состояние сетки. Обычно уже приехало внутри useTask(id).stream — этот хук нужен
// там, где задачу целиком тянуть незачем (виджет голосования в комнате).
export function useStream(taskId: number, options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: streamKey(taskId),
    queryFn: () => http.get<StreamOut>(`/api/tasks/${taskId}/stream`),
    enabled: (options?.enabled ?? true) && taskId > 0,
  })
}

// Версии текста участника, видимые смотрящему (клик по узлу сетки).
export function useStreamTexts(taskId: number, userId: number | null) {
  return useQuery({
    queryKey: streamTextsKey(taskId, userId ?? 0),
    queryFn: () =>
      http.get<StreamTextOut[]>(`/api/tasks/${taskId}/stream/texts/${userId}`),
    enabled: taskId > 0 && userId != null,
  })
}

// Сохранить свою версию текста текущей стадии.
export function usePutStreamText(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (body: string) =>
      http.put<StreamOut>(`/api/tasks/${taskId}/stream/texts`, { body }),
    onSuccess: () => invalidateStream(qc, taskId),
  })
}

// Предложить вариант общей фразы в своём узле.
export function useCreateStreamOption(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ nodeId, text }: { nodeId: number; text: string }) =>
      http.post<StreamOut>(`/api/tasks/${taskId}/stream/nodes/${nodeId}/options`, {
        text,
      }),
    onSuccess: () => invalidateStream(qc, taskId),
  })
}

export function useDeleteStreamOption(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ nodeId, optionId }: { nodeId: number; optionId: number }) =>
      http.del<null>(
        `/api/tasks/${taskId}/stream/nodes/${nodeId}/options/${optionId}`,
      ),
    onSuccess: () => invalidateStream(qc, taskId),
  })
}

// Отдать/сменить голос. Единогласие узла утверждает фразу (решает сервер).
export function useVoteStreamOption(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ nodeId, optionId }: { nodeId: number; optionId: number }) =>
      http.put<StreamOut>(`/api/tasks/${taskId}/stream/nodes/${nodeId}/vote`, {
        option_id: optionId,
      }),
    onSuccess: () => invalidateStream(qc, taskId),
  })
}

// Admin: продавить фразу узла, чтобы поток не завис на несогласии.
export function useForceStreamPhrase(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ nodeId, text }: { nodeId: number; text: string }) =>
      http.patch<StreamOut>(`/api/tasks/${taskId}/stream/nodes/${nodeId}/phrase`, {
        text,
      }),
    onSuccess: () => invalidateStream(qc, taskId),
  })
}

// Admin: расформировать пару (скрытое действие).
export function useDeletePair(taskId: number) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (pairId: number) =>
      http.del<null>(`/api/tasks/${taskId}/pairs/${pairId}`),
    onSuccess: () => invalidateTask(qc, taskId),
  })
}

// --- База заданий (админский хаб /admin/tasks) ---

export interface TaskLibraryItemOut {
  id: number
  type: TaskType
  questions?: StructureQuestion[] | null
  title: string
  body: string | null
  kb_item_id: number | null
  attachments: AttachmentOut[]
  // Плейлист-вложение условия. Форма редактирования задачи инициализируется этим
  // объектом — без него уже прикреплённый плейлист исчезал из формы.
  playlist?: PlaylistOut | null
  intake_id: number | null
  plan_ids: number[]
  deadline_at: string | null
  publish_at: string | null
  is_draft: boolean
  created_at: string
  created_by: number
  submitted_count: number
  total_recipients: number
  source_task_id: number | null
  // Потоки, на которые семейство этой задачи уже переиздано — не даём выбрать
  // их повторно в модалке переиздания.
  published_intake_ids: number[]
  // ARG-159: обязательна ли задача для получения артефакта экспедиции.
  required_for_graduation: boolean
}

export interface TaskLibraryListOut {
  items: TaskLibraryItemOut[]
}

export interface TaskLibraryFilters {
  intakeId?: number | 'null' | null // 'null' — только кросс-потоковые
  type?: TaskType
  q?: string
  state?: 'published' | 'scheduled' | 'draft' | 'all'
}

export const taskLibraryKey = (filters?: TaskLibraryFilters) =>
  ['admin', 'tasks', filters ?? {}] as const

export function useAdminTaskLibrary(filters?: TaskLibraryFilters) {
  return useQuery({
    queryKey: taskLibraryKey(filters),
    queryFn: () => {
      const params = new URLSearchParams()
      if (filters?.intakeId != null) params.set('intake_id', String(filters.intakeId))
      if (filters?.type) params.set('type', filters.type)
      if (filters?.q) params.set('q', filters.q)
      if (filters?.state) params.set('state', filters.state)
      const qs = params.toString()
      return http.get<TaskLibraryListOut>(`/api/admin/tasks${qs ? `?${qs}` : ''}`)
    },
  })
}

export interface RepublishBody {
  intake_id: number
  deadline_at?: string | null
  publish_at?: string | null
  // undefined/не передано — скопировать тарифы источника; [] — снять ограничение.
  plan_ids?: number[]
}

// Переиздать задачу (клон без сдач) для другого потока — «База заданий».
export function useRepublishTask() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ taskId, ...body }: { taskId: number } & RepublishBody) =>
      http.post<TaskOut>(`/api/admin/tasks/${taskId}/republish`, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: tasksKey })
      qc.invalidateQueries({ queryKey: ADMIN_TASK_LIBRARY_PREFIX })
    },
  })
}
