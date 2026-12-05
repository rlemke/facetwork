package com.facetwork.ffl

import com.google.gson.JsonElement
import com.google.gson.JsonObject
import com.intellij.openapi.project.Project
import com.redhat.devtools.lsp4ij.LanguageServerManager
import org.eclipse.lsp4j.ExecuteCommandParams
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit

/**
 * Sends ffl/catalog* requests to this project's FFL language server, starting
 * it if no .ffl file has done so yet. Failures (server not found, catalog
 * unreachable) complete the future exceptionally with the server's message.
 */
class FflCatalogClient(private val project: Project) {
    private fun server(): CompletableFuture<FflLanguageServer> {
        val mgr = LanguageServerManager.getInstance(project)
        mgr.start(SERVER_ID, LanguageServerManager.StartOptions().setForceStart(true))
        return mgr.getLanguageServer(SERVER_ID).thenCompose { item ->
            if (item == null) {
                CompletableFuture.failedFuture(
                    IllegalStateException(
                        "the FFL language server did not start; check Settings > Languages & Frameworks > FFL " +
                            "and the LSP console (View > Tool Windows > Language Servers)",
                    ),
                )
            } else {
                item.initializedServer.thenApply { it as FflLanguageServer }
            }
        }
    }

    private fun call(f: (FflLanguageServer) -> CompletableFuture<JsonElement>): CompletableFuture<JsonElement> =
        server().thenCompose(f).orTimeout(120, TimeUnit.SECONDS)

    fun search(query: String, kind: String?): CompletableFuture<JsonElement> =
        call { s -> s.catalogSearch(obj("query" to query, "kind" to kind)) }

    fun get(slug: String, version: Int? = null): CompletableFuture<JsonElement> =
        call { s -> s.catalogGet(obj("slug" to slug, "version" to version)) }

    fun save(params: JsonObject): CompletableFuture<JsonElement> = call { s -> s.catalogSave(params) }

    fun publish(slug: String, version: Int?): CompletableFuture<JsonElement> =
        call { s -> s.catalogPublish(obj("slug" to slug, "version" to version)) }

    fun run(slug: String, version: Int?, inputs: JsonObject, allowUnpublished: Boolean): CompletableFuture<JsonElement> =
        call { s ->
            val p = obj("slug" to slug, "version" to version, "allow_unpublished" to allowUnpublished)
            p.add("inputs", inputs)
            s.catalogRun(p)
        }

    fun checkWorkspace(): CompletableFuture<JsonElement> = call { s -> s.checkWorkspace(JsonObject()) }

    fun types(uri: String): CompletableFuture<JsonElement> = call { s -> s.types(obj("uri" to uri)) }

    fun newEventFacet(params: JsonObject): CompletableFuture<JsonElement> = call { s -> s.newEventFacet(params) }

    /** Runs the server's ffl.scaffoldHandler command (the same as the code action). */
    fun scaffold(uri: String, line: Int, lang: String): CompletableFuture<Any?> =
        server().thenCompose { s ->
            s.workspaceService.executeCommand(
                ExecuteCommandParams("ffl.scaffoldHandler", listOf(obj("uri" to uri, "line" to line, "lang" to lang))),
            )
        }.orTimeout(120, TimeUnit.SECONDS)

    companion object {
        fun obj(vararg kv: Pair<String, Any?>): JsonObject {
            val o = JsonObject()
            for ((k, v) in kv) {
                when (v) {
                    null -> {}
                    is String -> o.addProperty(k, v)
                    is Number -> o.addProperty(k, v)
                    is Boolean -> o.addProperty(k, v)
                    is JsonElement -> o.add(k, v)
                    else -> o.addProperty(k, v.toString())
                }
            }
            return o
        }

        /** The message to show for a failed request: the server's, not a stack trace. */
        fun message(t: Throwable): String {
            var e: Throwable = t
            while ((e is java.util.concurrent.CompletionException || e is java.util.concurrent.ExecutionException) && e.cause != null) {
                e = e.cause!!
            }
            return e.message ?: e.javaClass.simpleName
        }
    }
}
