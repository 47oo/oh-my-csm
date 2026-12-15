<script setup lang="ts">
import { computed, h, reactive, ref, watch } from 'vue'
import { NButton, NPopconfirm, NSpace, NTag, useMessage, type DataTableColumns } from 'naive-ui'
import { whitelistGroupApi, type WhitelistGroupItem } from '@/api/assets'
import { extractErrorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { useOptionsStore } from '@/stores/options'
import MappingRiskCards from '@/components/MappingRiskCards.vue'
import WhitelistEntryEditor from '@/components/WhitelistEntryEditor.vue'
import { editableEntry, toEntryPayload, type EditableWhitelistRow } from '@/utils/whitelistEntries'
import { riskLabelMap, type RiskFilter, type RiskCounts } from '@/utils/mappingRisks'

const props = defineProps<{ initialRisk: RiskFilter | null }>()
const emit = defineEmits<{ inspect: [id: number]; changed: [] }>()
const options = useOptionsStore()
const auth = useAuthStore()
const message = useMessage()
const counts = ref<RiskCounts>({})
const canManagePublicWg = computed(
  () => auth.isSuperAdmin || auth.hasGlobalPerm('system:manage'),
)
const groupOptions = computed(() =>
  options.groups.map((g) => ({ label: `${g.name} (${g.code})`, value: g.id })),
)
// ==================== Tab 2: Whitelist Groups ====================

const wgLoading = ref(false)
const wgItems = ref<WhitelistGroupItem[]>([])
const wgTotal = ref(0)

const wgFilters = reactive({
  q: '',
  source_ip: '',
  risk_flag: null as RiskFilter | null,
  scope: 'all' as 'all' | 'public' | 'private',
  page: 1,
})

async function loadGroups() {
  wgLoading.value = true
  try {
    await options.ensureLoaded()
    const res = await whitelistGroupApi.list({
      q: wgFilters.q || undefined,
      source_ip: wgFilters.source_ip || undefined,
      scope: wgFilters.scope === 'all' ? undefined : wgFilters.scope,
      risk_flag: wgFilters.risk_flag || undefined,
      page: wgFilters.page,
      page_size: 20,
    })
    wgItems.value = res.data.items
    wgTotal.value = res.data.total
    counts.value = res.data.risk_counts
  } catch (err) {
    message.error(extractErrorMessage(err, '加载白名单地址组失败'))
  } finally {
    wgLoading.value = false
  }
}

const wgModalOpen = ref(false)
const wgEditing = ref<WhitelistGroupItem | null>(null)
const wgSaving = ref(false)

const wgForm = reactive({
  name: '',
  code: '',
  group_id: null as number | null,
  owner: '',
  description: '',
  entries: [] as EditableWhitelistRow[],
})

function openCreateGroup() {
  wgEditing.value = null
  const defaultGid = canManagePublicWg.value ? null : (options.groups[0]?.id ?? null)
  Object.assign(wgForm, {
    name: '',
    code: '',
    group_id: defaultGid,
    owner: '',
    description: '',
    entries: [],
  })
  wgModalOpen.value = true
}

function openEditGroup(row: WhitelistGroupItem) {
  wgEditing.value = row
  Object.assign(wgForm, {
    name: row.name,
    code: row.code || '',
    group_id: row.group_id,
    owner: row.owner || '',
    description: row.description || '',
    entries: row.entries.map(editableEntry),
  })
  wgModalOpen.value = true
}

async function handleSaveGroup() {
  if (!wgForm.name.trim()) {
    message.warning('请填写地址组名称')
    return
  }
  wgSaving.value = true
  try {
    const payload = {
      name: wgForm.name.trim(),
      code: wgForm.code.trim() || null,
      group_id: wgForm.group_id,
      owner: wgForm.owner.trim() || null,
      description: wgForm.description.trim() || null,
      entries: toEntryPayload(wgForm.entries),
    }
    if (wgEditing.value) {
      await whitelistGroupApi.update(wgEditing.value.id, payload)
      message.success('白名单地址组已更新')
    } else {
      await whitelistGroupApi.create(payload)
      message.success('白名单地址组已创建')
    }
    wgModalOpen.value = false
    await loadGroups()
    emit('changed')
  } catch (err) {
    message.error(extractErrorMessage(err, '保存白名单地址组失败'))
  } finally {
    wgSaving.value = false
  }
}

async function handleDeleteGroup(row: WhitelistGroupItem) {
  try {
    await whitelistGroupApi.remove(row.id)
    message.success('白名单地址组已移入回收站')
    await loadGroups()
    emit('changed')
  } catch (err) {
    message.error(extractErrorMessage(err, '删除白名单地址组失败'))
  }
}

const wgColumns: DataTableColumns<WhitelistGroupItem> = [
  {
    title: '地址组名称',
    key: 'name',
    minWidth: 180,
    render: (r) =>
      h('div', { class: 'space-y-1' }, [
        h(
          NButton,
          { text: true, type: 'primary', onClick: () => emit('inspect', r.id) },
          { default: () => r.name },
        ),
        r.code ? h('div', { class: 'text-xs text-gray-400' }, r.code) : null,
      ]),
  },
  {
    title: '归属范围',
    key: 'scope',
    width: 140,
    render: (r) =>
      h(
        NTag,
        { size: 'small', type: r.is_public ? 'info' : 'default' },
        { default: () => (r.is_public ? '公共地址组' : r.group_name || `分组 #${r.group_id}`) },
      ),
  },
  {
    title: '源地址条目',
    key: 'entries',
    minWidth: 260,
    render: (r) =>
      h('div', { class: 'space-y-1' }, [
        h('div', { class: 'text-xs text-gray-600' }, `生效 ${r.active_entry_count} / 共 ${r.entry_count} 条`),
        h(
          'div',
          { class: 'flex flex-wrap gap-1' },
          r.entries.slice(0, 4).map((e) =>
            h(
              NTag,
              { size: 'tiny', type: e.is_wildcard_any ? 'error' : e.is_expired || !e.is_enabled ? 'default' : 'success' },
              { default: () => e.display_cidr },
            ),
          ),
        ),
        r.entries.length > 4
          ? h('span', { class: 'text-xs text-gray-400' }, `...等 ${r.entries.length} 条`)
          : null,
      ]),
  },
  {
    title: '引用映射数',
    key: 'mapping_count',
    width: 110,
    render: (r) =>
      h(
        NTag,
        { size: 'small', type: r.mapping_count > 0 ? 'info' : 'default', class: 'cursor-pointer', onClick: () => emit('inspect', r.id) },
        { default: () => `${r.mapping_count} 条映射` },
      ),
  },
  {
    title: '风险状态',
    key: 'risks',
    width: 150,
    render: (r) => {
      const tags = []
      if (r.has_wildcard_any) tags.push(h(NTag, { size: 'tiny', type: 'error' }, { default: () => riskLabelMap.wildcard_any.label }))
      if (r.expired_entry_count > 0) tags.push(h(NTag, { size: 'tiny', type: 'warning' }, { default: () => `过期 ${r.expired_entry_count}` }))
      if (r.expiring_soon_entry_count > 0) tags.push(h(NTag, { size: 'tiny', type: 'warning' }, { default: () => `将到期 ${r.expiring_soon_entry_count}` }))
      return tags.length ? h('div', { class: 'flex flex-wrap gap-1' }, tags) : h('span', { class: 'text-xs text-gray-400' }, '正常')
    },
  },
  { title: '负责人', key: 'owner', width: 100, render: (r) => r.owner || '—' },
  {
    title: '操作',
    key: 'actions',
    width: 155,
    render: (r) =>
      h(NSpace, { size: 'small' }, () => [
        h(
          NButton,
          { size: 'tiny', quaternary: true, type: 'primary', onClick: () => emit('inspect', r.id) },
          { default: () => '详情' },
        ),
        h(
          NButton,
          {
            size: 'tiny',
            quaternary: true,
            disabled: r.is_public && !canManagePublicWg.value,
            onClick: () => openEditGroup(r),
          },
          { default: () => '编辑' },
        ),
        h(
          NPopconfirm,
          { onPositiveClick: () => handleDeleteGroup(r) },
          {
            trigger: () =>
              h(
                NButton,
                {
                  size: 'tiny',
                  quaternary: true,
                  type: 'error',
                  disabled: r.is_public && !canManagePublicWg.value,
                },
                { default: () => '删除' },
              ),
            default: () => `确认将白名单地址组「${r.name}」移入回收站？（若仍被端口映射引用将被保护拦截）`,
          },
        ),
      ]),
  },
]

function filterRisk(flag: RiskFilter | null) {
  Object.assign(wgFilters, { risk_flag: flag, q: '', source_ip: '', scope: 'all', page: 1 })
  loadGroups()
}

watch(() => props.initialRisk, filterRisk, { immediate: true })
defineExpose({ loadGroups })
</script>

<template>
  <MappingRiskCards
    standalone
    :counts="counts"
    :selected="wgFilters.risk_flag"
    @select="flag => filterRisk(wgFilters.risk_flag === flag ? null : flag)"
  />
  <n-button v-if="wgFilters.risk_flag" size="small" class="mb-2" @click="filterRisk(null)">清除风险筛选</n-button>
  <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
    <div class="flex flex-wrap items-center gap-2">
      <n-input
        v-model:value="wgFilters.q"
        clearable
        placeholder="搜地址组名称 / 编码 / 负责人..."
        class="w-230px"
        @keyup.enter="() => { wgFilters.page = 1; loadGroups() }"
      />
      <n-input
        v-model:value="wgFilters.source_ip"
        clearable
        placeholder="源 IP/CIDR 反查所属地址组..."
        class="w-220px"
        @keyup.enter="() => { wgFilters.page = 1; loadGroups() }"
      />
      <n-select
        v-model:value="wgFilters.scope"
        class="w-135px"
        :options="[
          { label: '全部归属', value: 'all' },
          { label: '仅公共地址组', value: 'public' },
          { label: '仅分组私有', value: 'private' },
        ]"
        @update:value="() => { wgFilters.page = 1; loadGroups() }"
      />
      <n-button type="primary" secondary @click="() => { wgFilters.page = 1; loadGroups() }">
        查询
      </n-button>
    </div>
    <n-button type="primary" @click="openCreateGroup">+ 新增白名单地址组</n-button>
  </div>

  <n-data-table
    remote
    :loading="wgLoading"
    :columns="wgColumns"
    :data="wgItems"
    :row-key="(r: WhitelistGroupItem) => r.id"
    :pagination="{
      page: wgFilters.page,
      pageSize: 20,
      itemCount: wgTotal,
      onChange: (p: number) => { wgFilters.page = p; loadGroups() },
    }"
    :bordered="false"
  />
  <!-- Create/Edit Whitelist Group Modal -->
  <n-modal
    v-model:show="wgModalOpen"
    preset="card"
    :title="wgEditing ? `编辑白名单地址组 · ${wgEditing.name}` : '新增白名单地址组'"
    class="w-780px max-w-95vw"
  >
    <div class="max-h-70vh overflow-y-auto pr-2 space-y-3">
      <n-form label-placement="top" size="small">
        <n-grid cols="1 m:3" responsive="screen" :x-gap="12">
          <n-gi>
            <n-form-item label="地址组名称 *">
              <n-input v-model:value="wgForm.name" placeholder="如：公司办公网出口 / 堡垒机出口" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="编码（可选）">
              <n-input v-model:value="wgForm.code" placeholder="office-egress" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="归属分组（留空为公共组）">
              <n-select
                v-model:value="wgForm.group_id"
                :clearable="canManagePublicWg"
                :options="groupOptions"
                :placeholder="canManagePublicWg ? '留空为全局公共地址组' : '请选择所属运维分组'"
              />
            </n-form-item>
          </n-gi>
        </n-grid>
        <n-grid cols="1 m:2" responsive="screen" :x-gap="12">
          <n-gi>
            <n-form-item label="负责人">
              <n-input v-model:value="wgForm.owner" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="备注">
              <n-input v-model:value="wgForm.description" />
            </n-form-item>
          </n-gi>
        </n-grid>

        <WhitelistEntryEditor title="地址组成员条目" :entries="wgForm.entries" />
      </n-form>
    </div>

    <template #footer>
      <div class="flex justify-end gap-2">
        <n-button @click="wgModalOpen = false">取消</n-button>
        <n-button type="primary" :loading="wgSaving" @click="handleSaveGroup">保存</n-button>
      </div>
    </template>
  </n-modal>

</template>
