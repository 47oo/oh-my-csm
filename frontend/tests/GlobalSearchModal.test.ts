import { mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import GlobalSearchModal from '../src/components/GlobalSearchModal.vue'
import { searchApi } from '../src/api/m3'

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('naive-ui', () => ({ useMessage: () => ({ error: vi.fn() }) }))
vi.mock('../src/api/m3', () => ({ searchApi: { query: vi.fn() } }))
vi.mock('../src/api/client', () => ({ extractErrorMessage: vi.fn() }))
vi.mock('../src/components/AssetDetailDrawer.vue', () => ({
  default: { props: ['entityId', 'entityType', 'show'], template: '<aside :data-id="entityId" />' },
}))

afterEach(() => vi.useRealTimers())

it('distinguishes identically named hits, collapses extra clusters and opens the selected ID', async () => {
  vi.useFakeTimers()
  const cluster = (id: number, name: string, env: string | null = null) => ({ id, name, env })
  const groups = [
    { entity_type: 'device', label: '设备', items: [
      { id: 1, entity_type: 'device', title: 'node', clusters: [cluster(1, 'app', 'prod'), cluster(2, '灾备'), cluster(3, '预发')] },
      { id: 2, entity_type: 'device', title: 'node', clusters: [cluster(4, 'app', 'test')], subtitle: '机柜 A', group_name: '运维组' },
      { id: 3, entity_type: 'device', title: 'node-3', clusters: [] },
    ] },
    { entity_type: 'subnet', label: '网段', items: [
      { id: 1, entity_type: 'subnet', title: '10.0.0.0/24', clusters: [cluster(1, 'app', 'prod')] },
    ] },
  ]
  vi.mocked(searchApi.query).mockResolvedValue({ data: { groups } } as any)
  const wrapper = mount(GlobalSearchModal, {
    props: { show: true },
    global: { stubs: {
      NModal: { template: '<section><slot /></section>' },
      NSpin: { template: '<main><slot /></main>' },
      NInput: { template: '<input @input="$emit(\'update:value\', $event.target.value)" />' },
      NTag: { template: '<span><slot /></span>' },
      NTooltip: { template: '<div><slot name="trigger" /><output><slot /></output></div>' },
      NEmpty: true,
    } },
  })
  await wrapper.get('input').setValue('node')
  await vi.advanceTimersByTimeAsync(250)
  const rows = wrapper.findAll('.cursor-pointer')
  expect(rows[0].get('.inline-flex').findAll('span').map(tag => tag.text())).toEqual(['集群', 'app（prod）', '灾备', '+1'])
  expect(rows[0].get('output').text()).toBe('app（prod）、灾备、预发')
  for (const label of ['node', '集群app（test）', '机柜 A', '运维组']) expect(rows[1].text()).toContain(label)
  expect(rows[2].text()).not.toContain('集群')
  expect(rows[3].text()).toContain('关联集群app（prod）')
  await rows[1].get('.inline-flex').trigger('click')
  expect(wrapper.get('aside').attributes('data-id')).toBe('2')
  expect(wrapper.emitted('update:show')).toEqual([[false]])
  wrapper.unmount()
})
