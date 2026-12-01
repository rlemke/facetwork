package com.facetwork.ffl

import com.google.gson.JsonElement
import com.google.gson.JsonObject
import org.eclipse.lsp4j.jsonrpc.services.JsonRequest
import org.eclipse.lsp4j.services.LanguageServer
import java.util.concurrent.CompletableFuture

/**
 * The custom requests `fw ffl lsp` answers besides standard LSP: the workflow
 * catalog, reached over the same connection the editor already has.
 * Each takes and returns plain JSON; see facetwork/lsp CatalogRequests.
 */
interface FflLanguageServer : LanguageServer {
    @JsonRequest("ffl/catalogSearch")
    fun catalogSearch(params: JsonObject): CompletableFuture<JsonElement>

    @JsonRequest("ffl/catalogGet")
    fun catalogGet(params: JsonObject): CompletableFuture<JsonElement>

    @JsonRequest("ffl/catalogSave")
    fun catalogSave(params: JsonObject): CompletableFuture<JsonElement>

    @JsonRequest("ffl/catalogPublish")
    fun catalogPublish(params: JsonObject): CompletableFuture<JsonElement>

    @JsonRequest("ffl/catalogRun")
    fun catalogRun(params: JsonObject): CompletableFuture<JsonElement>

    /** Types and namespaces the New Handler form can offer (builtins, schemas, the file's namespaces). */
    @JsonRequest("ffl/types")
    fun types(params: JsonObject): CompletableFuture<JsonElement>

    /** Render an event facet declaration from the form and say where it goes; writes nothing. */
    @JsonRequest("ffl/newEventFacet")
    fun newEventFacet(params: JsonObject): CompletableFuture<JsonElement>

    /** Every .ffl in the workspace with its diagnostics: {"files": [{"uri", "diagnostics"}]}. */
    @JsonRequest("ffl/checkWorkspace")
    fun checkWorkspace(params: JsonObject): CompletableFuture<JsonElement>
}
