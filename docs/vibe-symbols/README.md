# AgenticContext symbol reference

Documentation version: `v1.2.0` · 30 Dec 2026

Start with the [36 controls](control-index.tsv). Look up an asset in the
[113 existing symbols](catalog.tsv) or compare [36 design candidates](index.tsv).
The `style_token` column maps 23 entries to Settings → Style tokens.
A dash means there is no project-specific entry in that field.

| Control | Choice | Candidate IDs |
| --- | --- | --- |
| D37 Tunnel setup | Keep adding a folder, removing its registration and losing access distinct. | X017, X018, X019 |
| D53 Connection status | Separate waiting, rejection and an unreachable service. | X002, X003, X011 |
| D52 Local resources | Distinguish a saved prompt from the action to save it. | X020, X021 |
| D43 Currency amount | Keep CNY in the label. The existing E02 and E04 use yen-named glyphs. | X081, X082 |

The [49 source references](evidence.tsv) point to the UI contexts for 34
candidates at commit `bede62fb72bbf53ac7e373179559d75fa5372f96`. X007
(expiration) and X096 (unspecified call direction) are proposals only.
A reference identifies the reason for a design choice. It does not establish
that a candidate is already rendered. Line numbers start at one. The hash
covers the UTF-8 source line after trimming surrounding whitespace.

Seven original IDs refer to Apple-specific products or features. See the
`apple_specific_alternative` column for generic options. For example, use
X030 to represent audio without implying the source is Apple Messages.

## Use the reference offline

The tables work without a manual. Page numbers for controls and existing
symbols refer to Vibe Controls v1.1.0. X numbers refer to the Vibe Symbol
Reserve v1.2.0 supplement. IDs retain their original numbers, including gaps
and suffixes. The catalog covers existing files, embedded CSS glyphs and
reserved assets. Presence alone does not imply use.

If you already have the local manuals, run [extract.py](extract.py) from
this directory. Set `MANUALS` to their directory first. PDF input requires
`pypdf`. The standalone supplement ZIP works with the Python standard library.

```sh
python3 extract.py "$MANUALS/Vibe-Controls-Letter-v1.1.0.pdf"
python3 extract.py "$MANUALS/Vibe-Symbol-Reserve-Letter-v1.2.0.pdf"
python3 extract.py "$MANUALS/Vibe-Symbol-Reserve-v1.2.0.zip" X034 --out "$MANUALS/page-ranges"
```

The first two commands check the source checksum and every project symbol in
that edition. The last command writes one SVG and a JSON copy of its project
row into a new directory outside the checkout. The tool rejects IDs outside
this project and entries with an Apple-specific alternative, including
`text-only`. Keep the manuals, archives and extractions local.

## Source and usage

The reserve uses monochrome paths derived from Apple SF Symbols 27.3
(build 157), Regular Large at 20 pt. The platform columns describe native
monochrome availability. The original audit verified the command-line tool
and a separate framework individually. An additional framework prevented
verification of the full application bundle.

For permitted Apple UI design work, review the applicable license and
[Apple's symbol guidance](https://developer.apple.com/design/human-interface-guidelines/sf-symbols/).
This index grants no rights to publish glyphs or use them across platforms.
Do not use symbols as app icons, logos or trademarks.
