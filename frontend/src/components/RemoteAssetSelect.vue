<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { NSelect } from 'naive-ui'
import api, { extractErrorMessage } from '@/api/client'

const props = withDefaults(defineProps<{
  value: number | number[] | null
  entity: string
  params?: Record<string, unknown>
  excludeIds?: number[]
  disabled?: boolean
  multiple?: boolean
}>(), { params: () => ({}), excludeIds: () => [], disabled: false, multiple: false })
const emit = defineEmits<{
  'update:value': [value: number | number[] | null]
  selected: [row: Record<string, any>]
}>()
const rows = ref<Record<string, any>[]>([])
const selectedRows = ref<Record<number, Record<string, any>>>({})
const loading = ref(false)
const error = ref('')
const query = ref('')
let page = 0
let total = 0
let generation = 0
const label = (r: Record<string, any>) => {
  const name = r.ip_address || r.cidr || r.hostname || r.display_name || r.name || `#${r.id}`
  const clusters = Array.isArray(r.cluster_names) && r.cluster_names.length
    ? r.cluster_names.join(', ')
    : Array.isArray(r.device_cluster_names) && r.device_cluster_names.length
      ? r.device_cluster_names.join(', ')
      : ''
  if (r.device_hostname) {
    const hostCtx = clusters ? `${r.device_hostname} · ${clusters}` : r.device_hostname
    return `${name} (${hostCtx})`
  }
  if (r.hostname) {
    const parts = [clusters, r.env].filter(Boolean)
    return parts.length ? `${name} (${parts.join(' · ')})` : name
  }
  const context = r.env || r.username
  return context ? `${name} (${context})` : name
}
const options = computed(() => {
  const map = new Map([...Object.values(selectedRows.value), ...rows.value].map(r => [r.id, r]))
  return [...map.values()].filter(r => !props.excludeIds.includes(r.id)).map(r => ({ value: r.id, label: label(r) }))
})
async function load(reset = false) {
  if (!reset && (loading.value || page * 50 >= total)) return
  if (reset) { generation++; page = 0; rows.value = [] }
  if (props.disabled) { loading.value = false; return }
  const current = generation
  const nextPage = page + 1
  loading.value = true
  error.value = ''
  try {
    const { data } = await api.get(`/${props.entity}`, { params: { ...props.params, q: query.value || undefined, page: nextPage, page_size: 50 } })
    if (current !== generation) return
    rows.value = reset ? data.items : [...rows.value, ...data.items]
    total = data.total
    page = nextPage
  } catch (err) {
    if (current === generation) error.value = extractErrorMessage(err, '加载选项失败')
  } finally {
    if (current === generation) loading.value = false
  }
}
function search(text: string) { query.value = text; void load(true) }
function scroll(event: Event) {
  const el = event.target as HTMLElement
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 40) void load()
}
function change(value: number | number[] | null) {
  const ids = Array.isArray(value) ? value : value === null ? [] : [value]
  for (const id of ids) {
    const row = rows.value.find(r => r.id === id) || selectedRows.value[id]
    if (row) { selectedRows.value[id] = row; emit('selected', row) }
  }
  emit('update:value', value)
}
watch(() => [props.entity, props.params, props.disabled], () => {
  selectedRows.value = {}; query.value = ''; void load(true)
}, { deep: true, immediate: true })
watch(() => [props.value, props.entity, props.params], async () => {
  const entity = props.entity
  const scope = JSON.stringify(props.params)
  const ids = Array.isArray(props.value) ? props.value : props.value == null ? [] : [props.value]
  for (const id of ids) {
    if (selectedRows.value[id]) continue
    // Keep selected values visible even outside the current search/page.
    selectedRows.value[id] = { id }
    if (entity === 'users') continue
    try {
      const { data } = await api.get(`/${entity}/${id}`)
      if (props.entity === entity && JSON.stringify(props.params) === scope) selectedRows.value[id] = data
    } catch { /* Preserve the ID when an existing relation is no longer readable. */ }
  }
}, { deep: true, immediate: true })
</script>

<template>
  <n-select :value="value" :multiple="multiple" :disabled="disabled" :options="options"
    :loading="loading" filterable remote @update:value="change" @search="search" @scroll="scroll"
    @update:show="show => { if (show) load(true) }">
    <template #empty><span>{{ error || (loading ? '加载中…' : '没有匹配结果') }}</span></template>
  </n-select>
</template>
