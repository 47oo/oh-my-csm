import type { WhitelistEntryInput, WhitelistEntryItem } from '@/api/assets'

export interface EditableWhitelistRow {
  source_cidr: string
  label: string
  is_enabled: boolean
  ticket_no: string
  expires_at: number | null
  description: string
}

export function editableEntry(entry: WhitelistEntryItem): EditableWhitelistRow {
  return {
    source_cidr: entry.display_cidr,
    label: entry.label || '',
    is_enabled: entry.is_enabled,
    ticket_no: entry.ticket_no || '',
    expires_at: entry.expires_at ? new Date(entry.expires_at).getTime() : null,
    description: entry.description || '',
  }
}

export function parseBulkCidrs(raw: string): EditableWhitelistRow[] {
  const lines = raw
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean)
  const parsed: EditableWhitelistRow[] = []
  for (const line of lines) {
    // Support formats: "1.2.3.4 # 备注", "1.2.3.0/24 客户A", or comma-separated IPs
    if (line.includes('#')) {
      const [left, ...rest] = line.split('#')
      const label = rest.join('#').trim()
      for (const token of left.split(/[,，;；\s]+/).filter(Boolean)) {
        parsed.push({
          source_cidr: token,
          label,
          is_enabled: true,
          ticket_no: '',
          expires_at: null,
          description: '',
        })
      }
    } else if (/[,，;；]/.test(line)) {
      for (const token of line.split(/[,，;；]+/).map((s) => s.trim()).filter(Boolean)) {
        const [cidr, ...rest] = token.split(/\s+/)
        parsed.push({
          source_cidr: cidr,
          label: rest.join(' '),
          is_enabled: true,
          ticket_no: '',
          expires_at: null,
          description: '',
        })
      }
    } else {
      const [cidr, ...rest] = line.split(/\s+/)
      parsed.push({
        source_cidr: cidr,
        label: rest.join(' '),
        is_enabled: true,
        ticket_no: '',
        expires_at: null,
        description: '',
      })
    }
  }
  return parsed
}

export function toEntryPayload(rows: EditableWhitelistRow[]): WhitelistEntryInput[] {
  return rows
    .filter((r) => r.source_cidr.trim())
    .map((r) => ({
      source_cidr: r.source_cidr.trim(),
      label: r.label.trim() || null,
      is_enabled: r.is_enabled,
      ticket_no: r.ticket_no.trim() || null,
      expires_at: r.expires_at ? new Date(r.expires_at).toISOString() : null,
      description: r.description.trim() || null,
    }))
}
