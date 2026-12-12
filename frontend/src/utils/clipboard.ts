import { getCurrentInstance, h, onBeforeUnmount } from 'vue'
import { NInput, useDialog, useMessage, type DialogReactive, type InputInst } from 'naive-ui'

const FOCUS_TRAP_SELECTOR = '.n-modal, .n-drawer, .n-dialog, [role="dialog"], [aria-modal="true"]'
const FALLBACK_HINT = '当前浏览器环境限制了自动写入剪贴板，请点击下方「一键复制」或按 Ctrl+C / ⌘+C 复制：'

export interface CopyOptions {
  successMessage?: string
  fallbackTitle?: string
  autoCloseMs?: number
  expiresAt?: number
}

function isElementHidden(el: HTMLElement): boolean {
  let cur: HTMLElement | null = el
  while (cur && cur !== document.body) {
    if (cur.hidden || cur.style.display === 'none' || cur.style.visibility === 'hidden') {
      return true
    }
    if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
      const style = window.getComputedStyle(cur)
      if (style.display === 'none' || style.visibility === 'hidden') {
        return true
      }
    }
    cur = cur.parentElement
  }
  return false
}

function parseZIndex(raw: string | null | undefined): number | null {
  if (!raw || raw === 'auto') return null
  const parsed = Number.parseInt(raw, 10)
  return Number.isNaN(parsed) ? null : parsed
}

function getEffectiveZIndex(el: HTMLElement): number {
  let highest = 0
  let found = false
  let cur: HTMLElement | null = el
  while (cur && cur !== document.body) {
    let z = parseZIndex(cur.style.zIndex)
    if (z === null && typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
      z = parseZIndex(window.getComputedStyle(cur).zIndex)
    }
    if (z !== null && (!found || z > highest)) {
      highest = z
      found = true
    }
    cur = cur.parentElement
  }
  return highest
}

/**
 * Locate the topmost focus-trap DOM container for mounting the temporary <textarea>.
 * Naive UI modals/drawers/dialogs use VLazyTeleport + dynamic z-index (vdirs zindexable),
 * so when activeElement is document.body (e.g. Safari button clicks), we select the
 * visible trap container with the highest effective z-index (breaking ties by DOM order).
 */
export function findCopyContainer(
  activeEl: Element | null = typeof document !== 'undefined' ? document.activeElement : null,
): HTMLElement | null {
  if (typeof document === 'undefined') return null

  const closestTrap = activeEl?.closest?.(FOCUS_TRAP_SELECTOR)
  if (closestTrap instanceof HTMLElement && !isElementHidden(closestTrap)) {
    return closestTrap
  }

  const traps = document.querySelectorAll(FOCUS_TRAP_SELECTOR)
  let best: HTMLElement | null = null
  let bestZ = Number.NEGATIVE_INFINITY
  for (let i = 0; i < traps.length; i += 1) {
    const candidate = traps[i]
    if (candidate instanceof HTMLElement && !isElementHidden(candidate)) {
      const z = getEffectiveZIndex(candidate)
      if (!best || z >= bestZ) {
        best = candidate
        bestZ = z
      }
    }
  }

  return best || document.body
}

export function copyViaExecCommand(text: string): boolean {
  if (typeof document === 'undefined' || typeof document.execCommand !== 'function') {
    return false
  }

  const container = findCopyContainer(document.activeElement)
  if (!container) return false

  const prevActive = document.activeElement instanceof HTMLElement ? document.activeElement : null
  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.setAttribute('readonly', '')
  textarea.setAttribute('aria-hidden', 'true')
  textarea.tabIndex = -1
  textarea.style.position = 'fixed'
  textarea.style.top = '0'
  textarea.style.left = '0'
  textarea.style.width = '2em'
  textarea.style.height = '2em'
  textarea.style.padding = '0'
  textarea.style.border = 'none'
  textarea.style.outline = 'none'
  textarea.style.boxShadow = 'none'
  textarea.style.background = 'transparent'
  textarea.style.opacity = '0'
  textarea.style.fontSize = '16px'
  textarea.style.pointerEvents = 'none'

  container.appendChild(textarea)
  try {
    textarea.focus({ preventScroll: true })
    textarea.select()
    textarea.setSelectionRange(0, text.length)
    return Boolean(document.execCommand('copy'))
  } catch {
    return false
  } finally {
    textarea.remove()
    if (prevActive && prevActive.isConnected) {
      try {
        prevActive.focus({ preventScroll: true })
      } catch {
        // Ignore focus restoration errors
      }
    }
  }
}

export async function writeClipboardText(text: string, isCurrent = () => true): Promise<boolean> {
  if (!text) return false

  if (
    typeof window !== 'undefined' &&
    window.isSecureContext &&
    typeof navigator !== 'undefined' &&
    typeof navigator.clipboard?.writeText === 'function'
  ) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // Fall through to execCommand fallback
    }
  }

  return isCurrent() && copyViaExecCommand(text)
}

export function useClipboard() {
  const message = useMessage()
  const dialog = useDialog()

  let generation = 0
  let activeDialog: DialogReactive | null = null
  let autoCloseTimer: ReturnType<typeof setTimeout> | null = null
  let selectTimer: ReturnType<typeof setTimeout> | null = null

  function clearTimers() {
    if (autoCloseTimer) {
      clearTimeout(autoCloseTimer)
      autoCloseTimer = null
    }
    if (selectTimer) {
      clearTimeout(selectTimer)
      selectTimer = null
    }
  }

  function closeFallback() {
    generation++
    clearTimers()
    if (activeDialog) {
      const current = activeDialog
      activeDialog = null
      current.destroy()
    }
  }

  if (getCurrentInstance()) {
    onBeforeUnmount(closeFallback)
  }

  async function copy(text: string | null | undefined, options?: string | CopyOptions): Promise<boolean> {
    if (!text) return false

    const opts: CopyOptions = typeof options === 'string' ? { successMessage: options } : (options || {})
    const successMsg = opts.successMessage || '已复制到剪贴板'

    closeFallback()
    const request = generation
    const expiresAt = opts.expiresAt ?? (opts.autoCloseMs ? Date.now() + opts.autoCloseMs : Infinity)
    const isCurrent = () => request === generation && Date.now() < expiresAt
    if (!isCurrent()) return false
    const ok = await writeClipboardText(text, isCurrent)
    if (!isCurrent()) return false
    if (ok) {
      message.success(successMsg)
      return true
    }

    let inputInst: InputInst | null = null
    let initialSelected = false
    const selectAll = () => {
      try {
        inputInst?.focus()
        inputInst?.select()
      } catch {
        // Ignore focus/select errors
      }
    }

    const isMultiline = text.includes('\n')
    const handleFinish = () => {
      if (request !== generation) return
      generation++
      clearTimers()
      activeDialog = null
    }

    activeDialog = dialog.info({
      title: opts.fallbackTitle || '请手动复制',
      positiveText: '一键复制',
      negativeText: '关闭',
      onClose: handleFinish,
      onNegativeClick: handleFinish,
      content: () =>
        h('div', { class: 'space-y-2.5' }, [
          h('div', { class: 'text-xs text-gray-600' }, FALLBACK_HINT),
          h(NInput, {
            ref: (inst: unknown) => {
              inputInst = inst as InputInst | null
              if (inputInst && !initialSelected) {
                initialSelected = true
                selectTimer = setTimeout(selectAll, 30)
              }
            },
            value: text,
            readonly: true,
            type: isMultiline ? 'textarea' : 'text',
            autosize: isMultiline ? { minRows: 2, maxRows: 6 } : undefined,
            inputProps: { class: 'font-mono text-xs' },
            onClick: selectAll,
          }),
        ]),
      onPositiveClick: async () => {
        if (!isCurrent()) return true
        // Run execCommand('copy') synchronously first within the fresh click event stack
        // so async Clipboard API rejections cannot consume transient user activation.
        const syncOk = copyViaExecCommand(text)
        const retried = syncOk || (await writeClipboardText(text, isCurrent))
        if (!isCurrent()) return true
        if (retried) {
          handleFinish()
          message.success(successMsg)
          return true
        }
        selectAll()
        message.warning('自动复制受限，已为您全选内容，请按 Ctrl+C / ⌘+C 复制')
        return false
      },
    })

    if (Number.isFinite(expiresAt)) {
      autoCloseTimer = setTimeout(closeFallback, Math.max(0, expiresAt - Date.now()))
    }

    return false
  }

  return { copy, closeFallback }
}
