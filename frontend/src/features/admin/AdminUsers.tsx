import { useState } from 'react'
import { activePlatformIntake } from '../../lib/intakes'
import {
  useAdminIntakes,
  useAdminUsers,
  useCreateUser,
  useDeleteUser,
  usePatchAdminUser,
} from '../../api/admin'
import { useAdminPlans } from '../../api/plans'
import { useAuth } from '../auth/AuthContext'
import { Modal } from '../../components/Overlay'
import { Button } from '../../components/Button'
import { Badge } from '../../components/Badge'
import { PageHeader } from '../../components/PageHeader'
import { groupByPlan } from '../../lib/planGroups'
import { toast } from '../../stores/toast'
import type { CreateUserResult } from '../../api/admin'
import type { AdminUserOut, IntakeOut } from '../../lib/types'
import styles from './admin.module.css'

/** `YYYY-MM-DD` → «2 июня 2026». Дата набора — календарная, без часовых поясов. */
function intakeDate(startsOn: string): string {
  return new Date(`${startsOn}T00:00:00`).toLocaleDateString('ru-RU', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
  })
}

export function AdminUsers() {
  const { data: intakes = [] } = useAdminIntakes()
  // Активный на платформе — последний уже начавшийся поток по дате МСК.
  const activeIntake: IntakeOut | undefined = activePlatformIntake(intakes)

  // null — фильтр не трогали: показываем активный набор. 'all' — все наборы.
  const [intakeFilter, setIntakeFilter] = useState<number | 'all' | null>(null)
  const selectedIntake: number | 'all' = intakeFilter ?? activeIntake?.id ?? 'all'

  const { data: users = [] } = useAdminUsers(
    selectedIntake === 'all' ? undefined : selectedIntake,
  )
  // Все тарифы (включая выключенные) — задают порядок групп внутри набора и
  // держат в списке участников тариф, который админ уже деактивировал.
  const { data: plans = [] } = useAdminPlans()
  const { user: me } = useAuth()
  const createUser = useCreateUser()
  const patchUser = usePatchAdminUser()
  const deleteUser = useDeleteUser()

  // Create user modal
  const [createOpen, setCreateOpen] = useState(false)
  const [username, setUsername] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [email, setEmail] = useState('')
  const [role, setRole] = useState<'participant' | 'admin'>('participant')
  const [newUserIntake, setNewUserIntake] = useState<number | null>(null)

  // OTP result modal
  const [otpResult, setOtpResult] = useState<CreateUserResult | null>(null)

  // Edit user modal
  const [editUser, setEditUser] = useState<AdminUserOut | null>(null)
  const [editCanCreate, setEditCanCreate] = useState(false)
  const [editCanCabin, setEditCanCabin] = useState(false)
  const [editCanReviewCabin, setEditCanReviewCabin] = useState(false)
  const [editObserver, setEditObserver] = useState(false)
  const [editNavigator, setEditNavigator] = useState(false)
  const [editDiaryPublic, setEditDiaryPublic] = useState(false)
  const [editRole, setEditRole] = useState<'participant' | 'admin'>('participant')
  const [editIntake, setEditIntake] = useState<number | null>(null)
  // Тариф задним числом (напр. понижение до самого дешёвого) — `null` = без тарифа.
  const [editPlanId, setEditPlanId] = useState<number | null>(null)

  // Группы: показываем либо один выбранный набор, либо все сразу (свежие сверху).
  // Пустой набор тоже виден — только что созданный ещё никого не содержит.
  const visibleIntakes = intakes.filter(
    (intake) => selectedIntake === 'all' || intake.id === selectedIntake,
  )
  const orphans = selectedIntake === 'all' ? users.filter((u) => u.intake_id === null) : []

  function handleCreateOpen() {
    setUsername('')
    setDisplayName('')
    setEmail('')
    setRole('participant')
    // По умолчанию заводим в тот набор, который сейчас на экране.
    setNewUserIntake(
      selectedIntake === 'all' ? (activeIntake?.id ?? null) : selectedIntake,
    )
    setCreateOpen(true)
  }

  function handleCreate() {
    if (!username.trim() || !displayName.trim() || newUserIntake === null) return
    createUser.mutate(
      {
        username: username.trim(),
        display_name: displayName.trim(),
        email: email.trim() || null,
        role,
        intake_id: newUserIntake,
      },
      {
        onSuccess: (result) => {
          setOtpResult(result)
          setCreateOpen(false)
          // Чтобы новый участник не «пропал» — переключаемся на его набор.
          setIntakeFilter(newUserIntake)
        },
        onError: (err: unknown) => {
          toast(err instanceof Error ? err.message : 'Ошибка', 'error')
        },
      },
    )
  }

  function handleEditOpen(user: AdminUserOut) {
    setEditUser(user)
    setEditCanCreate(user.can_create_groups)
    setEditCanCabin(user.can_access_cabin)
    setEditCanReviewCabin(user.can_view_cabin_entries)
    setEditObserver(user.is_observer)
    setEditNavigator(user.is_navigator)
    setEditDiaryPublic(user.diary_public)
    setEditRole(user.role as 'participant' | 'admin')
    setEditIntake(user.intake_id)
    setEditPlanId(user.plan_id)
  }

  function handleDelete() {
    if (!editUser) return
    if (!window.confirm(`Удалить пользователя ${editUser.display_name} (@${editUser.username})? Действие необратимо.`)) return
    deleteUser.mutate(editUser.id, {
      onSuccess: () => {
        toast('Пользователь удалён')
        setEditUser(null)
      },
      onError: (err: unknown) => {
        toast(err instanceof Error ? err.message : 'Ошибка', 'error')
      },
    })
  }

  function handleEditSave() {
    if (!editUser) return
    patchUser.mutate(
      {
        id: editUser.id,
        can_create_groups: editCanCreate,
        can_access_cabin: editCanCabin,
        can_view_cabin_entries: editRole !== 'admin' && editCanReviewCabin,
        // Наблюдатель и админ взаимоисключаемы — у админа флаг всегда снят.
        is_observer: editRole === 'admin' ? false : editObserver,
        // Навигатор имеет смысл только у админа — у участника флаг всегда снят.
        is_navigator: editRole === 'admin' ? editNavigator : false,
        // Публичный дневник имеет смысл только у админа — у участника флаг всегда снят.
        diary_public: editRole === 'admin' ? editDiaryPublic : false,
        role: editRole,
        // Набор отправляем только если он выбран — отвязать участника нельзя.
        ...(editIntake !== null ? { intake_id: editIntake } : {}),
        plan_id: editPlanId,
      },
      {
        onSuccess: () => {
          toast('Пользователь обновлён')
          setEditUser(null)
        },
        onError: (err: unknown) => {
          toast(err instanceof Error ? err.message : 'Ошибка', 'error')
        },
      },
    )
  }

  function renderUser(user: AdminUserOut) {
    return (
      <div key={user.id} className={styles.listItem}>
        <div className={styles.listItemMain}>
          <div>
            <div className={styles.listTitle}>{user.display_name}</div>
            <div className={styles.listMeta}>@{user.username}</div>
          </div>
          <Badge tone={user.role === 'admin' ? 'accent' : 'neutral'}>
            {user.is_observer
              ? 'наблюдатель'
              : user.role === 'admin'
                ? 'admin'
                : (user.plan_name ?? 'participant')}
          </Badge>
        </div>
        <div className={styles.listActions}>
          <Button variant="outline" onClick={() => handleEditOpen(user)}>
            Редактировать
          </Button>
        </div>
      </div>
    )
  }

  // Внутри набора участники идут не сплошным списком, а разбивкой по выбранному
  // тарифу (порядок групп — по цене, «Без тарифа» последней: там админы и те,
  // кого завели руками мимо воронки).
  function renderPlanGroups(list: AdminUserOut[]) {
    return (
      <div className={styles.planGroups}>
        {groupByPlan(list, plans, (u) => ({ id: u.plan_id, name: u.plan_name })).map((group) => (
          <div key={group.key}>
            <div className={styles.planGroupHead}>
              <span className={styles.planGroupTitle}>{group.label}</span>
              <span className={styles.planGroupCount}>{group.items.length}</span>
            </div>
            <div className={styles.list}>{group.items.map(renderUser)}</div>
          </div>
        ))}
      </div>
    )
  }

  return (
    <div className={styles.page}>
      <PageHeader title="Пользователи">
        <div className={styles.listActions}>
          <Button onClick={handleCreateOpen} disabled={intakes.length === 0}>
            Создать пользователя
          </Button>
        </div>
      </PageHeader>

      <div className={styles.formRow} style={{ maxWidth: 420 }}>
        <label htmlFor="intake_filter">Набор</label>
        <select
          id="intake_filter"
          className={styles.input}
          value={String(selectedIntake)}
          onChange={(e) =>
            setIntakeFilter(e.target.value === 'all' ? 'all' : Number(e.target.value))
          }
        >
          {intakes.map((intake) => (
            <option key={intake.id} value={intake.id}>
              {intakeDate(intake.starts_on)}
              {intake.id === activeIntake?.id ? ' — активный' : ''} ({intake.user_count})
            </option>
          ))}
          <option value="all">Все наборы</option>
        </select>
      </div>

      {intakes.length === 0 && (
        <p style={{ color: 'var(--text-secondary)' }}>
          Экспедиций пока нет — создайте первую в разделе «Экспедиции», чтобы заводить участников.
        </p>
      )}

      {visibleIntakes.map((intake) => {
        const groupUsers = users.filter((u) => u.intake_id === intake.id)
        return (
          <section key={intake.id}>
            <div className={styles.pageHeader} style={{ margin: 'var(--space-4) 0 var(--space-2)' }}>
              <h2 className={styles.sectionTitle} style={{ margin: 0 }}>
                Набор {intakeDate(intake.starts_on)} – {intakeDate(intake.ends_on)}
                {intake.id === activeIntake?.id ? ' — активный' : ''}
              </h2>
            </div>
            {groupUsers.length === 0 ? (
              <p style={{ color: 'var(--text-secondary)' }}>В этом наборе пока никого нет.</p>
            ) : (
              renderPlanGroups(groupUsers)
            )}
          </section>
        )
      })}

      {orphans.length > 0 && (
        <section>
          <h2 className={styles.sectionTitle}>Без набора</h2>
          {renderPlanGroups(orphans)}
        </section>
      )}

      {/* Create user modal */}
      {createOpen && (
        <Modal title="Новый пользователь" onClose={() => setCreateOpen(false)} closeOnBackdrop={false}>
          <div className={styles.form}>
            <div className={styles.formRow}>
              <label>Имя пользователя (username)*</label>
              <input
                className={styles.input}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="ivanov"
                autoFocus
              />
            </div>
            <div className={styles.formRow}>
              <label>Отображаемое имя*</label>
              <input
                className={styles.input}
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="Иван Иванов"
              />
            </div>
            <div className={styles.formRow}>
              <label>Email (необязательно)</label>
              <input
                className={styles.input}
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="ivan@example.com"
              />
            </div>
            <div className={styles.formRow}>
              <label htmlFor="new_user_intake">Набор*</label>
              <select
                id="new_user_intake"
                className={styles.input}
                value={newUserIntake ?? ''}
                onChange={(e) => setNewUserIntake(Number(e.target.value))}
              >
                {intakes.map((intake) => (
                  <option key={intake.id} value={intake.id}>
                    {intakeDate(intake.starts_on)}
                    {intake.id === activeIntake?.id ? ' — активный' : ''}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.formRow}>
              <label>Роль</label>
              <select
                className={styles.input}
                value={role}
                onChange={(e) => setRole(e.target.value as 'participant' | 'admin')}
              >
                <option value="participant">participant</option>
                <option value="admin">admin</option>
              </select>
            </div>
            <div className={styles.formActions}>
              <Button variant="outline" onClick={() => setCreateOpen(false)}>
                Отмена
              </Button>
              <Button
                onClick={handleCreate}
                disabled={
                  createUser.isPending ||
                  !username.trim() ||
                  !displayName.trim() ||
                  newUserIntake === null
                }
              >
                {createUser.isPending ? 'Создаём…' : 'Создать'}
              </Button>
            </div>
          </div>
        </Modal>
      )}

      {/* OTP result modal */}
      {otpResult && (
        <Modal title="Пользователь создан" onClose={() => setOtpResult(null)} closeOnBackdrop={false}>
          <div className={styles.form}>
            <p style={{ color: 'var(--text-secondary)', margin: 0 }}>
              Пользователь <strong>{otpResult.username}</strong> создан. Одноразовый пароль:
            </p>
            <div className={styles.oneTimePass}>{otpResult.one_time_password}</div>
            <div className={styles.copyRow}>
              <Button
                variant="outline"
                onClick={() => {
                  navigator.clipboard.writeText(otpResult.one_time_password)
                  toast('Скопировано')
                }}
              >
                Копировать
              </Button>
              <Button onClick={() => setOtpResult(null)}>Закрыть</Button>
            </div>
          </div>
        </Modal>
      )}

      {/* Edit user modal */}
      {editUser && (
        <Modal title={`Редактировать: ${editUser.display_name}`} onClose={() => setEditUser(null)} closeOnBackdrop={false}>
          <div className={styles.form}>
            <div className={styles.formRow}>
              <label htmlFor="edit_user_intake">Набор</label>
              <select
                id="edit_user_intake"
                className={styles.input}
                value={editIntake ?? ''}
                onChange={(e) =>
                  setEditIntake(e.target.value === '' ? null : Number(e.target.value))
                }
              >
                {editIntake === null && <option value="">Без набора</option>}
                {intakes.map((intake) => (
                  <option key={intake.id} value={intake.id}>
                    {intakeDate(intake.starts_on)}
                    {intake.id === activeIntake?.id ? ' — активный' : ''}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.formRow}>
              <label>Роль</label>
              <select
                className={styles.input}
                value={editRole}
                onChange={(e) => setEditRole(e.target.value as 'participant' | 'admin')}
              >
                <option value="participant">participant</option>
                <option value="admin">admin</option>
              </select>
            </div>
            {editRole !== 'admin' && (
              <div className={styles.formRow}>
                <label htmlFor="edit_user_plan">Тариф</label>
                <select
                  id="edit_user_plan"
                  className={styles.input}
                  value={editPlanId ?? ''}
                  onChange={(e) =>
                    setEditPlanId(e.target.value === '' ? null : Number(e.target.value))
                  }
                >
                  <option value="">Без тарифа</option>
                  {plans.map((plan) => (
                    <option key={plan.id} value={plan.id}>
                      {plan.name}
                    </option>
                  ))}
                </select>
                <p style={{ margin: 0, color: 'var(--text-secondary)', fontSize: 'var(--text-ui)' }}>
                  Смена задним числом — понижение сразу закрывает чужие дневники,
                  контакты и dm вне нового круга (при возврате тарифа dm вернутся
                  сами); уже сданные задачи остаются в истории. Из групповых
                  тариф-чатов участника придётся убрать вручную.
                </p>
              </div>
            )}
            <div className={styles.checkRow}>
              <input
                type="checkbox"
                id="can_create_groups"
                checked={editCanCreate}
                onChange={(e) => setEditCanCreate(e.target.checked)}
              />
              <label htmlFor="can_create_groups" style={{ color: 'var(--text-primary)', fontSize: 'var(--text-ui)' }}>
                Может создавать группы
              </label>
            </div>
            <div className={styles.checkRow}>
              <input
                type="checkbox"
                id="can_access_cabin"
                checked={editCanCabin}
                onChange={(e) => setEditCanCabin(e.target.checked)}
              />
              <label htmlFor="can_access_cabin" style={{ color: 'var(--text-primary)', fontSize: 'var(--text-ui)' }}>
                Доступ к разделу «Каюта»
              </label>
            </div>
            {editRole === 'admin' && (
              <div className={styles.checkRow}>
                <input
                  type="checkbox"
                  id="is_navigator"
                  checked={editNavigator}
                  onChange={(e) => setEditNavigator(e.target.checked)}
                />
                <label htmlFor="is_navigator" style={{ color: 'var(--text-primary)', fontSize: 'var(--text-ui)' }}>
                  Навигатор (виден и доступен для лички любому тарифу потока)
                </label>
              </div>
            )}
            {editRole !== 'admin' && (
              <div className={styles.checkRow}>
                <input type="checkbox" id="can_view_cabin_entries"
                  checked={editCanReviewCabin}
                  onChange={(e) => setEditCanReviewCabin(e.target.checked)} />
                <label htmlFor="can_view_cabin_entries">
                  Дать доступ к записям участников своего потока в каюте
                </label>
              </div>
            )}
            {editRole === 'admin' && (
              <div className={styles.checkRow}>
                <input
                  type="checkbox"
                  id="diary_public"
                  checked={editDiaryPublic}
                  onChange={(e) => setEditDiaryPublic(e.target.checked)}
                />
                <label htmlFor="diary_public" style={{ color: 'var(--text-primary)', fontSize: 'var(--text-ui)' }}>
                  Личный дневник виден участникам его потока
                </label>
              </div>
            )}
            <div className={styles.formActions}>
              {editUser.id !== me?.id && (
                <Button
                  variant="danger"
                  onClick={handleDelete}
                  disabled={deleteUser.isPending}
                  style={{ marginRight: 'auto' }}
                >
                  {deleteUser.isPending ? 'Удаляем…' : 'Удалить'}
                </Button>
              )}
              <Button variant="outline" onClick={() => setEditUser(null)}>
                Отмена
              </Button>
              <Button onClick={handleEditSave} disabled={patchUser.isPending}>
                {patchUser.isPending ? 'Сохраняем…' : 'Сохранить'}
              </Button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  )
}
