# Writing FFL in an editor

`fw ffl lsp` starts a language server for FFL. It speaks LSP over stdio, so any
editor with an LSP client can show FFL problems **as you type** rather than when
you next run the compiler.

That gap is most of what makes FFL hard to author. The validator has always
produced everything an editor needs — a stable `rule_id`, a `docs_uri`, a
message, a line and a column — but you only saw any of it by running a command,
so you met the 63 rules one round-trip at a time.

## What it gives you

| | |
|---|---|
| **Diagnostics** | every validator error and warning, inline, with its `rule_id` as the diagnostic code and a link to the rule doc |
| **Completion** | the facets, event facets and workflows the file declares, each with its full signature |
| **Hover** | a facet's signature at any call site; on a line with a problem, the rule doc instead |
| **Generate handler** | on an `event facet` (Alt+Enter in IntelliJ, the light bulb in VS Code, `vim.lsp.buf.code_action()` in Neovim): a Python, Java or Scala handler scaffold for it |

**A file is checked with the files it depends on.** Each `use`d namespace (and
each namespace named in a qualified call or type, like `osm.Roads.RoadFeatures`)
is loaded from every file that declares it: the editor's own project first, then
each domain checkout in `FWH_HANDLERS_ROOT` (default `~/fw_handlers`), then the
built-in `fw.*` facets. Only problems in the file being edited are reported; a
library's own problems show in that library's editor. Checked alone, a file that
uses `osm.*` reported every such reference unknown (53 diagnostics on a clean
fwh_osm_lz file); with its libraries, all 194 `.ffl` files in the 39 domain
repos check clean, in at most 0.5 s each.

Hover prefers the rule doc when the line has a diagnostic, on the assumption
that if something is wrong here that is what you need — not the signature of
whatever token happens to be under the cursor.

**Generating a handler.** Put the cursor anywhere on an `event facet`, from
its doc comment to the end of its signature, and pick *Generate Python / Java /
Scala handler for …*. The server writes what `fw ffl scaffold --from-ffl` would
(see [extending-with-new-handlers.md](../architecture/extending-with-new-handlers.md))
to `scaffold/<Facet>/<language>/` under the project root, then opens the handler.
The stub already reads every parameter into a typed variable, and it lists the
declared return fields with the doc comment's `@param`/`@return` text beside
them. An existing file is never overwritten. Once every file for a language
exists, that action shows as disabled with the reason. A different directory
comes from the client's `initializationOptions`: `{"scaffoldDir": "path"}`,
either absolute or relative to the project root. The editor's unsaved text is
what gets read, so the handler matches the declaration as you see it.

The whole path, with the steps and states, is in
[new-handlers.md](new-handlers.md).

**Starting from a form (IntelliJ).** *File > New > Facetwork Handler* (also
under *Tools*, and on a folder or `.ffl` file in the Project view) opens a form
with these fields:

- the target `.ffl` file, which is created if it is missing;
- the namespace, offered from the file's own;
- the facet name and a description;
- a parameter table and a return-field table, each row with a name, a type and
  a description (the type list holds the built-ins, `[T]` arrays and every
  schema in the project);
- the handler language, or *None* for the declaration alone;
- optional `Effect`, `Cost` and `Timeout`.

On OK, the language server renders the declaration (`ffl/newEventFacet`), with
the descriptions as `@param`/`@return` doc tags, and checks it against the
file. A problem such as an unknown type, a duplicate name or a file that does
not parse keeps the form open and shows the reason. Otherwise the declaration
is inserted at the end of its namespace block (a new block if the file has
none) as one undoable edit. The handler is then generated exactly as the code
action does it. The form itself holds no generation logic.

## IntelliJ IDEA (and the other JetBrains IDEs)

`editors/intellij-ffl/` is a plugin that puts everything in one install:

- colouring from the TextMate grammar in `editors/vscode-ffl/` (Python colouring
  inside `script { }` blocks, from the IDE's own Python grammar);
- the language server's diagnostics, completion and hover, through Red Hat's
  [LSP4IJ](https://plugins.jetbrains.com/plugin/23257-lsp4ij);
- an **FFL Catalog** tool window: search the workflow catalog (empty search =
  everything), open a revision in the editor, save the current `.ffl` file as a
  new revision (also *Tools > Save FFL to Catalog...*), publish, and run with
  JSON inputs prefilled from the workflow's parameters;
- in IntelliJ IDEA, **Build / Rebuild check every `.ffl` file in the project**
  and list the problems in the Build window like compiler errors (double-click
  goes to the line); an error fails the build. Without this a build never looked
  at FFL, so a deliberate error in a file passed a rebuild silently. If the
  language server cannot be reached the check is a warning, so Java and Kotlin
  still build.

It needs IntelliJ 2024.2 or later (any edition) with LSP4IJ installed.

**Install a released build.** Each `intellij-ffl-v*` tag publishes the plugin
zip on the repository's [releases page](https://github.com/rlemke/facetwork/releases)
(built by `.github/workflows/intellij-ffl.yml`): download
`intellij-ffl-<version>.zip`, then *Settings > Plugins > ⚙ > Install Plugin
from Disk...*. To release a new version, raise `pluginVersion` in
`editors/intellij-ffl/gradle.properties` and push the matching tag
(`git tag intellij-ffl-v0.2.0 && git push origin intellij-ffl-v0.2.0`).

**Or build it yourself:**

```bash
cd editors/intellij-ffl
./gradlew buildPlugin            # -> build/distributions/intellij-ffl-<version>.zip
```

Then *Settings > Plugins > ⚙ > Install Plugin from Disk...* and pick the zip.
Under *Settings > Languages & Frameworks > FFL*, set the server command if the IDE cannot find
`fw` on its own: an IDE started from the Dock does not have a terminal's
`PATH`, so give the full path to the repository's `fw` (`/path/to/facetwork/fw
ffl lsp`). The catalog uses the database the server's environment points at
(`FW_MONGODB_URL` and the FFL config), the same as `fw ffl catalog`.

The build compiles with JDK 21 exactly (the IntelliJ Platform plugin asks for
that version). Gradle's search for JDKs is switched off in `gradle.properties`:
it works by running every JDK installed on the machine, and on a Mac with old
unnotarized ones that brings up macOS's "cannot verify" warning for each. So
either run Gradle on a JDK 21 (`JAVA_HOME`), or name the JDK 21 once in your
own `~/.gradle/gradle.properties`, which lets Gradle itself run on any newer JDK:
`org.gradle.java.installations.paths=/path/to/jdk-21/Contents/Home`. To build against an IDE you already
have instead of downloading one, add `-PideaLocalPath="/Applications/IntelliJ
IDEA.app"`; `./gradlew runIde -PopenPaths="DIR|DIR/file.ffl"` starts a sandbox
IDE with the plugin to try it.

**Without the plugin.** LSP4IJ alone can run the server: *Settings > Languages &
Frameworks > Language Servers > +*, command `fw ffl lsp`, mapping file name
pattern `*.ffl`. Add colouring with *Settings > Editor > TextMate Bundles > +*
and the `editors/vscode-ffl` directory. Map by file name pattern, not by a file
type of your own: a custom file type takes `*.ffl` away from TextMate. You get
everything but the catalog window.

## Neovim

```lua
vim.filetype.add({ extension = { ffl = "ffl" } })

vim.api.nvim_create_autocmd("FileType", {
  pattern = "ffl",
  callback = function(args)
    vim.lsp.start({
      name = "facetwork-ffl",
      cmd = { "fw", "ffl", "lsp" },
      root_dir = vim.fs.dirname(vim.fs.find({ ".git" }, { upward = true })[1]),
    }, { bufnr = args.buf })
  end,
})
```

## VS Code

VS Code needs a small extension to register the `ffl` language id and launch the
server; there is no way to add a language from settings alone.
`editors/vscode-ffl/` is the declarative half (language id, comment and bracket
rules, the TextMate grammar); copied into `~/.vscode/extensions/` it gives
colouring on its own. The client half
is the standard `LanguageClient` boilerplate with:

```ts
serverOptions = { command: "fw", args: ["ffl", "lsp"], transport: TransportKind.stdio }
clientOptions = { documentSelector: [{ scheme: "file", language: "ffl" }] }
```

## Helix

```toml
# languages.toml
[[language]]
name = "ffl"
scope = "source.ffl"
file-types = ["ffl"]
roots = [".git"]
language-servers = ["facetwork-ffl"]

[language-server.facetwork-ffl]
command = "fw"
args = ["ffl", "lsp"]
```

## The catalog over the same connection

Besides LSP, the server answers requests of its own. `ffl/checkWorkspace`
(no params) returns every `.ffl` in the workspace with its diagnostics,
`{"files": [{"uri", "diagnostics"}]}`, for an IDE's build step; open files are
checked as they stand in the editor. It is advertised as
`capabilities.experimental.fflCheckWorkspace`. The other five are how the
IntelliJ catalog window reaches the workflow catalog without a second process
or a server URL:

| Method | Params | Result |
|---|---|---|
| `ffl/catalogSearch` | `query`, `kind` (both optional) | entry summaries; no query = every entry |
| `ffl/catalogGet` | `slug`, `version` | one revision, with `ffl_source` |
| `ffl/catalogSave` | `slug`, `source`, `kind`, `title`, `tags`, `summary`, `note`, `author` | the new (or identical, `deduped`) revision |
| `ffl/catalogPublish` | `slug`, `version` | slug, version, status |
| `ffl/catalogRun` | `slug`, `version`, `inputs`, `allow_unpublished` | the submitted run |

They are advertised under `capabilities.experimental.fflCatalog`. They talk to
MongoDB, so they run on a worker thread: a slow catalog query never holds up
diagnostics for the file being typed (measured: diagnostics in 0.45 s while a
5 s search of 179 entries was still running). A failure comes back as a
JSON-RPC error with the reason (`cannot reach the workflow catalog: ...`),
never as an empty result that would read as "the catalog is empty".

## Checking it works

The server is not meant to be run by hand — an editor drives it — but you can
prove the plumbing end to end:

```bash
python - <<'PY' | fw ffl lsp
import json, sys
def frame(m):
    b = json.dumps(m).encode()
    sys.stdout.buffer.write(f"Content-Length: {len(b)}\r\n\r\n".encode() + b)
frame({"jsonrpc":"2.0","id":1,"method":"initialize","params":{}})
frame({"jsonrpc":"2.0","method":"textDocument/didOpen","params":{"textDocument":{
    "uri":"file:///t.ffl","text":"namespace d { workflow W() => (n: Int) andThen { yield W(n = nope.x) } }"}}})
frame({"jsonrpc":"2.0","id":2,"method":"shutdown"})
frame({"jsonrpc":"2.0","method":"exit"})
sys.stdout.buffer.flush()
PY
```

You should see an `initialize` reply followed by a `publishDiagnostics`
notification carrying `REF_UNDEFINED_STEP`.

## Notes

- **Logs go to stderr, never stdout.** stdout is the protocol channel; anything
  else written there corrupts the stream. `--log-level DEBUG` is safe.
- **No new dependency.** The JSON-RPC framing is implemented directly rather
  than via `pygls`, so the compiler's only runtime dependency is still lark.
- **Whole-file sync.** FFL files are small and validation is fast, so the server
  re-validates the whole buffer on each change; there is no incremental parsing
  to get subtly wrong.
- A facet whose namespace no file in the search path declares is not an
  error (it may be a library compiled separately), but if it closely resembles a
  name in this file you get `REF_FACET_ASSUMED_EXTERNAL` — the warning that
  catches a typo which would otherwise compile and fail at run time with no
  handler.

## See also

- [`docs/reference/rules/`](../reference/rules/) — one page per `rule_id`, which is what hover shows
- [`examples/canonical/`](../../examples/canonical/) — validator-clean templates to start from
- [grammar.md](../reference/language/grammar.md) — the full syntax reference
