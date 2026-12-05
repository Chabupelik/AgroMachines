import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import LeadForm from '@/components/forms/LeadForm.vue'
import MachineCard from '@/components/public/MachineCard.vue'
import StatusBadge from '@/components/admin/StatusBadge.vue'
import Pagination from '@/components/ui/Pagination.vue'
import { useModal } from '@/composables/useModal'
import { usePagination } from '@/composables/usePagination'
import { leadsApi } from '@/services/leads.api'
import { useUiStore } from '@/stores/ui.store'

describe('composables and UI components', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.restoreAllMocks()
  })

  it('updates pagination and modal composables', () => {
    const pager = usePagination(20)
    expect(pager.limit.value).toBe(20)
    expect(pager.offset.value).toBe(0)
    pager.setTotal(45)
    pager.changePage(20)
    expect(pager.total.value).toBe(45)
    expect(pager.offset.value).toBe(20)
    pager.resetPagination()
    expect(pager.total.value).toBe(0)
    expect(pager.offset.value).toBe(0)

    const modal = useModal()
    expect(modal.isVisible.value).toBe(false)
    modal.open()
    expect(modal.isVisible.value).toBe(true)
    modal.toggle()
    expect(modal.isVisible.value).toBe(false)
    modal.close()
    expect(modal.isVisible.value).toBe(false)
  })

  it('renders StatusBadge labels for lead statuses', () => {
    expect(mount(StatusBadge, { props: { status: 'NEW' } }).text()).toBe('Новая')
    expect(mount(StatusBadge, { props: { status: 'IN_PROGRESS' } }).text()).toBe('В работе')
    expect(mount(StatusBadge, { props: { status: 'DONE' } }).text()).toBe('Завершена')
    expect(mount(StatusBadge, { props: { status: 'CUSTOM' } }).text()).toBe('CUSTOM')
  })

  it('handles Pagination boundaries and change events', async () => {
    const hidden = mount(Pagination, { props: { total: 10, limit: 10, offset: 0 } })
    expect(hidden.find('button').exists()).toBe(false)

    const wrapper = mount(Pagination, { props: { total: 35, limit: 10, offset: 10 } })
    expect(wrapper.text()).toContain('стр. 2 из 4')

    const buttons = wrapper.findAll('button')
    expect(buttons[0].attributes('disabled')).toBeUndefined()
    expect(buttons[1].attributes('disabled')).toBeUndefined()

    await buttons[0].trigger('click')
    await buttons[1].trigger('click')
    expect(wrapper.emitted('change')).toEqual([[0], [20]])
  })

  it('validates and submits LeadForm with Turnstile callback', async () => {
    let captchaCallback = null
    window.turnstile = {
      render: vi.fn((_el, opts) => {
        captchaCallback = opts.callback
        return 'widget-1'
      }),
      reset: vi.fn(),
      remove: vi.fn(),
    }

    const createLeadSpy = vi.spyOn(leadsApi, 'createLead').mockResolvedValueOnce({
      status: 'ok',
      data: { id: 1 },
    })

    const wrapper = mount(LeadForm, {
      global: {
        stubs: {
          RouterLink: { template: '<a><slot /></a>' },
        },
      },
    })

    const uiStore = useUiStore()
    await wrapper.find('form').trigger('submit')
    expect(wrapper.text()).toContain('Пожалуйста, введите ваше имя.')
    expect(createLeadSpy).not.toHaveBeenCalled()

    const inputs = wrapper.findAll('input')
    await inputs[0].setValue('Иван Петров')
    await inputs[1].setValue('+79991234567')
    await inputs[2].setValue(true)

    // Captcha token not yet passed -> error toast
    await wrapper.find('form').trigger('submit')
    expect(uiStore.toasts.at(-1)?.type).toBe('error')

    // Trigger Turnstile callback and submit
    captchaCallback('turnstile-ok-token')
    await wrapper.find('form').trigger('submit')
    await Promise.resolve()

    expect(createLeadSpy).toHaveBeenCalledWith('Иван Петров', '+79991234567', 'turnstile-ok-token')
    expect(uiStore.toasts.at(-1)?.type).toBe('success')
    expect(window.turnstile.reset).toHaveBeenCalledWith('widget-1')

    wrapper.unmount()
    expect(window.turnstile.remove).toHaveBeenCalledWith('widget-1')
  })

  it('renders MachineCard transliterated slug, availability, and price', () => {
    const available = mount(MachineCard, {
      props: {
        machine: {
          id: 7,
          title: 'Трактор К-744!',
          description: 'Мощный трактор',
          price: 1250000,
          is_available: true,
          image_urls: ['/media/1.webp'],
        },
      },
      global: {
        stubs: {
          RouterLink: {
            props: ['to'],
            template: '<a :data-to="to"><slot /></a>',
          },
        },
      },
    })

    expect(available.find('a').attributes('data-to')).toBe('/machines/7-traktor-k-744')
    expect(available.text()).toContain('В наличии')
    expect(available.text()).toContain('₽')
    expect(available.find('img').attributes('src')).toBe('/media/1.webp')

    const onOrder = mount(MachineCard, {
      props: {
        machine: {
          id: 8,
          title: '!!!',
          description: '',
          price: null,
          is_available: false,
          image_urls: [],
        },
      },
      global: {
        stubs: {
          RouterLink: {
            props: ['to'],
            template: '<a :data-to="to"><slot /></a>',
          },
        },
      },
    })

    expect(onOrder.find('a').attributes('data-to')).toBe('/machines/8-model')
    expect(onOrder.text()).toContain('Под заказ')
    expect(onOrder.text()).toContain('По запросу')
  })
})
