# Editor support for FFL

| Directory | What |
|---|---|
| [`vscode-ffl/`](vscode-ffl/) | The TextMate grammar (`syntaxes/ffl.tmLanguage.json`) and language configuration, packaged as a VS Code extension. The one home of the grammar: the IntelliJ plugin bundles a copy at build time. |
| [`intellij-ffl/`](intellij-ffl/) | IntelliJ plugin: colouring, the `fw ffl lsp` diagnostics/completion/hover through LSP4IJ, and an FFL Catalog tool window. |

Setup for every editor: [docs/guides/editor-setup.md](../docs/guides/editor-setup.md).

`vscode-ffl/scripts/check-grammar.js` tokenizes `.ffl` files with
`vscode-textmate` and fails if one ends inside an open block (a `script { }`,
comment or string that never closed) or a keyword is not coloured as one. On
2026-11-30 it passed on all 254 `.ffl` files in this repository and the `fwh_*`
domains.
