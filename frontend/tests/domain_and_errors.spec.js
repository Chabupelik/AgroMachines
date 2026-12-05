import { describe, expect, it } from 'vitest'

import { ROLES } from '@/constants/roles'
import { leadDomain } from '@/domain/lead.domain'
import { userDomain } from '@/domain/user.domain'
import { mapApiError } from '@/utils/apiErrors'

describe('leadDomain', () => {
  it('validates callback form inputs', () => {
    expect(leadDomain.validateForm('   ', '+79991112233', true).isValid).toBe(false)
    expect(leadDomain.validateForm('Иван', '   ', true).isValid).toBe(false)
    expect(leadDomain.validateForm('Иван', '+79991112233', false).isValid).toBe(false)
    expect(leadDomain.validateForm('Иван', '+79991112233', true)).toEqual({
      isValid: true,
      error: null,
    })
  })

  it('checks take and complete permissions by status and role', () => {
    expect(leadDomain.canTakeInProgress({ status: 'NEW', processed_by: null })).toBe(true)
    expect(leadDomain.canTakeInProgress({ status: 'NEW', processed_by: 'mgr' })).toBe(false)
    expect(leadDomain.canTakeInProgress({ status: 'IN_PROGRESS', processed_by: null })).toBe(false)

    const inProgress = { status: 'IN_PROGRESS', processed_by: 'mgr1' }
    expect(leadDomain.canComplete(inProgress, 'mgr1', ROLES.MANAGER)).toBe(true)
    expect(leadDomain.canComplete(inProgress, 'mgr2', ROLES.MANAGER)).toBe(false)
    expect(leadDomain.canComplete(inProgress, 'root', ROLES.SUPERADMIN)).toBe(true)
    expect(leadDomain.canComplete({ status: 'NEW', processed_by: null }, 'root', ROLES.SUPERADMIN)).toBe(false)
  })
})

describe('userDomain', () => {
  it('validates user creation and edit forms', () => {
    expect(userDomain.validateForm('', '123456', ROLES.MANAGER).isValid).toBe(false)
    expect(userDomain.validateForm('bad-name!', '123456', ROLES.MANAGER).isValid).toBe(false)
    expect(userDomain.validateForm('ab', '123456', ROLES.MANAGER).isValid).toBe(false)
    expect(userDomain.validateForm('valid_user', '123', ROLES.MANAGER, false).isValid).toBe(false)
    expect(userDomain.validateForm('valid_user', '123456', '', false).isValid).toBe(false)

    expect(userDomain.validateForm('valid_user', '123456', ROLES.EDITOR, false)).toEqual({
      isValid: true,
      error: null,
    })
    expect(userDomain.validateForm('valid_user', '', ROLES.EDITOR, true)).toEqual({
      isValid: true,
      error: null,
    })
    expect(userDomain.validateForm('valid_user', '123', ROLES.EDITOR, true).isValid).toBe(false)
  })

  it('protects superadmin and self-deletion rules', () => {
    const me = { id: '1', role: ROLES.SUPERADMIN }
    const otherSuper = { id: '2', role: ROLES.SUPERADMIN }
    const manager = { id: '3', role: ROLES.MANAGER }

    expect(userDomain.canEditUser(manager, null)).toBe(false)
    expect(userDomain.canEditUser(me, me)).toBe(true)
    expect(userDomain.canEditUser(otherSuper, me)).toBe(false)
    expect(userDomain.canEditUser(manager, me)).toBe(true)

    expect(userDomain.canDeleteUser(manager, null)).toBe(false)
    expect(userDomain.canDeleteUser(me, me)).toBe(false)
    expect(userDomain.canDeleteUser(otherSuper, me)).toBe(false)
    expect(userDomain.canDeleteUser(manager, me)).toBe(true)
  })
})

describe('mapApiError', () => {
  it('maps network and HTTP status codes to Russian messages', () => {
    expect(mapApiError({})).toContain('Сеть недоступна')
    expect(mapApiError({ response: { status: 401 } })).toContain('сессия истекла')
    expect(mapApiError({ response: { status: 403 } })).toContain('Недостаточно прав')
    expect(mapApiError({ response: { status: 404 } })).toContain('не найдены')
    expect(mapApiError({ response: { status: 429 } })).toContain('Слишком много запросов')
    expect(mapApiError({ response: { status: 409, data: { message: 'Дубль' } } })).toBe('Дубль')
    expect(mapApiError({ response: { status: 409, data: {} } })).toContain('Конфликт данных')
    expect(mapApiError({ response: { status: 500, data: {} } })).toContain('непредвиденная ошибка')
  })
})
