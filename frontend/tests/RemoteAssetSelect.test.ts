import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import RemoteAssetSelect from '../src/components/RemoteAssetSelect.vue'
import api from '../src/api/client'

vi.mock('../src/api/client', () => ({ default: { get: vi.fn() }, extractErrorMessage: () => '加载失败' }))
const get = vi.mocked(api.get)
const Select = defineComponent({
  name: 'ReviewSelectStub', props: ['value', 'options', 'loading', 'disabled'],
  emits: ['search', 'scroll', 'update:value', 'update:show'], template: '<div><slot name="empty" /></div>',
})
const setup = (props = {}) => mount(RemoteAssetSelect, {
  props: { value: null, entity: 'devices', ...props }, global: { stubs: { NSelect: Select, Select: Select } },
})
const page = (n: number) => ({ data: { items: Array.from({ length: 50 }, (_, i) => ({ id: (n - 1) * 50 + i + 1, hostname: `node-${(n - 1) * 50 + i + 1}` })), total: 250 } })

beforeEach(() => { get.mockReset() })
describe('remote relationship selection', () => {
  it('loads and selects objects beyond the former 200-row limit', async () => {
    get.mockImplementation(async (url, config) => {
      if (config) return page(config.params.page) as any
      const id = Number(url!.split('/').pop())
      return { data: { id, hostname: `node-${id}` } } as any
    })
    const wrapper = setup()
    await flushPromises()
    const select = wrapper.findComponent(Select)
    for (let n = 2; n <= 5; n++) {
      select.vm.$emit('scroll', { target: { scrollTop: 100, clientHeight: 100, scrollHeight: 200 } })
      await flushPromises()
    }
    expect(select.props('options')).toHaveLength(250)
    select.vm.$emit('update:value', 250)
    expect(wrapper.emitted('update:value')?.[0]).toEqual([250])
    expect(wrapper.emitted('selected')?.[0][0]).toMatchObject({ id: 250 })
  })

  it('discards a stale search response and preserves the selected item', async () => {
    let resolveOld!: (value: any) => void
    get.mockImplementation(async (url, config) => {
      if (url === '/devices/999') return { data: { id: 999, hostname: 'selected' } } as any
      if (config?.params.q === 'old') return new Promise(resolve => { resolveOld = resolve })
      return { data: { items: [{ id: 2, hostname: 'new' }], total: 1 } } as any
    })
    const wrapper = setup({ value: 999 })
    await flushPromises()
    const select = wrapper.findComponent(Select)
    select.vm.$emit('search', 'old')
    await flushPromises()
    select.vm.$emit('search', 'new')
    await flushPromises()
    resolveOld({ data: { items: [{ id: 1, hostname: 'old' }], total: 1 } })
    await flushPromises()
    expect(select.props('options').map((o: any) => o.value)).toEqual([999, 2])
  })

  it('loads parent NICs by device independently of the current table and excludes self', async () => {
    get.mockResolvedValue({ data: { items: [{ id: 5, name: 'self' }, { id: 6, name: 'bond0' }], total: 2 } })
    const wrapper = setup({ entity: 'nics', params: { device_id: 123 }, excludeIds: [5] })
    await flushPromises()
    expect(get).toHaveBeenCalledWith('/nics', { params: { device_id: 123, q: undefined, page: 1, page_size: 50 } })
    expect(wrapper.findComponent(Select).props('options')).toEqual([{ value: 6, label: 'bond0' }])
    wrapper.findComponent(Select).vm.$emit('update:value', null)
    expect(wrapper.emitted('update:value')?.[0]).toEqual([null])
  })

  it('shows failures and allows retrying when the selector opens', async () => {
    get.mockRejectedValueOnce(new Error('network')).mockResolvedValueOnce(page(1))
    const wrapper = setup()
    await flushPromises()
    expect(wrapper.text()).toContain('加载失败')
    const select = wrapper.findComponent(Select)
    select.vm.$emit('update:show', true)
    await flushPromises()
    expect(select.props('options')).toHaveLength(50)
  })

  it('distinguishes identically named devices and NICs by cluster labels', async () => {
    get.mockResolvedValueOnce({
      data: {
        items: [
          { id: 1, hostname: 'worker-01', cluster_names: ['k8s-a'], env: 'prod' },
          { id: 2, hostname: 'worker-01', cluster_names: ['k8s-b'], env: 'prod' },
          { id: 3, hostname: 'worker-01', cluster_names: [], env: 'prod' },
        ],
        total: 3,
      },
    })
    const devWrapper = setup({ entity: 'devices' })
    await flushPromises()
    expect(devWrapper.findComponent(Select).props('options')).toEqual([
      { value: 1, label: 'worker-01 (k8s-a · prod)' },
      { value: 2, label: 'worker-01 (k8s-b · prod)' },
      { value: 3, label: 'worker-01 (prod)' },
    ])

    get.mockResolvedValueOnce({
      data: {
        items: [
          { id: 11, name: 'eth0', device_hostname: 'worker-01', device_cluster_names: ['k8s-a'] },
          { id: 12, name: 'eth0', device_hostname: 'worker-01', device_cluster_names: ['k8s-b'] },
          { id: 13, name: 'eth0', device_hostname: 'worker-01', device_cluster_names: [] },
        ],
        total: 3,
      },
    })
    const nicWrapper = setup({ entity: 'nics' })
    await flushPromises()
    expect(nicWrapper.findComponent(Select).props('options')).toEqual([
      { value: 11, label: 'eth0 (worker-01 · k8s-a)' },
      { value: 12, label: 'eth0 (worker-01 · k8s-b)' },
      { value: 13, label: 'eth0 (worker-01)' },
    ])
  })
})
