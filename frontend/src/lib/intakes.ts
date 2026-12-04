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
