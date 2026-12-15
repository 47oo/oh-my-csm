import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import DashboardView from '../src/views/DashboardView.vue'
import MappingRiskCards from '../src/components/MappingRiskCards.vue'

vi.mock('naive-ui', () => ({ useMessage: () => ({ error: vi.fn() }) }))
vi.mock('../src/stores/auth', () => ({ useAuthStore: () => ({}) }))
vi.mock('../src/api/client', () => ({ extractErrorMessage: vi.fn() }))
vi.mock('../src/components/AssetDetailDrawer.vue', () => ({
  default: { props: ['entityType'], template: '<aside :data-type="entityType" />' },
}))
vi.mock('../src/api/m3', () => ({
  enhancedDashboardApi: {
    summary: async () => ({ data: {
      port_mapping_risk_counts: { any_risk: 23, wildcard_any: 17 },
      standalone_group_risk_counts: { any_risk: 2, wildcard_any: 2 },
      port_mapping_risks: [
        { id: 1, entity_type: 'port_mapping', name: 'app', protocol: 'tcp' },
        { id: 1, entity_type: 'whitelist_group', name: 'office', protocol: 'group' },
      ],
    } }),
  },
}))

it('routes each dashboard risk count and detail to the right entity even for identical IDs', async () => {
  const push = vi.fn()
  const wrapper = mount(DashboardView, {
    global: {
      mocks: { $router: { push } },
      stubs: {
        NCard: { template: '<article><slot /></article>' },
        NTag: true, NButton: true, NDataTable: true, NEmpty: true,
        NGrid: true, NGi: true, NProgress: true, NSpin: true, NStatistic: true,
      },
    },
  })
  await flushPromises()
  const [mapping, standalone] = wrapper.findAllComponents(MappingRiskCards)
  expect(mapping.props('counts')).toEqual({ any_risk: 21, wildcard_any: 15 })
  expect(standalone.props('counts')).toEqual({ any_risk: 2, wildcard_any: 2 })
  await mapping.findAll('button')[1].trigger('click')
  expect(push).toHaveBeenCalledWith({ path: '/port-mappings', query: { risk_flag: 'wildcard_any' } })
  await standalone.findAll('button')[1].trigger('click')
  expect(push).toHaveBeenCalledWith({
    path: '/port-mappings', query: { tab: 'groups', risk_flag: 'wildcard_any' },
  })
  const rows = wrapper.findAll('article div.cursor-pointer')
  await rows[1].trigger('click')
  expect(wrapper.get('aside').attributes('data-type')).toBe('whitelist_group')
  await rows[0].trigger('click')
  expect(wrapper.get('aside').attributes('data-type')).toBe('port_mapping')
})
