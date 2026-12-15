<script setup lang="ts">
import { ref, watch } from 'vue'
import { useMessage } from 'naive-ui'
import { parseBulkCidrs, type EditableWhitelistRow } from '@/utils/whitelistEntries'

const props = defineProps<{ title: string; entries: EditableWhitelistRow[] }>()
const message = useMessage()
const bulkText = ref('')
const bulkOpen = ref(false)
watch(() => props.entries, () => {
  bulkText.value = ''
  bulkOpen.value = false
})

function appendBulk() {
  const rows = parseBulkCidrs(bulkText.value)
  if (!rows.length) {
    message.warning('请输入要粘贴的 IP / CIDR 列表')
    return
  }
  const existing = new Set(props.entries.map((e) => e.source_cidr.trim()))
  let added = 0
  for (const r of rows) {
    if (!existing.has(r.source_cidr)) {
      props.entries.push(r)
      existing.add(r.source_cidr)
      added++
    }
  }
  bulkText.value = ''
  bulkOpen.value = false
  message.success(`已解析追加 ${added} 条白名单条目`)
}
</script>

<template>
  <div class="border border-gray-200 rounded p-3 bg-slate-50/50 space-y-2 mb-3">
    <div class="flex items-center justify-between">
      <span class="text-xs font-semibold text-gray-600">
        {{ title }}（{{ entries.length }} 条）
      </span>
      <n-space size="small">
        <n-button size="tiny" secondary @click="bulkOpen = !bulkOpen">
          {{ bulkOpen ? '收起批量粘贴' : '批量粘贴 IP/CIDR' }}
        </n-button>
        <n-button
          size="tiny"
          type="primary"
          secondary
          @click="entries.push({ source_cidr: '', label: '', is_enabled: true, ticket_no: '', expires_at: null, description: '' })"
        >
          + 添加条目
        </n-button>
      </n-space>
    </div>

    <div v-if="bulkOpen" class="space-y-2 p-2 bg-white rounded border border-blue-200">
      <n-input
        v-model:value="bulkText"
        type="textarea"
        :rows="3"
        placeholder="每行一条，支持：198.51.100.0/24 客户A总部  或  203.0.113.5 # 临时调试"
      />
      <div class="flex justify-end">
        <n-button size="tiny" type="primary" @click="appendBulk">解析并追加</n-button>
      </div>
    </div>

    <div v-if="entries.length" class="space-y-2">
      <div
        v-for="(entry, idx) in entries"
        :key="idx"
        class="grid grid-cols-12 gap-2 items-center"
      >
        <n-input v-model:value="entry.source_cidr" placeholder="IP / CIDR" class="col-span-3" size="small" />
        <n-input v-model:value="entry.label" placeholder="来源说明" class="col-span-3" size="small" />
        <n-input v-model:value="entry.ticket_no" placeholder="工单号" class="col-span-2" size="small" />
        <n-date-picker v-model:value="entry.expires_at" type="date" clearable placeholder="到期日" class="col-span-2" size="small" />
        <n-switch v-model:value="entry.is_enabled" size="small" class="col-span-1" />
        <n-button
          size="tiny"
          quaternary
          type="error"
          class="col-span-1"
          @click="entries.splice(idx, 1)"
        >
          删
        </n-button>
        <n-input v-model:value="entry.description" placeholder="备注" class="col-span-12" size="small" />
      </div>
    </div>
    <div v-else class="text-xs text-gray-400">暂无条目，点击「添加条目」</div>
  </div>
</template>
