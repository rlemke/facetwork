# Starting a new handler

How to go from "I need a step nobody has written" to a handler a person can
fill in, in Python, Java or Scala. Claude writes the framework; a person
writes the body. Everything here generates the starting point, and nothing
deploys anything.

The rule behind all of it: **the FFL `event facet` declaration is the form.**
Its names, types and doc comment are the contract, and every handler stub is
generated from it. That way the code starts out agreeing with the contract, and
a later disagreement shows up in a test.

## Three ways in, one generator

| Way in | Where | Use it when |
|---|---|---|
| **The form** | IntelliJ: *File > New > Facetwork Handler* (also *Tools*, and a folder or `.ffl` in the Project view) | Nothing is declared yet and you'd rather fill in fields |
| **The quick fix** | Any editor using `fw ffl lsp`: cursor on an `event facet`, then Alt+Enter (IntelliJ), the light bulb (VS Code) or `vim.lsp.buf.code_action()` (Neovim) | You've written the declaration yourself |
| **The command line** | `fw ffl scaffold <Facet> --from-ffl <file> --lang python\|java\|scala --out <dir>` | Scripts, CI, no editor |

All three end in the same code (`facetwork/scaffold`), so the files are
identical whichever you use.

## Steps

### 1. Declare the facet

**With the form:** the fields are

- the `.ffl` file, created if missing;
- the namespace, offered from the namespaces the file already declares;
- the facet name;
- "What it does", which becomes the doc comment;
- the parameters and the return fields, one row each with a name, a type and
  a description. The type dropdown holds the built-ins (`String`, `Int`,
  `Long`, `Double`, `Boolean`, `Json`), their `[T]` arrays and every schema
  in the project, and you can also type one in;
- the handler language: Python, Java, Scala, or *None (declaration only)*;
- optional **Effect** (`pure` / `io` / `external`), **Cost** (`free` …
  `expensive`) and **Timeout** in minutes.

On OK the language server renders and checks the declaration
(`ffl/newEventFacet`). If there is a problem, the form stays open and shows
the reason:

- a name that is not a valid identifier;
- a parameter listed twice;
- an invalid type;
- a type that names no schema;
- a facet already declared in that namespace;
- a target file that does not parse.

Otherwise the declaration goes in at the end of its `namespace` block, or in
a new block if the file has none, as **one undoable edit**. The file is then
saved and opened at the new facet. The rendered declaration looks like this:

```ffl
    /**
     * Upper-case the text.
     *
     * @param text what to shout
     * @return loud the result
     */
    event facet Shout(text: String) => (loud: String) with Effect(kind = "pure")
```

**By hand:** write the same thing yourself. The `@param`/`@return` lines are
optional, but they become comments in the handler.

### 2. Generate the handler

The form does this right after step 1 unless you chose *None*. The quick fix
offers three actions anywhere from the facet's `/**` to the end of its
signature: *Generate Python handler for X*, *Generate Java handler for X* and
*Generate Scala handler for X*.

The files go to **`scaffold/<Facet>/<language>/`** under the project root.
The client's `initializationOptions` can change that, for example
`{"scaffoldDir": "/abs/path"}` or a path relative to the root. The server
writes them, shows "wrote N file(s) to …" and opens the handler.

| Language | Files |
|---|---|
| Python | `<facet>_handler.py`, `test_<facet>_handler.py`, `REVIEW.md` |
| Java | `src/main/java/<pkg>/<Facet>Handler.java`, `…/<Facet>Agent.java`, `src/test/java/<pkg>/<Facet>HandlerTest.java`, `pom.xml`, `REVIEW.md` |
| Scala | `src/main/scala/<pkg>/<Facet>Handler.scala`, `…/<Facet>Agent.scala`, `src/test/scala/<pkg>/<Facet>HandlerSpec.scala`, `build.sbt`, `project/build.properties`, `REVIEW.md` |

The package comes from the namespace in lower case (`demo.Text` becomes
`demo.text`); `--package` overrides it on the command line.

What every handler stub already has:

- **Every parameter read into a typed variable**, with its FFL type and
  `@param` text in a comment. In Java, for example:
  `int top = ((Number) params.get("top")).intValue();  // FFL Int`.
  A schema arrives as a map, an array as a list (Python, Java) or a `Seq`
  (Scala), and `Json` as an untyped value.
- **`FACET`**, the qualified name, and **`RETURNS`**, the declared return
  fields.
- **The runtime callbacks**, each with a comment on when to use it:
  - step log, which writes to the dashboard's step log;
  - heartbeat, which keeps a long task's lease alive;
  - cancelled, which you check between batches so the handler stops when the
    run is terminated.

  Python uses `HandlerContext` for these.
- **A commented-out return** listing each return field with its type and
  `@return` text.
- **`PermanentError` imported**: throw it for input that no retry can fix.
  Any other exception is retried.
- **A body that throws "not implemented"** until someone writes it.
- **Registration:**
  - Python: a `register_handlers(runner)` function.
  - Java and Scala: an `<Facet>Agent` `main` that polls the facet's task list
    (its top-level namespace) with configuration from `FW_MONGODB_URL` /
    `FW_MONGODB_DATABASE`, like the Python runners.

### 3. Implement and test

`REVIEW.md` in the output directory is the checklist for that language. In
short:

1. **Java and Scala only, once per machine:** make the agent SDK available to
   the build. Run `mvn install` in `agents/java/fw-agent`, or
   `sbt publishLocal` in `agents/scala/fw-agent`.
2. **Fill in the body** and return exactly the `RETURNS` keys.
3. **Switch the tests over** (see "States" below): delete the
   not-implemented test, enable the contract test, and add real tests.
   Run `pytest`, `mvn test` or `sbt test`.
4. **Review and commit.** This is new code on the fleet, so it goes through code
   review, not the catalog.
5. **Deploy:**
   - **Python:** add it to its domain package and restart the runner so it
     registers.
   - **Java or Scala:** run it with `mvn -q compile exec:java` or `sbt run`.
     For the fleet, build a **multi-arch** image (`fw fleet agent-image`; see
     [multi-language-handlers.md](multi-language-handlers.md)).
   - **Either way:** make sure only one runtime registers the facet, or both
     race for its tasks.

## States

### A new handler's lifecycle

| State | What is true | How you get to the next |
|---|---|---|
| **Declared** | The `event facet` is in an `.ffl` file and validates. Nothing can run it: a workflow using it is blocked at the catalog preflight ("no handler"). | Generate (step 2) |
| **Scaffolded** | Stub files exist under `scaffold/<Facet>/<lang>/`. The project builds, and its test suite passes: one test asserts "not implemented", the contract test is skipped. | Implement (step 3) |
| **Implemented** | The body returns the `RETURNS` keys. The not-implemented test now FAILS, which is the signal to delete it. | Delete that test, enable the contract test |
| **Tested** | The contract test passes, plus real tests. | Review, commit, move into the domain package or agent repo |
| **Registered** | A runner (Python) or agent (Java/Scala) advertises the facet and claims its tasks. | Run a workflow that uses it |

### The generated tests

| Test | At generation | After implementing |
|---|---|---|
| *not yet implemented* | passes (expects the "not implemented" exception) | fails → **delete it** |
| *returns exactly the declared fields* | skipped (`@pytest.mark.skip` / `@Disabled` / `ignore`) | **enable it**: it compares the handler's keys with `RETURNS` and fails when someone later changes the FFL return clause but not the handler, or the reverse |

The contract test is the guard for the long term. When a person changes the
declaration months later, the test catches the mismatch, not a failed
workflow run.

### The quick-fix actions

| Situation | What the editor shows |
|---|---|
| Cursor on an `event facet` (doc comment through signature) | three actions, one per language |
| Every file for a language already exists | that action is **disabled**, with "already generated in <dir>" |
| Some files exist, some don't | enabled. Only the missing ones are written; the message says how many were kept |
| Cursor on a plain `facet`, a workflow, a schema or anywhere else | nothing |

**Nothing is ever overwritten.** That holds for the form, the quick fix, and
the command line without `--force`. Re-running after an FFL change therefore
adds missing files only: update an existing handler to match by hand, and the
contract test tells you where it is off.

## Pieces and where they live

| Piece | File |
|---|---|
| Stub templates, Python | `facetwork/scaffold/__init__.py` |
| Stub templates, Java and Scala | `facetwork/scaffold/jvm.py` |
| Reading a declaration (file or editor text) | `facetwork/scaffold/ffl_source.py` |
| Rendering and placing a declaration from the form | `facetwork/scaffold/declare.py` |
| CLI | `facetwork/scaffold/__main__.py` (`fw ffl scaffold`) |
| Language server: code action, `ffl.scaffoldHandler` command, `ffl/newEventFacet`, `ffl/types` | `facetwork/lsp/__init__.py` |
| IntelliJ form | `editors/intellij-ffl/src/main/kotlin/com/facetwork/ffl/NewHandler.kt` |
| Tests | `tests/scaffold/test_scaffold.py`, `tests/test_lsp.py` |

## Verification status (2026-12-01)

| What | Status |
|---|---|
| Generated Python project: `pytest` | passed (1 passed, 1 skipped) |
| Generated Java project: `mvn test` against the local `afl:fw-agent` | passed (1 passed, 1 skipped) |
| Generated Scala project: `sbt test` against a locally published `fw-agent_3` | passed (1 passed, 1 ignored) |
| CLI, code action, command, `ffl/newEventFacet`, `ffl/types` through the protocol | 52 tests pass |
| IntelliJ plugin 0.3.0 | builds; **not yet tried in the IDE** (the form, the type dropdown, the error text, the handler opening) |
| Alt+Enter actions inside IntelliJ via LSP4IJ | **not yet tried in the IDE** |
| Java/Scala handler against a real task (types of schema and array params as the SDKs deliver them) | **not yet run**; the Scala `Seq` for arrays is the least certain |

## Known limits

- **One file at a time.** The form and the quick fix generate one facet each;
  `fw ffl scaffold --detect-gaps` lists every facet a workflow needs that has
  no handler.
- **No automatic placement into a domain package.** The stubs go to
  `scaffold/` and a person moves the handler into place. Python domains
  differ in how they register handlers (a module per facet, or a `FACETS`
  list), so guessing would be wrong as often as right.
- **No server-side check that a handler already exists elsewhere.** The
  action is disabled only when the files exist in `scaffold/`.
- **No editor warning when the FFL and a handler drift apart.** Only the
  contract test catches it. An editor warning was proposed and is not built.
- **Undo removes the declaration, not the files.** The form's insertion is
  undoable in the editor, but the generated files are written by the server.

## See also

- [extending-with-new-handlers.md](../architecture/extending-with-new-handlers.md): when a new handler is the right answer at all, and the review gate
- [multi-language-handlers.md](multi-language-handlers.md): the Java/Scala agent protocol and multi-arch images
- [editor-setup.md](editor-setup.md): installing the language server and the IntelliJ plugin
- [long-running-handlers.md](long-running-handlers.md): heartbeats, stages and cancellation in depth
