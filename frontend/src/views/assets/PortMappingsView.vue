<script setup lang="ts">
import { computed, h, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import {
  NButton,
  NPopconfirm,
  NSpace,
  NTag,
  useMessage,
  type DataTableColumns,
} from 'naive-ui'
import {
  portMappingApi,
  whitelistGroupApi,
  type AssetEntityType,
  type PortMappingItem,
} from '@/api/assets'
import { extractErrorMessage } from '@/api/client'
import MappingRiskCards from '@/components/MappingRiskCards.vue'
import WhitelistEntryEditor from '@/components/WhitelistEntryEditor.vue'
import { editableEntry, toEntryPayload, type EditableWhitelistRow } from '@/utils/whitelistEntries'
import { parseRiskFilter, riskLabelMap, riskFilterOptions, type RiskFilter, type RiskCounts } from '@/utils/mappingRisks'
import WhitelistGroupsPanel from './WhitelistGroupsPanel.vue'
import { useOptionsStore } from '@/stores/options'
import { useClipboard } from '@/utils/clipboard'
import AssetDetailDrawer from '@/components/AssetDetailDrawer.vue'
import BatchActionBar from '@/components/BatchActionBar.vue'
import RemoteAssetSelect from '@/components/RemoteAssetSelect.vue'

const route = useRoute()
const groupsPanel = ref<InstanceType<typeof WhitelistGroupsPanel> | null>(null)
const counts = ref<RiskCounts>({})
const initialGroupRisk = ref<RiskFilter | null>(null)
const options = useOptionsStore()
const message = useMessage()
const { copy } = useClipboard()

const activeTab = ref<'mappings' | 'groups'>('mappings')

// Drawer inspection state
const drawerOpen = ref(false)
const inspectType = ref<AssetEntityType | null>(null)
const inspectId = ref<number | null>(null)

function openInspect(type: AssetEntityType, id: number) {
  inspectType.value = type
  inspectId.value = id
  drawerOpen.value = true
}

const protocolOptions = [
  { label: 'TCP', value: 'tcp' },
  { label: 'UDP', value: 'udp' },
  { label: 'TCP+UDP', value: 'tcp_udp' },
]

const policyOptions = [
  { label: '仅白名单放行', value: 'whitelist_only' },
  { label: '公网全放行', value: 'public_open' },
]

const statusOptions = [
  { label: '使用中', value: 'in_use' },
  { label: '已停用', value: 'disabled' },
  { label: '待审核', value: 'pending' },
]

const groupOptions = computed(() =>
  options.groups.map((g) => ({ label: `${g.name} (${g.code})`, value: g.id })),
)
const tagOptions = computed(() =>
  options.tags.map((t) => ({ label: t.name, value: t.id })),
)

// ==================== Tab 1: Port Mappings ====================

const pmLoading = ref(false)
const pmItems = ref<PortMappingItem[]>([])
const pmTotal = ref(0)
const pmSelectedIds = ref<number[]>([])

const pmFilters = reactive({
  q: '',
  source_ip: '',
  protocol: null as string | null,
  access_policy: null as string | null,
  risk_flag: null as RiskFilter | null,
  env: null as string | null,
  group_id: null as number | null,
  page: 1,
})

const readableGroups = ref<Array<{ label: string; value: number }>>([])
const allWgOptions = computed(() => {
  const options = new Map(readableGroups.value.map(option => [option.value, option]))
  for (const group of pmEditing.value?.whitelist_groups ?? []) {
    if (!options.has(group.id)) {
      options.set(group.id, { value: group.id, label: group.name })
    }
  }
  return [...options.values()]
})

async function loadWgOptions() {
  try {
    const res = await whitelistGroupApi.list({ page: 1, page_size: 200 })
    readableGroups.value = res.data.items.map((g) => ({
      label: `${g.name}（${g.is_public ? '公共' : g.group_name || '分组'} · ${g.active_entry_count}条生效）`,
      value: g.id,
    }))
  } catch {
    readableGroups.value = []
  }
}

async function loadMappings() {
  pmLoading.value = true
  try {
    await options.ensureLoaded()
    const res = await portMappingApi.list({
      q: pmFilters.q || undefined,
      source_ip: pmFilters.source_ip || undefined,
      protocol: pmFilters.protocol || undefined,
      access_policy: pmFilters.access_policy || undefined,
      risk_flag: pmFilters.risk_flag || undefined,
      env: pmFilters.env || undefined,
      group_id: pmFilters.group_id || undefined,
      page: pmFilters.page,
      page_size: 20,
    })
    pmItems.value = res.data.items
    pmTotal.value = res.data.total
    counts.value = res.data.risk_counts
  } catch (err) {
    message.error(extractErrorMessage(err, '加载端口映射失败'))
  } finally {
    pmLoading.value = false
  }
}

const pmModalOpen = ref(false)
const pmEditing = ref<PortMappingItem | null>(null)
const pmSaving = ref(false)

const pmForm = reactive({
  name: '',
  group_id: null as number | null,
  env: null as string | null,
  status: 'in_use',
  access_policy: 'whitelist_only' as 'whitelist_only' | 'public_open',
  gateway_device_id: null as number | null,
  gateway_name: '',
  public_ip_id: null as number | null,
  public_ip_text: '',
  protocol: 'tcp' as 'tcp' | 'udp' | 'tcp_udp',
  public_port_start: 443 as number | null,
  public_port_end: null as number | null,
  private_ip_id: null as number | null,
  private_ip_text: '',
  private_port_start: null as number | null,
  private_port_end: null as number | null,
  private_device_id: null as number | null,
  private_cluster_id: null as number | null,
  service_id: null as number | null,
  owner: '',
  ticket_no: '',
  expires_at: null as number | null,
  description: '',
  tag_ids: [] as number[],
  whitelist_group_ids: [] as number[],
  whitelist_entries: [] as EditableWhitelistRow[],
})

function openCreateMapping() {
  pmEditing.value = null
  Object.assign(pmForm, {
    name: '',
    group_id: null,
    env: null,
    status: 'in_use',
    access_policy: 'whitelist_only',
    gateway_device_id: null,
    gateway_name: '',
    public_ip_id: null,
    public_ip_text: '',
    protocol: 'tcp',
    public_port_start: 443,
    public_port_end: null,
    private_ip_id: null,
    private_ip_text: '',
    private_port_start: null,
    private_port_end: null,
    private_device_id: null,
    private_cluster_id: null,
    service_id: null,
    owner: '',
    ticket_no: '',
    expires_at: null,
    description: '',
    tag_ids: [],
    whitelist_group_ids: [],
    whitelist_entries: [],
  })
  loadWgOptions()
  pmModalOpen.value = true
}

function openEditMapping(row: PortMappingItem) {
  pmEditing.value = row
  Object.assign(pmForm, {
    name: row.name,
    group_id: row.group_id,
    env: row.env,
    status: row.status,
    access_policy: row.access_policy,
    gateway_device_id: row.gateway_device_id,
    gateway_name: row.gateway_name || '',
    public_ip_id: row.public_ip_id,
    public_ip_text: row.public_ip_text || '',
    protocol: row.protocol,
    public_port_start: row.public_port_start,
    public_port_end: row.public_port_end === row.public_port_start ? null : row.public_port_end,
    private_ip_id: row.private_ip_id,
    private_ip_text: row.private_ip_text || '',
    private_port_start: row.private_port_start,
    private_port_end: row.private_port_end === row.private_port_start ? null : row.private_port_end,
    private_device_id: row.private_device_id,
    private_cluster_id: row.private_cluster_id,
    service_id: row.service_id,
    owner: row.owner || '',
    ticket_no: row.ticket_no || '',
    expires_at: row.expires_at ? new Date(row.expires_at).getTime() : null,
    description: row.description || '',
    tag_ids: row.tags.map((t) => t.id),
    whitelist_group_ids: row.whitelist_groups.map((g) => g.id),
    whitelist_entries: row.whitelist_entries.map(editableEntry),
  })
  loadWgOptions()
  pmModalOpen.value = true
}

async function handleSaveMapping() {
  if (!pmForm.name.trim()) {
    message.warning('请填写映射名称')
    return
  }
  if (!pmForm.public_port_start) {
    message.warning('请填写公网起始端口')
    return
  }
  pmSaving.value = true
  try {
    const payload = {
      name: pmForm.name.trim(),
      group_id: pmForm.group_id,
      env: pmForm.env,
      status: pmForm.status,
      access_policy: pmForm.access_policy,
      gateway_device_id: pmForm.gateway_device_id,
      gateway_name: pmEditing.value && pmForm.gateway_name === (pmEditing.value.gateway_name || '')
        ? undefined : pmForm.gateway_name.trim() || null,
      public_ip_id: pmForm.public_ip_id,
      public_ip_text: pmForm.public_ip_text.trim() || null,
      protocol: pmForm.protocol,
      public_port_start: pmForm.public_port_start,
      public_port_end: pmForm.public_port_end ?? pmForm.public_port_start,
      private_ip_id: pmForm.private_ip_id,
      private_ip_text: pmForm.private_ip_text.trim() || null,
      private_port_start: pmForm.private_port_start,
      private_port_end:
        pmForm.private_port_start !== null
          ? (pmForm.private_port_end ?? pmForm.private_port_start)
          : null,
      private_device_id: pmForm.private_device_id,
      private_cluster_id: pmForm.private_cluster_id,
      service_id: pmForm.service_id,
      owner: pmForm.owner.trim() || null,
      ticket_no: pmForm.ticket_no.trim() || null,
      expires_at: pmForm.expires_at ? new Date(pmForm.expires_at).toISOString() : null,
      description: pmForm.description.trim() || null,
      tag_ids: pmForm.tag_ids,
      whitelist_group_ids: pmForm.whitelist_group_ids,
      whitelist_entries: toEntryPayload(pmForm.whitelist_entries),
    }
    if (pmEditing.value) {
      await portMappingApi.update(pmEditing.value.id, payload)
      message.success('端口映射已更新')
    } else {
      await portMappingApi.create(payload)
      message.success('端口映射已创建')
    }
    pmModalOpen.value = false
    await loadMappings()
    await groupsPanel.value?.loadGroups()
  } catch (err) {
    message.error(extractErrorMessage(err, '保存端口映射失败'))
  } finally {
    pmSaving.value = false
  }
}

async function handleDeleteMapping(row: PortMappingItem) {
  try {
    await portMappingApi.remove(row.id)
    message.success('端口映射已移入回收站')
    await loadMappings()
    await groupsPanel.value?.loadGroups()
  } catch (err) {
    message.error(extractErrorMessage(err, '删除失败'))
  }
}

const pmColumns: DataTableColumns<PortMappingItem> = [
  { type: 'selection' },
  {
    title: '映射名称与风险',
    key: 'name',
    minWidth: 190,
    render: (r) =>
      h('div', { class: 'space-y-1' }, [
        h(
          NButton,
          {
            text: true,
            type: 'primary',
            onClick: () => openInspect('port_mapping', r.id),
          },
          { default: () => r.name },
        ),
        r.risk_flags.length
          ? h(
              'div',
              { class: 'flex flex-wrap gap-1' },
              r.risk_flags.map((rf) =>
                h(
                  NTag,
                  {
                    size: 'tiny',
                    type: riskLabelMap[rf]?.type || 'warning',
                  },
                  { default: () => riskLabelMap[rf]?.label || rf },
                ),
              ),
            )
          : null,
      ]),
  },
  {
    title: '公网入口',
    key: 'public_endpoint',
    minWidth: 210,
    render: (r) =>
      h('div', { class: 'space-y-0.5' }, [
        h('div', { class: 'flex items-center gap-1.5 flex-wrap' }, [
          h('code', { class: 'font-semibold text-blue-700' }, r.public_endpoint),
          h(NTag, { size: 'tiny', type: 'info' }, { default: () => r.protocol.toUpperCase() }),
          h(
            NButton,
            {
              size: 'tiny',
              quaternary: true,
              onClick: () => copy(r.public_endpoint, { successMessage: `已复制 ${r.public_endpoint}` }),
            },
            { default: () => '复制' },
          ),
        ]),
        r.gateway_device_hostname || r.gateway_name
          ? h(
              'div',
              { class: 'text-xs text-gray-400' },
              `网关: ${r.gateway_device_hostname || r.gateway_name}`,
            )
          : null,
      ]),
  },
  {
    title: '私网目标',
    key: 'private_endpoint',
    minWidth: 200,
    render: (r) => {
      const targetParts = [r.private_cluster_name, r.private_device_hostname, r.service_name].filter(Boolean)
      return h('div', { class: 'space-y-0.5' }, [
        h('code', { class: 'text-emerald-700' }, r.private_endpoint),
        targetParts.length
          ? h('div', { class: 'text-xs text-gray-500 truncate' }, targetParts.join(' · '))
          : null,
      ])
    },
  },
  {
    title: '访问策略与白名单',
    key: 'whitelist',
    minWidth: 220,
    render: (r) =>
      h('div', { class: 'space-y-1' }, [
        h('div', { class: 'flex items-center gap-1.5 flex-wrap' }, [
          h(
            NTag,
            { size: 'tiny', type: r.access_policy === 'public_open' ? 'warning' : 'success' },
            { default: () => (r.access_policy === 'public_open' ? '公网全放行' : '仅白名单') },
          ),
          h(
            'span',
            { class: 'text-xs text-gray-600' },
            `可见生效 ${r.effective_whitelist_count} 条`,
          ),
        ]),
        r.whitelist_groups.length
          ? h(
              'div',
              { class: 'flex flex-wrap gap-1' },
              r.whitelist_groups.map((wg) =>
                h(
                  NTag,
                  {
                    size: 'tiny',
                    bordered: false,
                    type: 'info',
                    class: wg.is_restricted ? 'cursor-default' : 'cursor-pointer',
                    onClick: wg.is_restricted ? undefined : () => openInspect('whitelist_group', wg.id),
                  },
                  { default: () => `组: ${wg.name}` },
                ),
              ),
            )
          : null,
        r.matched_whitelist_cidrs.length
          ? h(
              'div',
              { class: 'text-xs text-indigo-700 font-medium' },
              `命中源: ${r.matched_whitelist_cidrs.slice(0, 3).join(', ')}`,
            )
          : null,
      ]),
  },
  {
    title: '归属 / 环境',
    key: 'group_env',
    width: 130,
    render: (r) =>
      h('div', { class: 'space-y-0.5 text-xs' }, [
        h('div', null, r.group_name || '公共'),
        r.env ? h(NTag, { size: 'tiny', type: 'warning' }, { default: () => r.env }) : null,
      ]),
  },
  {
    title: '工单 / 到期',
    key: 'governance',
    width: 140,
    render: (r) =>
      h('div', { class: 'space-y-0.5 text-xs text-gray-600' }, [
        r.ticket_no ? h('div', { class: 'truncate' }, r.ticket_no) : null,
        r.expires_at
          ? h(
              'div',
              { class: r.is_expired ? 'text-red-600 font-medium' : r.is_expiring_soon ? 'text-amber-600' : '' },
              `至 ${new Date(r.expires_at).toLocaleDateString()}`,
            )
          : h('div', { class: 'text-gray-400' }, '长期'),
      ]),
  },
  {
    title: '状态',
    key: 'status',
    width: 85,
    render: (r) =>
      h(
        NTag,
        { size: 'small', type: r.status === 'in_use' ? 'success' : 'default' },
        { default: () => (r.status === 'in_use' ? '使用中' : r.status === 'disabled' ? '已停用' : r.status) },
      ),
  },
  {
    title: '操作',
    key: 'actions',
    width: 155,
    render: (r) =>
      h(NSpace, { size: 'small' }, () => [
        h(
          NButton,
          { size: 'tiny', quaternary: true, type: 'primary', onClick: () => openInspect('port_mapping', r.id) },
          { default: () => '详情' },
        ),
        h(
          NButton,
          { size: 'tiny', quaternary: true, onClick: () => openEditMapping(r) },
          { default: () => '编辑' },
        ),
        h(
          NPopconfirm,
          { onPositiveClick: () => handleDeleteMapping(r) },
          {
            trigger: () => h(NButton, { size: 'tiny', quaternary: true, type: 'error' }, { default: () => '删除' }),
            default: () => `确认将端口映射「${r.name}」移入回收站？`,
          },
        ),
      ]),
  },
]

function filterRisk(flag: RiskFilter) {
  Object.assign(pmFilters, {
    q: '', source_ip: '', protocol: null, access_policy: null, env: null, group_id: null,
    risk_flag: pmFilters.risk_flag === flag ? null : flag, page: 1,
  })
  loadMappings()
}

watch(() => route.query, (query) => {
  activeTab.value = query.tab === 'groups' ? 'groups' : 'mappings'
  const flag = parseRiskFilter(query.risk_flag)
  initialGroupRisk.value = activeTab.value === 'groups' ? flag : null
  pmFilters.risk_flag = activeTab.value === 'mappings' ? flag : null
  pmFilters.source_ip = typeof query.source_ip === 'string' ? query.source_ip : ''
  pmFilters.page = 1
  loadMappings()
}, { immediate: true })
</script>

<template>
  <n-card title="公网 / 私网端口映射与白名单">
    <n-tabs v-model:value="activeTab" type="line" animated>
      <!-- Tab 1: Port Mappings -->
      <n-tab-pane name="mappings" tab="端口映射台账">
        <MappingRiskCards :counts="counts" :selected="pmFilters.risk_flag" @select="filterRisk" />
        <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
          <div class="flex flex-wrap items-center gap-2">
            <n-input
              v-model:value="pmFilters.q"
              clearable
              placeholder="搜名称 / 公网或私网IP / 端口 / 工单..."
              class="w-240px"
              @keyup.enter="() => { pmFilters.page = 1; loadMappings() }"
            />
            <n-input
              v-model:value="pmFilters.source_ip"
              clearable
              placeholder="外部源 IP/CIDR 反查白名单..."
              class="w-220px"
              @keyup.enter="() => { pmFilters.page = 1; loadMappings() }"
            />
            <n-select
              v-model:value="pmFilters.protocol"
              clearable
              placeholder="协议"
              class="w-110px"
              :options="protocolOptions"
              @update:value="() => { pmFilters.page = 1; loadMappings() }"
            />
            <n-select
              v-model:value="pmFilters.access_policy"
              clearable
              placeholder="访问策略"
              class="w-135px"
              :options="policyOptions"
              @update:value="() => { pmFilters.page = 1; loadMappings() }"
            />
            <n-select
              v-model:value="pmFilters.risk_flag"
              clearable
              placeholder="风险筛选"
              class="w-165px"
              :options="riskFilterOptions"
              @update:value="() => { pmFilters.page = 1; loadMappings() }"
            />
            <n-select
              v-model:value="pmFilters.env"
              clearable
              placeholder="环境"
              class="w-110px"
              :options="options.dictOptions('env')"
              @update:value="() => { pmFilters.page = 1; loadMappings() }"
            />
            <n-button type="primary" secondary @click="() => { pmFilters.page = 1; loadMappings() }">
              查询
            </n-button>
          </div>
          <n-button type="primary" @click="openCreateMapping">+ 新增端口映射</n-button>
        </div>

        <BatchActionBar
          v-if="pmSelectedIds.length"
          entity="port_mappings"
          :selected-ids="pmSelectedIds"
          @done="() => { pmSelectedIds = []; loadMappings(); groupsPanel?.loadGroups() }"
          class="mb-3"
        />

        <n-data-table
          remote
          :loading="pmLoading"
          :columns="pmColumns"
          :data="pmItems"
          :row-key="(r: PortMappingItem) => r.id"
          v-model:checked-row-keys="pmSelectedIds"
          :pagination="{
            page: pmFilters.page,
            pageSize: 20,
            itemCount: pmTotal,
            onChange: (p: number) => { pmFilters.page = p; loadMappings() },
          }"
          :bordered="false"
        />
      </n-tab-pane>

      <!-- Tab 2: Whitelist Groups -->
      <n-tab-pane name="groups" tab="白名单地址组" display-directive="show:lazy">
        <WhitelistGroupsPanel
          ref="groupsPanel"
          :initial-risk="initialGroupRisk"
          @inspect="id => openInspect('whitelist_group', id)"
          @changed="loadMappings"
        />
      </n-tab-pane>
    </n-tabs>
  </n-card>

  <!-- Create/Edit Port Mapping Modal -->
  <n-modal
    v-model:show="pmModalOpen"
    preset="card"
    :title="pmEditing ? `编辑端口映射 · ${pmEditing.name}` : '新增公网/私网端口映射'"
    class="w-860px max-w-95vw"
  >
    <div class="max-h-72vh overflow-y-auto pr-2 space-y-4">
      <n-form label-placement="top" size="small">
        <n-grid cols="1 m:3" responsive="screen" :x-gap="12">
          <n-gi>
            <n-form-item label="映射名称 *">
              <n-input v-model:value="pmForm.name" placeholder="例如：订单中心外网HTTPS入口" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="归属运维分组">
              <n-select
                v-model:value="pmForm.group_id"
                clearable
                :options="groupOptions"
                placeholder="留空为公共"
              />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="环境 / 状态">
              <div class="flex gap-2 w-full">
                <n-select v-model:value="pmForm.env" clearable placeholder="环境" :options="options.dictOptions('env')" />
                <n-select v-model:value="pmForm.status" :options="statusOptions" />
              </div>
            </n-form-item>
          </n-gi>
        </n-grid>

        <n-divider title-placement="left" class="!my-2">公网入口侧</n-divider>
        <n-grid cols="1 m:3" responsive="screen" :x-gap="12">
          <n-gi>
            <n-form-item label="关联公网 IP 台账（可选）">
              <RemoteAssetSelect
                v-model:value="pmForm.public_ip_id"
                entity="ips"
                @selected="row => pmForm.public_ip_text = row.ip_address"
              />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="或自由填写公网 IP / 域名">
              <n-input v-model:value="pmForm.public_ip_text" :disabled="pmForm.public_ip_id !== null" placeholder="如 203.0.113.10 或 nat.example.com" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="协议 *">
              <n-select v-model:value="pmForm.protocol" :options="protocolOptions" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="公网起始端口 *">
              <n-input-number v-model:value="pmForm.public_port_start" :min="1" :max="65535" class="w-full" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="公网结束端口（端口段可选）">
              <n-input-number v-model:value="pmForm.public_port_end" :min="1" :max="65535" clearable placeholder="单端口留空" class="w-full" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="边界网关设备（可选）">
              <RemoteAssetSelect v-model:value="pmForm.gateway_device_id" entity="devices" />
            </n-form-item>
          </n-gi>
        </n-grid>
        <n-form-item label="或填写边界设备/防火墙名称">
          <n-input v-model:value="pmForm.gateway_name" placeholder="例如：阿里云SLB-华东1 / 出口防火墙FW-01" />
        </n-form-item>

        <n-divider title-placement="left" class="!my-2">私网目标侧（渐进式补全，至少填私网IP或关联目标之一）</n-divider>
        <n-grid cols="1 m:3" responsive="screen" :x-gap="12">
          <n-gi>
            <n-form-item label="关联私网 IP 台账（可选）">
              <RemoteAssetSelect
                v-model:value="pmForm.private_ip_id"
                entity="ips"
                @selected="row => pmForm.private_ip_text = row.ip_address"
              />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="或自由填写私网 IP / 地址">
              <n-input v-model:value="pmForm.private_ip_text" :disabled="pmForm.private_ip_id !== null" placeholder="如 10.20.1.10" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="私网起始 / 结束端口（留空同公网）">
              <div class="flex gap-2 w-full">
                <n-input-number v-model:value="pmForm.private_port_start" :min="1" :max="65535" clearable placeholder="起始" />
                <n-input-number v-model:value="pmForm.private_port_end" :min="1" :max="65535" clearable placeholder="结束" />
              </div>
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="目标集群（可选）">
              <RemoteAssetSelect v-model:value="pmForm.private_cluster_id" entity="clusters" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="目标设备（可选）">
              <RemoteAssetSelect v-model:value="pmForm.private_device_id" entity="devices" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="目标服务（可选）">
              <RemoteAssetSelect v-model:value="pmForm.service_id" entity="services" />
            </n-form-item>
          </n-gi>
        </n-grid>

        <n-divider title-placement="left" class="!my-2">访问策略与白名单配置</n-divider>
        <n-grid cols="1 m:3" responsive="screen" :x-gap="12">
          <n-gi>
            <n-form-item label="访问策略">
              <n-select v-model:value="pmForm.access_policy" :options="policyOptions" />
            </n-form-item>
          </n-gi>
          <n-gi span="2">
            <n-form-item label="引用可复用白名单地址组">
              <n-select
                v-model:value="pmForm.whitelist_group_ids"
                multiple
                filterable
                clearable
                :options="allWgOptions"
                placeholder="可多选公共或分组白名单地址组"
              />
            </n-form-item>
          </n-gi>
        </n-grid>

        <WhitelistEntryEditor title="本映射独立白名单条目" :entries="pmForm.whitelist_entries" />
        <n-grid cols="1 m:4" responsive="screen" :x-gap="12">
          <n-gi>
            <n-form-item label="责任人">
              <n-input v-model:value="pmForm.owner" placeholder="负责人" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="变更/申请工单号">
              <n-input v-model:value="pmForm.ticket_no" placeholder="CHG-2026-001" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="临时映射到期日（可选）">
              <n-date-picker v-model:value="pmForm.expires_at" type="date" clearable class="w-full" />
            </n-form-item>
          </n-gi>
          <n-gi>
            <n-form-item label="标签">
              <n-select v-model:value="pmForm.tag_ids" multiple filterable clearable :options="tagOptions" />
            </n-form-item>
          </n-gi>
        </n-grid>
        <n-form-item label="备注">
          <n-input v-model:value="pmForm.description" type="textarea" :rows="2" />
        </n-form-item>
      </n-form>
    </div>

    <template #footer>
      <div class="flex justify-end gap-2">
        <n-button @click="pmModalOpen = false">取消</n-button>
        <n-button type="primary" :loading="pmSaving" @click="handleSaveMapping">保存</n-button>
      </div>
    </template>
  </n-modal>

  <AssetDetailDrawer v-model:show="drawerOpen" :entity-type="inspectType" :entity-id="inspectId" />
</template>
