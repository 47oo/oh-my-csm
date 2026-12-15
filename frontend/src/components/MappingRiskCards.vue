<script setup lang="ts">
import { computed } from 'vue'
import { riskFilterOptions, type RiskCounts, type RiskFilter } from '@/utils/mappingRisks'

const props = defineProps<{
  counts: RiskCounts
  selected?: RiskFilter | null
  standalone?: boolean
}>()
defineEmits<{ select: [flag: RiskFilter] }>()
const options = computed(() => riskFilterOptions.filter(({ value }) =>
  !props.standalone || ['any_risk', 'wildcard_any', 'entry_expired', 'entry_expiring_soon'].includes(value),
))
</script>

<template>
  <section class="mb-3">
    <div class="text-xs text-gray-500 mb-2">
      {{ standalone ? '独立地址组风险 · 未关联可见的启用映射' : '端口映射风险 · 全部可见映射' }}
    </div>
    <div class="grid grid-cols-2 md:grid-cols-4 gap-2" :class="standalone ? '' : 'xl:grid-cols-7'">
      <button
        v-for="{ label, value } in options"
        :key="value"
        type="button"
        :aria-pressed="selected === value"
        class="rounded border border-solid p-2 text-left cursor-pointer hover:border-blue-400"
        :class="selected === value ? 'border-blue-500 bg-blue-50' : 'border-gray-200 bg-white'"
        @click="$emit('select', value)"
      >
        <span class="block text-xs text-gray-600">{{ label }}</span>
        <strong class="text-xl tabular-nums" :class="counts[value] ? 'text-amber-700' : 'text-gray-500'">
          {{ counts[value] ?? 0 }}
        </strong>
      </button>
    </div>
  </section>
</template>
