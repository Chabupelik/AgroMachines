import axios from 'axios'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ROLES } from '@/constants/roles'
import { ROUTE_NAMES } from '@/constants/routes'
import { authGuard } from '@/guards/auth.guard'
import { roleGuard } from '@/guards/role.guard'
import api from '@/services/api'
import { useAuthStore } from '@/stores/auth.store'

function makeFakeJwt(payload) {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }))
  const body = btoa(JSON.stringify(payload))
  return `${header}.${body}.signature`
}

describe('authStore and route guards', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.restoreAllMocks()
  })

  it('manages session state and localStorage username', () => {
    const store = useAuthStore()
    expect(store.isAuthenticated).toBe(false)
    expect(store.userRole).toBeNull()

    store.setSession('access-123', { id: 'u1', username: 'ivan', role: ROLES.ADMIN })
    expect(store.isAuthenticated).toBe(true)
    expect(store.userRole).toBe(ROLES.ADMIN)
    expect(localStorage.getItem('agro_username')).toBe('ivan')

    store.clearSession()
    expect(store.isAuthenticated).toBe(false)
    expect(store.userRole).toBeNull()
    expect(localStorage.getItem('agro_username')).toBeNull()
  })

  it('restores session via refresh endpoint and clears on failure', async () => {
    const store = useAuthStore()
    localStorage.setItem('agro_username', 'agro_mgr')
    const jwt = makeFakeJwt({ sub: 'uuid-1', role: ROLES.MANAGER })

    const postSpy = vi.spyOn(axios, 'post').mockResolvedValueOnce({
      data: { access_token: jwt },
    })

    await store.checkPersistedSession()
    expect(postSpy).toHaveBeenCalledTimes(1)
    expect(store.accessToken).toBe(jwt)
    expect(store.user).toEqual({
      id: 'uuid-1',
      username: 'agro_mgr',
      role: ROLES.MANAGER,
    })

    vi.spyOn(axios, 'post').mockRejectedValueOnce(new Error('401'))
    await expect(store.checkPersistedSession()).rejects.toThrow('401')
    expect(store.isAuthenticated).toBe(false)
  })

  it('enforces authGuard and roleGuard navigation rules', async () => {
    const store = useAuthStore()
    vi.spyOn(axios, 'post').mockRejectedValueOnce(new Error('No session'))

    const redirected = await authGuard({ meta: { requiresAuth: true } })
    expect(store.isInitialized).toBe(true)
    expect(redirected).toEqual({ name: ROUTE_NAMES.LOGIN })

    const publicAllowed = await authGuard({ meta: { requiresAuth: false } })
    expect(publicAllowed).toBeUndefined()

    store.setSession('tok', { id: 'u2', username: 'editor', role: ROLES.EDITOR })
    expect(roleGuard({ meta: { roles: [ROLES.SUPERADMIN, ROLES.EDITOR] } })).toBe(true)
    expect(roleGuard({ meta: { roles: [ROLES.SUPERADMIN] } })).toEqual({
      name: ROUTE_NAMES.FORBIDDEN,
    })
    expect(roleGuard({ meta: {} })).toBe(true)
  })

  it('attaches bearer token and refreshes concurrent 401 requests once', async () => {
    const store = useAuthStore()
    const oldJwt = makeFakeJwt({ sub: 'u1', role: ROLES.ADMIN })
    const newJwt = makeFakeJwt({ sub: 'u1', role: ROLES.ADMIN, v: 2 })
    store.setSession(oldJwt, { id: 'u1', username: 'admin', role: ROLES.ADMIN })

    const refreshSpy = vi.spyOn(axios, 'post').mockResolvedValueOnce({
      data: { access_token: newJwt },
    })

    let callCount = 0
    api.defaults.adapter = async (reqConfig) => {
      callCount += 1
      if (reqConfig.headers.Authorization === `Bearer ${oldJwt}`) {
        return Promise.reject({
          config: reqConfig,
          response: { status: 401, data: {} },
        })
      }
      return {
        data: { ok: true, auth: reqConfig.headers.Authorization },
        status: 200,
        statusText: 'OK',
        headers: {},
        config: reqConfig,
      }
    }

    const [res1, res2] = await Promise.all([
      api.get('/api/v1/leads/'),
      api.get('/api/v1/machines/'),
    ])

    expect(refreshSpy).toHaveBeenCalledTimes(1)
    expect(callCount).toBe(4)
    expect(res1.data.auth).toBe(`Bearer ${newJwt}`)
    expect(res2.data.auth).toBe(`Bearer ${newJwt}`)
    expect(store.accessToken).toBe(newJwt)
  })
})
