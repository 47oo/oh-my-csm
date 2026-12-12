import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, nextTick } from 'vue'
import { mount } from '@vue/test-utils'
import { resolveRelatedCardCopyText } from '../src/api/assets'
import {
  copyViaExecCommand,
  findCopyContainer,
  useClipboard,
  writeClipboardText,
} from '../src/utils/clipboard'

const mockMessageSuccess = vi.fn()
const mockMessageWarning = vi.fn()
const mockDialogDestroy = vi.fn()
const mockDialogInfo = vi.fn(() => ({ destroy: mockDialogDestroy }))

vi.mock('naive-ui', async () => {
  const actual = await vi.importActual<typeof import('naive-ui')>('naive-ui')
  return {
    ...actual,
    useMessage: () => ({
      success: mockMessageSuccess,
      warning: mockMessageWarning,
    }),
    useDialog: () => ({
      info: mockDialogInfo,
    }),
  }
})

function setSecureContext(value: boolean) {
  Object.defineProperty(window, 'isSecureContext', {
    configurable: true,
    value,
  })
}

function setNavigatorClipboard(value: unknown) {
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value,
  })
}

function setExecCommand(fn: ((commandId: string) => boolean) | undefined) {
  Object.defineProperty(document, 'execCommand', {
    configurable: true,
    value: fn,
  })
}

describe('clipboard utility', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    mockMessageSuccess.mockReset()
    mockMessageWarning.mockReset()
    mockDialogDestroy.mockReset()
    mockDialogInfo.mockClear()
    setSecureContext(true)
    setNavigatorClipboard(undefined)
    setExecCommand(undefined)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('uses navigator.clipboard.writeText in a secure context', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    setSecureContext(true)
    setNavigatorClipboard({ writeText })

    const ok = await writeClipboardText('https://ops.internal.local')
    expect(ok).toBe(true)
    expect(writeText).toHaveBeenCalledWith('https://ops.internal.local')
  })

  it('falls back to execCommand over non-HTTPS HTTP when navigator.clipboard is undefined', async () => {
    setSecureContext(false)
    setNavigatorClipboard(undefined)

    let copiedValue = ''
    const execCommand = vi.fn(() => {
      const active = document.activeElement as HTMLTextAreaElement | null
      copiedValue = active?.value || ''
      return true
    })
    setExecCommand(execCommand)

    const ok = await writeClipboardText('10.20.30.40')
    expect(ok).toBe(true)
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(copiedValue).toBe('10.20.30.40')
    expect(document.querySelector('textarea')).toBeNull()
  })

  it('falls back to execCommand when navigator.clipboard.writeText rejects', async () => {
    const writeText = vi.fn().mockRejectedValue(new DOMException('Not focused', 'NotAllowedError'))
    setSecureContext(true)
    setNavigatorClipboard({ writeText })

    const execCommand = vi.fn(() => true)
    setExecCommand(execCommand)

    const ok = await writeClipboardText('csm_secret_token')
    expect(ok).toBe(true)
    expect(writeText).toHaveBeenCalledOnce()
    expect(execCommand).toHaveBeenCalledWith('copy')
  })

  it('mounts the temporary textarea inside an active Naive UI drawer or modal focus trap', () => {
    const drawer = document.createElement('div')
    drawer.className = 'n-drawer'
    const btn = document.createElement('button')
    drawer.appendChild(btn)
    document.body.appendChild(drawer)
    btn.focus()

    let mountedParent: HTMLElement | null = null
    setExecCommand(
      vi.fn(() => {
        const ta = document.querySelector('textarea')
        mountedParent = ta?.parentElement || null
        return true
      }),
    )

    expect(findCopyContainer(btn)).toBe(drawer)
    const ok = copyViaExecCommand('aa:bb:cc:dd:ee:ff')
    expect(ok).toBe(true)
    expect(mountedParent).toBe(drawer)
    expect(document.activeElement).toBe(btn)
  })

  it('selects the highest z-index visible overlay even if mounted earlier in DOM (VLazyTeleport)', () => {
    const hiddenWrapper = document.createElement('div')
    hiddenWrapper.style.display = 'none'
    hiddenWrapper.style.zIndex = '9999'
    const hiddenModal = document.createElement('div')
    hiddenModal.className = 'n-modal'
    hiddenWrapper.appendChild(hiddenModal)

    // Mounted earlier, reopened on top with higher z-index
    const topWrapper = document.createElement('div')
    topWrapper.style.zIndex = '2005'
    const topDrawer = document.createElement('div')
    topDrawer.className = 'n-drawer'
    topWrapper.appendChild(topDrawer)

    // Mounted later in DOM, sitting underneath with lower z-index
    const lowerWrapper = document.createElement('div')
    lowerWrapper.style.zIndex = '2002'
    const lowerDrawer = document.createElement('div')
    lowerDrawer.className = 'n-drawer'
    lowerWrapper.appendChild(lowerDrawer)

    document.body.appendChild(hiddenWrapper)
    document.body.appendChild(topWrapper)
    document.body.appendChild(lowerWrapper)

    expect(findCopyContainer(document.body)).toBe(topDrawer)
  })

  it('renders readonly pre-selected input in fallback dialog and runs execCommand synchronously on retry', async () => {
    vi.useFakeTimers()
    setSecureContext(true)

    let inSyncClickStack = false
    const writeText = vi.fn(
      () =>
        new Promise<void>((_, reject) => {
          setTimeout(() => reject(new DOMException('Blocked by policy', 'NotAllowedError')), 10)
        }),
    )
    setNavigatorClipboard({ writeText })

    const execCommand = vi.fn(() => inSyncClickStack)
    setExecCommand(execCommand)

    let copyFn!: ReturnType<typeof useClipboard>['copy']
    const Harness = defineComponent({
      setup() {
        copyFn = useClipboard().copy
        return () => null
      },
    })
    mount(Harness)

    const copyPromise = copyFn('10.0.0.15', {
      successMessage: '下一个空闲 IP: 10.0.0.15（已复制）',
      fallbackTitle: '下一个空闲 IP (10.0.0.0/24)',
    })
    await vi.advanceTimersByTimeAsync(20)
    const ok = await copyPromise

    expect(ok).toBe(false)
    expect(mockDialogInfo).toHaveBeenCalledOnce()

    const dialogArgs = (mockDialogInfo.mock.calls as unknown as Array<[Record<string, any>]>)[0][0]
    expect(dialogArgs.title).toBe('下一个空闲 IP (10.0.0.0/24)')
    expect(dialogArgs.positiveText).toBe('一键复制')

    // Mount the fallback dialog content VNode and verify readonly input & auto-select timer
    const focusSpy = vi.spyOn(HTMLInputElement.prototype, 'focus')
    const selectSpy = vi.spyOn(HTMLInputElement.prototype, 'select')
    const ContentWrapper = defineComponent({
      render: () => h('div', [dialogArgs.content()]),
    })
    const contentMount = mount(ContentWrapper, { attachTo: document.body })
    await nextTick()
    vi.advanceTimersByTime(50)

    const inputEl = contentMount.find('input')
    expect(inputEl.exists()).toBe(true)
    expect((inputEl.element as HTMLInputElement).value).toBe('10.0.0.15')
    expect((inputEl.element as HTMLInputElement).readOnly).toBe(true)
    expect(focusSpy).toHaveBeenCalled()
    expect(selectSpy).toHaveBeenCalled()

    // Clicking the input re-triggers selection
    selectSpy.mockClear()
    await inputEl.trigger('click')
    expect(selectSpy).toHaveBeenCalled()

    // When synchronous and async writes both fail, warns and keeps dialog open
    const blockedPromise = dialogArgs.onPositiveClick()
    await vi.advanceTimersByTimeAsync(20)
    expect(await blockedPromise).toBe(false)
    expect(mockMessageWarning).toHaveBeenCalledOnce()

    // Clicking "一键复制" runs execCommand synchronously before any async writeText rejection
    inSyncClickStack = true
    const retryPromise = dialogArgs.onPositiveClick()
    inSyncClickStack = false
    const retryResult = await retryPromise
    expect(retryResult).toBe(true)
    expect(mockMessageSuccess).toHaveBeenCalledWith('下一个空闲 IP: 10.0.0.15（已复制）')

    contentMount.unmount()
  })

  it('ignores clipboard failures after cancellation or expiry, including the legacy fallback', async () => {
    vi.useFakeTimers()
    const exec = vi.fn(() => false)
    setExecCommand(exec)
    setNavigatorClipboard({
      writeText: () => new Promise((_, reject) => setTimeout(() => reject(new Error('blocked')), 200)),
    })
    const clipboard = useClipboard()
    const cancelled = clipboard.copy('closed')
    clipboard.closeFallback()
    const expired = clipboard.copy('expired', { expiresAt: Date.now() + 100 })
    await vi.advanceTimersByTimeAsync(200)
    expect(await cancelled).toBe(false)
    expect(await expired).toBe(false)
    expect(exec).not.toHaveBeenCalled()
    expect(mockDialogInfo).not.toHaveBeenCalled()

    const pending = clipboard.copy('visible', { expiresAt: Date.now() + 250 })
    await vi.advanceTimersByTimeAsync(200)
    await pending
    expect(mockDialogInfo).toHaveBeenCalledOnce()
    await vi.advanceTimersByTimeAsync(50)
    expect(mockDialogDestroy).toHaveBeenCalledOnce()
  })

  it('auto-destroys sensitive fallback dialogs on autoCloseMs, closeFallback, and component unmount', async () => {
    vi.useFakeTimers()
    setSecureContext(false)
    setNavigatorClipboard(undefined)
    setExecCommand(vi.fn(() => false))

    let clipboard!: ReturnType<typeof useClipboard>
    const Harness = defineComponent({
      setup() {
        clipboard = useClipboard()
        return () => null
      },
    })
    const wrapper = mount(Harness)

    await clipboard.copy('super-secret-1', { autoCloseMs: 5000 })
    expect(mockDialogDestroy).not.toHaveBeenCalled()

    vi.advanceTimersByTime(5000)
    expect(mockDialogDestroy).toHaveBeenCalledTimes(1)

    await clipboard.copy('super-secret-2', { autoCloseMs: 15000 })
    clipboard.closeFallback()
    expect(mockDialogDestroy).toHaveBeenCalledTimes(2)

    await clipboard.copy('super-secret-3')
    wrapper.unmount()
    expect(mockDialogDestroy).toHaveBeenCalledTimes(3)
  })

  it('resolves related URL cards to full_url unless cross-group restricted', () => {
    expect(
      resolveRelatedCardCopyText({
        entity_type: 'url',
        title: '管理后台',
        subtitle: 'https://admin.example.com/login',
        is_cross_group_summary: false,
      }),
    ).toBe('https://admin.example.com/login')

    expect(
      resolveRelatedCardCopyText({
        entity_type: 'url',
        title: '管理后台',
        subtitle: 'https://admin.example.com/login',
        is_cross_group_summary: true,
      }),
    ).toBe('管理后台')

    expect(
      resolveRelatedCardCopyText({
        entity_type: 'ip',
        title: '10.0.0.8',
        subtitle: '业务主IP',
        is_cross_group_summary: false,
      }),
    ).toBe('10.0.0.8')
  })
})
