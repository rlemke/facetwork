package com.facetwork.ffl

import com.intellij.execution.configurations.GeneralCommandLine
import com.intellij.openapi.diagnostic.logger
import com.intellij.openapi.project.Project
import com.redhat.devtools.lsp4ij.LanguageServerFactory
import com.redhat.devtools.lsp4ij.server.OSProcessStreamConnectionProvider
import com.redhat.devtools.lsp4ij.server.StreamConnectionProvider
import org.eclipse.lsp4j.services.LanguageServer

const val SERVER_ID = "facetwork-ffl"

/** Starts `fw ffl lsp` (or the command in Settings > Languages & Frameworks > FFL). */
class FflLanguageServerFactory : LanguageServerFactory {
    override fun createConnectionProvider(project: Project): StreamConnectionProvider {
        val argv = FflSettings.getInstance().commandLine()
        LOG.info("starting FFL language server: ${argv.joinToString(" ")}")
        val cmd = GeneralCommandLine(argv)
            // the login shell's environment: an IDE started from the Dock does not
            // have the PATH (or the database settings) a terminal has
            .withParentEnvironmentType(GeneralCommandLine.ParentEnvironmentType.CONSOLE)
        project.basePath?.let { cmd.withWorkDirectory(it) }
        return OSProcessStreamConnectionProvider(cmd)
    }

    private companion object {
        val LOG = logger<FflLanguageServerFactory>()
    }

    override fun getServerInterface(): Class<out LanguageServer> = FflLanguageServer::class.java
}
