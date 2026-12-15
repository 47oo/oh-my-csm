export const riskLabelMap = {
  wildcard_any: { label: 'IPv4 / IPv6 全放行', type: 'error' },
  empty_whitelist: { label: '无有效白名单', type: 'error' },
  mapping_expired: { label: '映射已过期', type: 'error' },
  mapping_expiring_soon: { label: '映射即将到期', type: 'warning' },
  entry_expired: { label: '白名单已过期', type: 'warning' },
  entry_expiring_soon: { label: '白名单即将到期', type: 'warning' },
} as const

export type RiskFlag = keyof typeof riskLabelMap
export type RiskFilter = RiskFlag | 'any_risk'
export type RiskCounts = Partial<Record<RiskFilter, number>>

export const riskFilterOptions = [
  { label: '任意风险项', value: 'any_risk' as const },
  ...Object.entries(riskLabelMap).map(([value, item]) => ({
    label: item.label, value: value as RiskFlag,
  })),
]

export function parseRiskFilter(value: unknown): RiskFilter | null {
  return riskFilterOptions.find((option) => option.value === value)?.value ?? null
}
