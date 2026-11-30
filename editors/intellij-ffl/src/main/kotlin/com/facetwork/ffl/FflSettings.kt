package com.facetwork.ffl

import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.components.PersistentStateComponent
import com.intellij.openapi.components.Service
import com.intellij.openapi.components.State
import com.intellij.openapi.components.Storage
import com.intellij.openapi.options.Configurable
import com.intellij.openapi.project.ProjectManager
import com.intellij.ui.components.JBTextField
import com.intellij.util.execution.ParametersListUtil
import com.intellij.util.ui.FormBuilder
import com.redhat.devtools.lsp4ij.LanguageServerManager
import javax.swing.JComponent

@Service(Service.Level.APP)
@State(name = "FflSettings", storages = [Storage("ffl.xml")])
class FflSettings : PersistentStateComponent<FflSettings.State> {
    class State {
        /** The language server command; arguments split like a shell would. */
        var command: String = "fw ffl lsp"

        /** Recorded as the author of catalog revisions saved from the IDE. */
        var author: String = System.getProperty("user.name") ?: "editor"
    }

    private var state = State()

    override fun getState(): State = state

    override fun loadState(s: State) {
        state = s
    }

    fun commandLine(): List<String> = ParametersListUtil.parse(state.command).ifEmpty { listOf("fw", "ffl", "lsp") }

    companion object {
        fun getInstance(): FflSettings = ApplicationManager.getApplication().getService(FflSettings::class.java)
    }
}

class FflConfigurable : Configurable {
    private val command = JBTextField()
    private val author = JBTextField()

    override fun getDisplayName() = "FFL"

    override fun createComponent(): JComponent {
        reset()
        return FormBuilder.createFormBuilder()
            .addLabeledComponent("Language server command:", command)
            .addTooltip("Full path if the IDE cannot find it, e.g. /path/to/facetwork/fw ffl lsp")
            .addLabeledComponent("Catalog author:", author)
            .addComponentFillVertically(javax.swing.JPanel(), 0)
            .panel
    }

    override fun isModified(): Boolean {
        val s = FflSettings.getInstance().state
        return command.text != s.command || author.text != s.author
    }

    override fun apply() {
        val s = FflSettings.getInstance().state
        val restart = command.text != s.command
        s.command = command.text.trim()
        s.author = author.text.trim()
        if (restart) {
            // a new command only takes effect in a new server process
            for (p in ProjectManager.getInstance().openProjects) {
                LanguageServerManager.getInstance(p).stop(SERVER_ID)
                LanguageServerManager.getInstance(p).start(SERVER_ID)
            }
        }
    }

    override fun reset() {
        val s = FflSettings.getInstance().state
        command.text = s.command
        author.text = s.author
    }
}
