import type { RoomOut } from '../../lib/types'

export function findNewsRoom(rooms: RoomOut[] | undefined, isAdmin: boolean, currentIntakeId: number | null) {
  const preferred = isAdmin && currentIntakeId != null
    ? rooms?.find((room) => room.is_news && room.intake_id === currentIntakeId)
    : undefined
  return preferred ?? rooms?.find((room) => room.is_news)
}
