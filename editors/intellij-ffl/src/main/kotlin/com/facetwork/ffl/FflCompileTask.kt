package com.facetwork.ffl

import com.google.gson.JsonObject
import com.intellij.openapi.compiler.CompileContext
import com.intellij.openapi.compiler.CompileTask
import com.intellij.openapi.compiler.CompilerMessageCategory
import com.intellij.openapi.vfs.VfsUtilCore
import java.net.URI
import java.util.concurrent.TimeUnit

/**
 * Checks every .ffl file in the project as part of Build / Rebuild, reporting
 * problems in the Build window like compiler errors (double-click goes to the
 * line). FFL is otherwise checked only in the editor as you type, which a build
 * never looks at, so a deliberate error in a file nobody has open passed a
 * rebuild silently.
 *
 * The check is the language server's ffl/checkWorkspace: the same validation as
 * the editor, with each file's `use`d namespaces loaded from the files that
 * define them. A server that cannot be reached is a warning, not a failed
 * build: FFL tooling being absent must not stop Java or Kotlin from compiling.
 */
class FflCompileTask : CompileTask {
    override fun execute(context: CompileContext): Boolean {
        val indicator = context.progressIndicator
        indicator.text = "Checking FFL files"
        val result = try {
            FflCatalogClient(context.project).checkWorkspace().get(180, TimeUnit.SECONDS)
        } catch (e: Exception) {
            context.addMessage(
                CompilerMessageCategory.WARNING,
                "FFL check skipped: ${FflCatalogClient.message(e)}",
                null, -1, -1,
            )
            return true
        }
        var errors = 0
        var files = 0
        for (f in (result as? JsonObject)?.getAsJsonArray("files") ?: return true) {
            val file = f.asJsonObject
            files++
            val url = VfsUtilCore.pathToUrl(URI(file.get("uri").asString).path)
            for (d in file.getAsJsonArray("diagnostics")) {
                val diag = d.asJsonObject
                val start = diag.getAsJsonObject("range").getAsJsonObject("start")
                val code = diag.get("code")?.asString
                val message = diag.get("message").asString.let { if (code != null) "$it [$code]" else it }
                val category = if (diag.get("severity")?.asInt == 1) {
                    errors++
                    CompilerMessageCategory.ERROR
                } else {
                    CompilerMessageCategory.WARNING
                }
                // LSP positions are 0-based; the Build window's are 1-based
                context.addMessage(category, message, url, start.get("line").asInt + 1, start.get("character").asInt + 1)
            }
        }
        context.addMessage(
            CompilerMessageCategory.INFORMATION,
            "FFL: $files file(s) checked, $errors error(s)",
            null, -1, -1,
        )
        return errors == 0
    }
}
