import { useUiStore } from '../../stores/ui'
import { useAuth } from '../auth/AuthContext'

export function useNotificationIntake(): number | null {
  const { user } = useAuth()
  const intakeId = useUiStore((state) => state.adminCurrentIntakeId)
  return user?.role === 'admin' ? intakeId : null
}
