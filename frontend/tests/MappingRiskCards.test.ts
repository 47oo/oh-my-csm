import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import MappingRiskCards from '../src/components/MappingRiskCards.vue'
import { parseRiskFilter } from '../src/utils/mappingRisks'
import { parseBulkCidrs, toEntryPayload } from '../src/utils/whitelistEntries'

describe('port mapping risk navigation', () => {
  it('emits the filter key and shows selected counts', async () => {
    const wrapper = mount(MappingRiskCards, {
      props: { counts: { any_risk: 23, mapping_expired: 18 }, selected: 'mapping_expired' },
    })
    expect(wrapper.findAll('button')).toHaveLength(7)
    const selected = wrapper.get('[aria-pressed=true]')
    expect(selected.text()).toContain('18')
    await selected.trigger('click')
    expect(wrapper.emitted('select')).toEqual([['mapping_expired']])
    expect(parseRiskFilter('invalid')).toBeNull()
    expect(parseRiskFilter('mapping_expired')).toEqual('mapping_expired')
  })

  it('shows only applicable standalone group risks', async () => {
    const wrapper = mount(MappingRiskCards, {
      props: { counts: { wildcard_any: 7 }, standalone: true },
    })
    expect(wrapper.findAll('button')).toHaveLength(4)
    expect(wrapper.text()).not.toContain('映射已过期')
    await wrapper.findAll('button')[1].trigger('click')
    expect(wrapper.emitted('select')).toEqual([['wildcard_any']])
  })

  it('parses the same paste format for direct entries and address groups', () => {
    const rows = parseBulkCidrs('192.0.2.1，2001:db8::1 # office\n10.0.0.0/24 branch')
    expect(toEntryPayload(rows).map(({ source_cidr, label }) => [source_cidr, label])).toEqual([
      ['192.0.2.1', 'office'], ['2001:db8::1', 'office'], ['10.0.0.0/24', 'branch'],
    ])
  })
})
