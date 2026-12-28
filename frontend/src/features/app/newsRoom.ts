import type { RoomOut } from '../../lib/types'

export function findNewsRoom(rooms: RoomOut[] | undefined, isAdmin: boolean, currentIntakeId: number | null) {
  if (isAdmin && currentIntakeId != null) {
    return rooms?.find((room) => room.is_news && room.intake_id === currentIntakeId)
  }
  return rooms?.find((room) => room.is_news)
}
