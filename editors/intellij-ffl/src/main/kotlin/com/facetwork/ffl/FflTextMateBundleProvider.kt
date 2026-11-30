package com.facetwork.ffl

import com.intellij.ide.plugins.PluginManagerCore
import com.intellij.openapi.diagnostic.logger
import com.intellij.openapi.extensions.PluginId
import org.jetbrains.plugins.textmate.api.TextMateBundleProvider
import java.nio.file.Files

/**
 * Colouring for *.ffl from the TextMate grammar in editors/vscode-ffl, which the
 * build copies next to the plugin jar (a bundle must be real files, not a jar
 * resource). Embedded script blocks use the IDE's bundled Python grammar.
 */
class FflTextMateBundleProvider : TextMateBundleProvider {
    override fun getBundles(): List<TextMateBundleProvider.PluginBundle> {
        val root = PluginManagerCore.getPlugin(PluginId.getId("com.facetwork.ffl"))?.pluginPath ?: return emptyList()
        val dir = root.resolve("textmate")
        logger<FflTextMateBundleProvider>().info("FFL TextMate bundle at $dir (exists: ${Files.isDirectory(dir)})")
        return if (Files.isDirectory(dir)) listOf(TextMateBundleProvider.PluginBundle("FFL", dir)) else emptyList()
    }
}
