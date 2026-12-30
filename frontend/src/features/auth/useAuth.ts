import { createContext, useContext } from 'react'

import type { LoginCredentials } from '@/types/auth'
import type { User } from '@/types/user'

export type AuthContextValue = {
  user: User | undefined
  isAuthenticated: boolean
  isLoading: boolean
  login: (credentials: LoginCredentials) => Promise<void>
  /** Resolves either way; check logoutFailed. */
  logout: () => Promise<void>
  /** Not part of isLoading, which replaces the page: the user may yet stay on it. */
  isLoggingOut: boolean
  /** The server didn't confirm the last sign-out, so the session is still alive. */
  logoutFailed: boolean
}

export const AuthContext = createContext<AuthContextValue | null>(null)

export function useAuth(): AuthContextValue {
  const context = useContext(AuthContext)
  if (!context) {
    throw new Error('useAuth must be used within AuthProvider')
  }
  return context
}
