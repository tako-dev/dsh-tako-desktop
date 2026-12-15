/** Official DeepSeek Harness occupants: the profile-gated sidebar brand slots, the home whale frame layer, and the DSH Tako hero. */
import type { Context as ClientContext } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-client-locale/client'
import type {} from '@deepseek-ai/dsh-client-ui-renderer/client'
import type {} from '@deepseek-ai/dsh-client-ui-sidebar/client'
import type {} from '@deepseek-ai/dsh-client-ui-conversation/client'
import { PixelWhale } from './home-whale/PixelWhale.tsx'
import { OfficialBrandMark, OfficialBrandName, TakoBrandMark, TakoBrandName, TakoHeroTitle } from './Brand.tsx'
import { en, zh, type TakoBrandKey } from './locales.ts'

declare module '@deepseek-ai/dsh-client-ui-slots/client' {
  interface LocaleNamespaceMap {
    /** DSH Tako hero copy. */
    'brand.tako': TakoBrandKey
  }
}

/** Page global the Tako bundle injects when the active profile is Tako-backed (DSH Tako Desktop). */
const TAKO_PROFILE_GLOBAL = '__DSH_TAKO_PROFILE__'

/** Dictionary namespace for the DSH Tako hero copy. */
const TAKO_NS = 'brand.tako'

/** Required services: the UI slot registry, the dictionary the DSH Tako hero reads,
 * and `theme`, whose owner publishes the `useTheme` prop the whale reads.
 */
export const inject = ['slots', 'locale', 'theme']

/**
 * Fill the sidebar brand slots as one declaration-aware registration set, frame
 * the blank home with the whale decoration, and let the DSH Tako profile replace
 * the hero mark and headline with its own.
 * @param ctx - Client root context.
 */
export function apply(ctx: ClientContext): void {
  ctx.slots.inject('conversation.hero.frame', () => ctx.slots.register({
    name: 'conversation.hero.frame',
    id: 'pixel-whale',
  }, PixelWhale))
  // DSH Tako shows its own product brand, in any build profile, instead of the official mark.
  const tako = (globalThis as Partial<Record<typeof TAKO_PROFILE_GLOBAL, unknown>>)[TAKO_PROFILE_GLOBAL] === true
  if (!tako && process.env.DSH_CLIENT_BUILD_PROFILE !== 'official') return
  const Mark = tako ? TakoBrandMark : OfficialBrandMark
  const Name = tako ? TakoBrandName : OfficialBrandName
  ctx.slots.inject('sidebar.brand.mark', () =>
    ctx.slots.inject('sidebar.brand.name', function* () {
      yield ctx.slots.register({ name: 'sidebar.brand.mark' }, Mark)
      yield ctx.slots.register({ name: 'sidebar.brand.name' }, Name)
    }))
  if (!tako) return
  ctx.effect(() => ctx.locale.register(TAKO_NS, { en, zh }), 'brand: DSH Tako dictionaries')
  ctx.slots.inject('conversation.hero.brand.mark', () =>
    ctx.slots.inject('conversation.hero.brand.title', function* () {
      yield ctx.slots.register({ name: 'conversation.hero.brand.mark' }, TakoBrandMark)
      yield ctx.slots.register({ name: 'conversation.hero.brand.title', locale: TAKO_NS }, TakoHeroTitle)
    }))
}
