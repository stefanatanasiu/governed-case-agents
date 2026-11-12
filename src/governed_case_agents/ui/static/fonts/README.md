# Fonts

Two typefaces, shipped unmodified from their official releases and served from this folder, so the console needs no
font service and keeps its strict Content Security Policy. Both are licensed under the SIL Open Font License 1.1.

| File | Typeface | Source | SHA-256 | Licence |
|---|---|---|---|---|
| `InterVariable.woff2` | Inter 4.1, the interface | [rsms/inter v4.1](https://github.com/rsms/inter/releases/tag/v4.1), `Inter-4.1.zip`, `web/` | `693b77d4f32ee9b8bfc995589b5fad5e99adf2832738661f5402f9978429a8e3` | [LICENSE-Inter.txt](LICENSE-Inter.txt) |
| `SourceSerif4Variable-Roman.ttf.woff2` | Source Serif 4.005, court documents and the parties' text | [adobe-fonts/source-serif 4.005R](https://github.com/adobe-fonts/source-serif/releases/tag/4.005R), `WOFF2/VAR/` on the `release` branch | `940a76eda1388de39d38c8e7a79bf6ea058a387faee0a9f33c8d25c6ba05e1be` | [LICENSE-SourceSerif4.md](LICENSE-SourceSerif4.md) |

Source Serif has a Reserved Font Name, so it is kept as released: subsetting it would make a modified version that must
be renamed. The console tells browsers to cache font files for a year, so `console.css` and the preload in
`templates/_head.html` ask for each one with its version (`?v=4.1`, `?v=4.005`); change that when replacing a font.
