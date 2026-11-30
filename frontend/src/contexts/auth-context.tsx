"use client"

import {
  createContext,
  useContext,
  useState,
  useEffect,
  useCallback,
  useRef,
} from "react"
import { useRouter } from "next/navigation"
import { useTranslations } from "next-intl"
import { toast } from "sonner"
import { authApi, setAuthFailureCallback } from "@/lib/api"
import {
  ACCESS_TOKEN_KEY,
  REFRESH_TOKEN_KEY,
  USER_KEY,
  getApiBaseUrl,
} from "@/lib/constants"
import { providerLogoutUrl, sessionIsNotRenewed, usesIdentityProvider } from "@/lib/sso"
import type { UserInfo, TokenResponse, LoginRequest, LoginWithCodeRequest, RegisterRequest } from "@/types/auth"

/** Decode JWT payload and return the `exp` field in milliseconds, or null on failure. */
function getTokenExpiry(token: string): number | null {
  try {
    const payload = JSON.parse(atob(token.split('.')[1]))
    return payload.exp ? payload.exp * 1000 : null
  } catch {
    return null
  }
}

/** Returned by login() when the server requires a 2FA challenge. */
export interface TwoFactorChallenge {
  requires2fa: true
  tempToken: string
}

interface AuthContextValue {
  user: UserInfo | null
  isLoading: boolean
  meLoaded: boolean   // true once /api/auth/me has responded with fresh server data
  login: (body: LoginRequest) => Promise<TwoFactorChallenge | void>
  loginWithCode: (body: LoginWithCodeRequest) => Promise<TwoFactorChallenge | void>
  /** Sign in with a directory (LDAP) username and password at one identity provider. */
  loginWithDirectory: (
    providerId: string,
    username: string,
    password: string,
  ) => Promise<TwoFactorChallenge | void>
  register: (body: RegisterRequest) => Promise<void>
  verify2fa: (tempToken: string, code: string) => Promise<void>
  logout: () => void
  updateUser: (partial: Partial<UserInfo>) => void
}

const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<UserInfo | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [meLoaded, setMeLoaded] = useState(false)
  const refreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const router = useRouter()
  const tError = useTranslations("errors")

  const clearAuth = useCallback(() => {
    localStorage.removeItem(ACCESS_TOKEN_KEY)
    localStorage.removeItem(REFRESH_TOKEN_KEY)
    localStorage.removeItem(USER_KEY)
    setUser(null)
    if (refreshTimerRef.current) {
      clearTimeout(refreshTimerRef.current)
      refreshTimerRef.current = null
    }
  }, [])

  const saveTokens = useCallback(
    (accessToken: string, refreshToken: string, userInfo: UserInfo) => {
      localStorage.setItem(ACCESS_TOKEN_KEY, accessToken)
      localStorage.setItem(REFRESH_TOKEN_KEY, refreshToken)
      localStorage.setItem(USER_KEY, JSON.stringify(userInfo))
      setUser(userInfo)
    },
    [],
  )

  const scheduleRefresh = useCallback(
    (expiresIn: number) => {
      if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current)
      // Refresh 5 min before expiry, minimum 60s
      const delay = Math.max((expiresIn - 300) * 1000, 60_000)
      refreshTimerRef.current = setTimeout(async () => {
        const rt = localStorage.getItem(REFRESH_TOKEN_KEY)
        if (!rt) return
        // A provider session runs to the end of its access token; the first
        // request after that is answered 401 and leads to the sign-in page.
        if (sessionIsNotRenewed(rt)) return
        try {
          const data = await authApi.refresh(rt)
          saveTokens(data.access_token, data.refresh_token, data.user)
          scheduleRefresh(data.expires_in)
        } catch {
          clearAuth()
          const currentPath = window.location.pathname + window.location.search
          const redirectParam = currentPath && currentPath !== "/" ? `?redirect=${encodeURIComponent(currentPath)}` : ""
          router.replace(`/login${redirectParam}`)
        }
      }, delay)
    },
    [saveTokens, clearAuth, router],
  )

  // Sync preferred_language → NEXT_LOCALE cookie for next-intl
  const syncLocaleCookie = useCallback((lang: string | undefined) => {
    if (!lang || lang === "auto") {
      document.cookie = "NEXT_LOCALE=; path=/; max-age=0"
    } else {
      document.cookie = `NEXT_LOCALE=${lang}; path=/; max-age=${60 * 60 * 24 * 365}`
    }
  }, [])

  // Register auth failure callback for api.ts
  useEffect(() => {
    setAuthFailureCallback(() => {
      clearAuth()
      toast.error(tError("session_expired"))
      // Carry current path (including query string) so login page can redirect back after re-auth
      const currentPath = window.location.pathname + window.location.search
      const redirectParam = currentPath && currentPath !== "/" ? `?redirect=${encodeURIComponent(currentPath)}` : ""
      router.replace(`/login${redirectParam}`)
    })
    return () => setAuthFailureCallback(null)
  }, [clearAuth, router, tError])

  // Fetch fresh user data from /me and mark meLoaded — called after login and on mount
  const refreshMe = useCallback(() => {
    authApi.me().then((fresh) => {
      setUser(fresh)
      localStorage.setItem(USER_KEY, JSON.stringify(fresh))
      syncLocaleCookie(fresh.preferred_language)
    }).catch(() => {/* LS snapshot remains valid */}).finally(() => {
      setMeLoaded(true)
    })
  }, [syncLocaleCookie])

  // Initial token check on mount
  useEffect(() => {
    // The embedded chat runs on its embed token only: a sign-in stored for
    // the site is neither read nor refreshed there.
    if (window.location.pathname.startsWith("/embed/")) {
      setIsLoading(false)
      return
    }
    const token = localStorage.getItem(ACCESS_TOKEN_KEY)
    const savedUser = localStorage.getItem(USER_KEY)
    if (token && savedUser) {
      try {
        const parsed = JSON.parse(savedUser) as UserInfo
        setUser(parsed)
        syncLocaleCookie(parsed.preferred_language)
        const expiry = getTokenExpiry(token)
        const expiresIn = expiry
          ? Math.max(Math.floor((expiry - Date.now()) / 1000), 0)
          : 7200 // fallback to 2h if JWT has no exp
        scheduleRefresh(expiresIn)
        refreshMe()
      } catch {
        clearAuth()
      }
    }
    setIsLoading(false)
    return () => {
      if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current)
    }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  const login = useCallback(
    async (body: LoginRequest): Promise<TwoFactorChallenge | void> => {
      const data = await authApi.login(body) as TokenResponse & { requires_2fa?: boolean; temp_token?: string }
      // If server indicates 2FA is required, return the challenge instead of proceeding
      if (data.requires_2fa && data.temp_token) {
        return { requires2fa: true, tempToken: data.temp_token }
      }
      saveTokens(data.access_token, data.refresh_token, data.user)
      syncLocaleCookie(data.user.preferred_language)
      scheduleRefresh(data.expires_in)
      refreshMe()
    },
    [saveTokens, syncLocaleCookie, scheduleRefresh, refreshMe],
  )

  const loginWithCode = useCallback(
    async (body: LoginWithCodeRequest): Promise<TwoFactorChallenge | void> => {
      const data = await authApi.loginWithCode(body) as TokenResponse & { requires_2fa?: boolean; temp_token?: string }
      if (data.requires_2fa && data.temp_token) {
        return { requires2fa: true, tempToken: data.temp_token }
      }
      saveTokens(data.access_token, data.refresh_token, data.user)
      syncLocaleCookie(data.user.preferred_language)
      scheduleRefresh(data.expires_in)
      refreshMe()
    },
    [saveTokens, syncLocaleCookie, scheduleRefresh, refreshMe],
  )

  const loginWithDirectory = useCallback(
    async (providerId: string, username: string, password: string): Promise<TwoFactorChallenge | void> => {
      const data = await authApi.loginWithDirectory(providerId, { username, password }) as TokenResponse & { requires_2fa?: boolean; temp_token?: string }
      if (data.requires_2fa && data.temp_token) {
        return { requires2fa: true, tempToken: data.temp_token }
      }
      saveTokens(data.access_token, data.refresh_token, data.user)
      syncLocaleCookie(data.user.preferred_language)
      scheduleRefresh(data.expires_in)
      refreshMe()
    },
    [saveTokens, syncLocaleCookie, scheduleRefresh, refreshMe],
  )

  const register = useCallback(
    async (body: RegisterRequest) => {
      const data = await authApi.register(body)
      saveTokens(data.access_token, data.refresh_token, data.user)
      syncLocaleCookie(data.user.preferred_language)
      scheduleRefresh(data.expires_in)
      refreshMe()
    },
    [saveTokens, syncLocaleCookie, scheduleRefresh, refreshMe],
  )

  const verify2fa = useCallback(
    async (tempToken: string, code: string) => {
      const data = await authApi.verify2fa({ temp_token: tempToken, code })
      saveTokens(data.access_token, data.refresh_token, data.user)
      syncLocaleCookie(data.user.preferred_language)
      scheduleRefresh(data.expires_in)
      refreshMe()
    },
    [saveTokens, syncLocaleCookie, scheduleRefresh, refreshMe],
  )

  const updateUser = useCallback(
    (partial: Partial<UserInfo>) => {
      setUser((prev) => {
        if (!prev) return prev
        const updated = { ...prev, ...partial }
        localStorage.setItem(USER_KEY, JSON.stringify(updated))
        return updated
      })
    },
    [],
  )

  const logout = useCallback(() => {
    if (!usesIdentityProvider(user)) {
      clearAuth()
      router.replace("/login")
      return
    }
    // The account signs in through an identity provider: the server ends
    // the session and says where the provider's own session ends. A plain
    // fetch, so that a session that is already gone still signs out here.
    const token = localStorage.getItem(ACCESS_TOKEN_KEY)
    fetch(`${getApiBaseUrl()}/api/auth/sso/logout`, {
      method: "POST",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    })
      .then((res) => (res.ok ? res.json() : null))
      .catch(() => null)
      .then((answer) => {
        const url = providerLogoutUrl(answer)
        clearAuth()
        if (url) window.location.href = url
        else router.replace("/login")
      })
  }, [clearAuth, router, user])

  return (
    <AuthContext.Provider value={{ user, isLoading, meLoaded, login, loginWithCode, loginWithDirectory, register, verify2fa, logout, updateUser }}>
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error("useAuth must be used within AuthProvider")
  return ctx
}
