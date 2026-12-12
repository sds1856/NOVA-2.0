# Third-party assets bundled with the NOVA desktop UI

All bundled assets are free and open source. None of them needs a paid licence or a
network connection: they are loaded from this folder at start-up.

| Asset | Files | Licence | Source |
|---|---|---|---|
| Space Grotesk (Medium, Bold) | `fonts/SpaceGrotesk-*.ttf` | SIL Open Font License 1.1 (`fonts/OFL.txt`) | https://github.com/floriankarsten/space-grotesk |
| Lucide icons (a subset, unmodified SVG files) | `icons/lucide/*.svg` | ISC; icons derived from Feather also MIT (`icons/lucide/LICENSE`) | https://lucide.dev (npm package `lucide-static` 1.91.0) |
| NOVA application icon | `icons/nova.svg` | Original artwork for this project | — |

The main interface font, Segoe UI Variable (falling back to Segoe UI), is a Windows
system font. It is used from the system and is not bundled.

At run time the icons are recoloured: `currentColor` is replaced with a theme colour. The
files on disk are unchanged.
