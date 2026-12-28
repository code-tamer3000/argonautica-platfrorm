/** Активная экспедиция платформы — последняя уже начавшаяся по дате МСК.
 * ends_on ограничивает работу участника, но не убирает завершённый поток из
 * дефолта админки. Будущие потоки доступны для ручного выбора; intake-бот
 * независимо использует максимальную starts_on, в том числе в будущем.
 */
export function activePlatformIntake<T extends { starts_on: string }>(
  intakes: readonly T[],
  now = new Date(),
): T | undefined {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Europe/Moscow',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(now)
  const part = (type: Intl.DateTimeFormatPartTypes) => parts.find((p) => p.type === type)!.value
  const today = `${part('year')}-${part('month')}-${part('day')}`
  return intakes.reduce<T | undefined>((active, intake) => {
    if (intake.starts_on > today) return active
    return !active || intake.starts_on > active.starts_on ? intake : active
  }, undefined)
}

/** `YYYY-MM-DD` → «2 июня 2026». Дата экспедиции — календарная, без часовых поясов. */
export function intakeDate(startsOn: string): string {
  return new Date(`${startsOn}T00:00:00`).toLocaleDateString('ru-RU', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
  }).replace(/\s*г\.$/, '')
}

type IntakeLabelFields = { name?: string | null; starts_on: string }

export function intakeTitle(intake: IntakeLabelFields): string {
  const name = intake.name?.trim()
  if (!name) return `Экспедиция от ${intakeDate(intake.starts_on)}`
  return /^экспедиция(?:\s|$)/iu.test(name) ? name : `Экспедиция «${name}»`
}

export function intakeLabel(intake: IntakeLabelFields & { ends_on: string }): string {
  const title = intakeTitle(intake)
  const end = intakeDate(intake.ends_on)
  return intake.name?.trim()
    ? `${title} — ${intakeDate(intake.starts_on)} – ${end}`
    : `${title} – ${end}`
}

export function compactIntakeLabel(intake: IntakeLabelFields & { ends_on: string }): string {
  const format = (iso: string, year: boolean) => {
    const [y, m, d] = iso.split('-')
    return year ? `${d}.${m}.${y.slice(-2)}` : `${d}.${m}`
  }
  const differentYears = intake.starts_on.slice(0, 4) !== intake.ends_on.slice(0, 4)
  const dates = `${format(intake.starts_on, differentYears)}–${format(intake.ends_on, true)}`
  return intake.name?.trim() ? `${intake.name.trim()} · ${dates}` : dates
}
