/** Installed release version in General Settings, with hidden 5-click unlock in Desktop. */
import { useCallback, useState } from 'react'
import { Button, Modal } from '@deepseek-ai/dsh-client-ui-primitives/client'
import type { InjectFace, PropsLocale, PropsRuntime } from '@deepseek-ai/dsh-client-ui-slots/client'
import type { DesktopChannelSource } from './desktop-channel-source.ts'
import css from './CurrentVersionRow.module.css'

const UNLOCK_CLICKS_REQUIRED = 5

/** Channel observation, optional Desktop unlock, and the packaged Tako product version. */
export interface CurrentVersionRowInjected {
  hooks: { channel: DesktopChannelSource['store'] }
  unlock?: () => Promise<void>
  openDesktopUpdate?: () => void
  /** Packaged DSH Tako application version; absent in the browser. */
  productVersion?: string
}

/** Props for CurrentVersionRow in Web (inactive channel store, no unlock) and Desktop (live channel store + unlock). */
export type CurrentVersionRowProps =
  PropsRuntime<'settings.general.group.updates.item'> &
  PropsLocale<'settings'> &
  InjectFace<CurrentVersionRowInjected>

/**
 * Render Desktop product + kernel versions, or the Web client build version.
 * Clicking the version label 5 times in Desktop opens the unlock confirmation.
 * Partial builds without any version metadata omit the row.
 * @param props - runtime share, localized copy, channel observation, and optional Desktop product version and updater.
 * @returns the version label(s) and confirmation modal, or nothing when build metadata is absent.
 */
export function CurrentVersionRow({ t, useChannel, unlock, openDesktopUpdate, productVersion }: CurrentVersionRowProps) {
  const snapshot = useChannel(value => value)
  const [clicks, setClicks] = useState(0)
  const [confirming, setConfirming] = useState(false)
  const dismiss = useCallback((): void => { setConfirming(false) }, [])
  const confirmUnlock = useCallback((): void => {
    setConfirming(false)
    /* v8 ignore next -- the confirmation renders only behind a channel state that carries the injected unlock */
    if (unlock === undefined) return
    void unlock()
  }, [unlock])
  const version = process.env.DSH_CLIENT_VERSION
  const check = openDesktopUpdate === undefined ? null : (
    <button type="button" className={css.check} onClick={() => { openDesktopUpdate() }}>
      {t('general.checkUpdates')}
    </button>
  )
  const state = snapshot.state
  const canUnlock = unlock !== undefined
    && state !== undefined
    && !state.unlocked
    && !state.changing
    && state.error === undefined
    && snapshot.pending === undefined
    && !snapshot.failed
  const countUnlock = canUnlock ? () => {
    const next = clicks + 1
    if (next >= UNLOCK_CLICKS_REQUIRED) {
      setClicks(0)
      setConfirming(true)
    } else {
      setClicks(next)
    }
  } : undefined
  const confirmation = canUnlock && (
    <Modal
      open={confirming}
      tone="warning"
      title={t('desktop.channel.unlock.title')}
      description={t('desktop.channel.unlock.description')}
      closeLabel={t('close')}
      onClose={dismiss}
      backdropBlur={false}
      footer={(
        <>
          <Button variant="outline" data-modal-autofocus onClick={dismiss}>
            {t('desktop.channel.unlock.cancel')}
          </Button>
          <Button
            variant="primary"
            onClick={confirmUnlock}
          >
            {t('desktop.channel.unlock.confirm')}
          </Button>
        </>
      )}
    />
  )
  if (productVersion !== undefined && productVersion !== '') {
    return (
      <>
        <div className={css.stack}>
          <div className={css.row} onClick={countUnlock}>
            <span>{t('general.productVersion', { version: productVersion })}</span>
            {check}
          </div>
          {version === undefined ? null : (
            <div className={css.kernel}>{t('general.kernelVersion', { version })}</div>
          )}
        </div>
        {confirmation}
      </>
    )
  }
  if (version === undefined) return null
  return (
    <>
      <div className={css.row} onClick={countUnlock}>
        <span>{t('general.currentVersion', { version })}</span>
        {check}
      </div>
      {confirmation}
    </>
  )
}
