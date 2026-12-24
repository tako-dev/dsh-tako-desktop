/** Committed install icon dimensions and the generator's SVG crop and safe-zone scale. */
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'
import {
  APP_ICON_VARIANTS, ICON_OUTPUT_DIRECTORY, MASKABLE_ARTWORK_SCALE, TILE_SOURCE,
  maskableDocument, roundedDocument, tileDocument,
} from '../scripts/render-app-icons.ts'
import { pngSize } from './png-size.ts'

describe('web install icons', () => {
  it('ships every declared variant at its declared edge', async () => {
    for (const variant of APP_ICON_VARIANTS) {
      expect(pngSize(await readFile(join(ICON_OUTPUT_DIRECTORY, variant.file))))
        .toEqual([variant.size, variant.size])
    }
  })

  it('crops the desktop margin, squares the opaque tile, and scales only the maskable artwork', async () => {
    const source = await readFile(TILE_SOURCE, 'utf8')
    const tile = tileDocument(source)
    const maskable = maskableDocument(source)
    expect(tile).toContain('viewBox="40 32 1024 1024"')
    expect(tile).toContain('<rect id="icon-tile-bg" width="1024" height="1024" rx="0"')
    expect(tile).not.toContain(`scale(${MASKABLE_ARTWORK_SCALE})`)
    expect(tile).toContain('<g id="icon-artwork">')
    expect(tile).toContain(source.match(/<image\b[^>]*>/u)![0])
    expect(tile).toContain(source.match(/<defs>[\s\S]*<\/defs>/u)![0])
    expect(maskable).toContain(`transform="translate(512 512) scale(${MASKABLE_ARTWORK_SCALE}) translate(-512 -512)"`)
  })

  it('rounds the full tile with the macOS corner geometry and unscaled artwork', async () => {
    const source = await readFile(TILE_SOURCE, 'utf8')
    const rounded = roundedDocument(source)
    const macos = await readFile(new URL('../../desktop/resources/icon-macos.svg', import.meta.url), 'utf8')
    expect(rounded).toContain('viewBox="40 32 1024 1024"')
    expect(rounded).toContain('<g id="icon-tile" clip-path="url(#install-tile-clip)"')
    expect(rounded).toContain('<clipPath id="install-tile-clip"><rect x="0" y="0" width="1024" height="1024" rx="220"/></clipPath>')
    expect(rounded).not.toContain(`scale(${MASKABLE_ARTWORK_SCALE})`)
    expect(rounded).toContain(source.match(/<image\b[^>]*>/u)![0])
    expect(rounded).toContain('<g id="icon-artwork">')
    const corner = rounded.match(/<clipPath\b[^>]*><rect\b[^>]*\brx="([^"]+)"/u)![1]
    const tileRects = [...macos.matchAll(/<rect\b[^>]*\bwidth="1024"[^>]*\bheight="1024"[^>]*>/gu)]
    expect(tileRects).toHaveLength(1)
    expect(tileRects.map(rect => rect[0].match(/\brx="([^"]+)"/u)?.[1]))
      .toEqual([corner])
  })

  it('clips the tile when another group precedes it', async () => {
    const source = await readFile(TILE_SOURCE, 'utf8')
    const precedingGroup = '<g><rect width="1" height="1"/></g>'
    const rounded = roundedDocument(source.replace(
      '<g id="icon-tile"',
      `${precedingGroup}<g id="icon-tile"`,
    ))
    expect(rounded).toContain(`${precedingGroup}<g id="icon-tile" clip-path="url(#install-tile-clip)"`)
  })

  it('preserves attributes on the source definitions', async () => {
    const source = await readFile(TILE_SOURCE, 'utf8')
    expect(roundedDocument(source.replace('<defs>', '<defs id="tile-definitions">')))
      .toContain('<defs id="tile-definitions"><clipPath id="install-tile-clip">')
  })

  it('rejects a source without the definitions needed by the rounded tile', async () => {
    const source = await readFile(TILE_SOURCE, 'utf8')
    expect(() => roundedDocument(source.replace(/<defs>[\s\S]*<\/defs>/u, '')))
      .toThrow(/no definitions element/)
  })

  it('rejects non-PNG bytes and incomplete image headers', () => {
    expect(() => pngSize(Buffer.from('<svg/>'))).toThrow(/PNG IHDR/)
    expect(() => pngSize(Buffer.alloc(33))).toThrow(/PNG IHDR/)
  })

  it('fails loudly on a source without the tile it transforms', () => {
    expect(() => tileDocument('')).toThrow(/no root element/)
    expect(() => tileDocument('<svg></svg>')).toThrow(/no tile group/)
    expect(() => tileDocument('<svg><g id="icon-tile"></g></svg>')).toThrow(/no tile background rect/)
    expect(() => maskableDocument('<svg><defs></defs><g id="icon-tile"><rect id="icon-tile-bg" rx="220"/></g></svg>'))
      .toThrow(/no artwork group/)
  })
})
