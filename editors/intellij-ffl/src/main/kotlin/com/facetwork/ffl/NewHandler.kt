package com.facetwork.ffl

import com.google.gson.JsonArray
import com.google.gson.JsonObject
import com.intellij.notification.NotificationType
import com.intellij.openapi.actionSystem.ActionUpdateThread
import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.actionSystem.CommonDataKeys
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.command.WriteCommandAction
import com.intellij.openapi.fileChooser.FileChooser
import com.intellij.openapi.fileChooser.FileChooserDescriptor
import com.intellij.openapi.fileEditor.FileDocumentManager
import com.intellij.openapi.fileEditor.OpenFileDescriptor
import com.intellij.openapi.progress.ProgressManager
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.project.Project
import com.intellij.openapi.ui.ComboBox
import com.intellij.openapi.ui.DialogWrapper
import com.intellij.openapi.ui.TextFieldWithBrowseButton
import com.intellij.openapi.ui.ValidationInfo
import com.intellij.openapi.vfs.LocalFileSystem
import com.intellij.openapi.vfs.VfsUtil
import com.intellij.openapi.vfs.VirtualFile
import com.intellij.ui.ToolbarDecorator
import com.intellij.ui.components.JBScrollPane
import com.intellij.ui.components.JBTextArea
import com.intellij.ui.components.JBTextField
import com.intellij.ui.table.JBTable
import com.intellij.util.ui.FormBuilder
import java.awt.Component
import java.awt.Dimension
import java.io.File
import java.util.concurrent.TimeUnit
import javax.swing.DefaultCellEditor
import javax.swing.JComponent
import javax.swing.JTable
import javax.swing.table.DefaultTableModel

/**
 * File > New > Facetwork Handler (also in the Tools menu): a form for an event facet.
 *
 * The form is only a front end. The language server renders and checks the
 * declaration (ffl/newEventFacet), the plugin inserts it into the chosen .ffl
 * file as one undoable edit, and the server's ffl.scaffoldHandler command
 * writes the handler: the same code as the "Generate ... handler" code action
 * and `fw ffl scaffold --from-ffl`.
 */
class NewHandlerAction : AnAction(), DumbAware {
    override fun actionPerformed(e: AnActionEvent) {
        val project = e.project ?: return
        val selected = e.getData(CommonDataKeys.VIRTUAL_FILE)
        val target = when {
            selected == null -> null
            selected.isDirectory -> File(selected.path, "handlers.ffl").path
            selected.extension == "ffl" -> selected.path
            else -> null
        }
        val client = FflCatalogClient(project)
        val dlg = NewHandlerDialog(project, client, target ?: "")
        if (!dlg.showAndGet()) return
        apply(project, client, dlg.result ?: return, dlg.language)
    }

    override fun update(e: AnActionEvent) {
        e.presentation.isEnabledAndVisible = e.project != null
    }

    override fun getActionUpdateThread() = ActionUpdateThread.BGT

    private fun apply(project: Project, client: FflCatalogClient, r: Rendered, lang: String?) {
        val file = File(r.path)
        var written: VirtualFile? = null
        WriteCommandAction.runWriteCommandAction(project, "New Facetwork Handler", null, {
            val parent = VfsUtil.createDirectoryIfMissing(file.parentFile.path) ?: return@runWriteCommandAction
            val f = parent.findChild(file.name) ?: parent.createChildData(this, file.name)
            val doc = FileDocumentManager.getInstance().getDocument(f) ?: return@runWriteCommandAction
            val offset = if (r.line >= doc.lineCount) {
                doc.textLength
            } else {
                minOf(doc.getLineStartOffset(r.line) + r.character, doc.getLineEndOffset(r.line))
            }
            doc.insertString(offset, r.text)
            FileDocumentManager.getInstance().saveDocument(doc)
            written = f
        })
        val created = written ?: return notify(project, "Could not write ${r.path}", NotificationType.ERROR)
        OpenFileDescriptor(project, created, r.facetLine, 0).navigate(true)
        if (lang == null) return notify(project, "Declared ${r.qualifiedName} in ${created.name}")
        // the server reads the file from disk, which was saved above
        client.scaffold(created.toNioPath().toUri().toString(), r.facetLine, lang).whenComplete { _, err ->
            ApplicationManager.getApplication().invokeLater {
                if (err != null) {
                    notify(project, "Handler not generated: " + FflCatalogClient.message(err), NotificationType.ERROR)
                } else {
                    project.basePath?.let { LocalFileSystem.getInstance().refreshAndFindFileByPath(it) }
                        ?.let { VfsUtil.markDirtyAndRefresh(true, true, true, it) }
                }
            }
        }
    }
}

/** What the server rendered, ready to insert. */
class Rendered(
    val path: String,
    val text: String,
    val line: Int,
    val character: Int,
    val facetLine: Int,
    val qualifiedName: String,
)

private val LANGUAGES = linkedMapOf(
    "Python" to "python",
    "Java" to "java",
    "Scala" to "scala",
    "None (declaration only)" to null,
)

private class NewHandlerDialog(
    private val project: Project,
    private val client: FflCatalogClient,
    targetGuess: String,
) : DialogWrapper(project) {
    val file = TextFieldWithBrowseButton()
    val namespace = ComboBox<String>().apply { isEditable = true }
    val name = JBTextField()
    val doc = JBTextArea(2, 50).apply {
        lineWrap = true
        wrapStyleWord = true
    }
    val params = fieldsModel()
    val returns = fieldsModel()
    val lang = ComboBox(LANGUAGES.keys.toTypedArray())
    val effect = ComboBox(arrayOf("", "pure", "io", "external"))
    val cost = ComboBox(arrayOf("", "free", "cheap", "moderate", "expensive"))
    val timeout = JBTextField()
    private val typeChoices = mutableListOf("String", "Int", "Long", "Double", "Boolean", "Json")
    var result: Rendered? = null
    val language: String? get() = LANGUAGES[lang.selectedItem as String]

    init {
        title = "New Facetwork Handler"
        file.text = targetGuess
        file.addActionListener {
            val desc = FileChooserDescriptor(true, true, false, false, false, false)
            FileChooser.chooseFile(desc, project, null)?.let {
                file.text = if (it.isDirectory) File(it.path, "handlers.ffl").path else it.path
                loadChoices()
            }
        }
        loadChoices()
        init()
    }

    private fun uri(): String = File(file.text.trim()).toPath().toUri().toString()

    /** Namespaces declared in the target file, and schemas usable as types. */
    private fun loadChoices() {
        if (file.text.isBlank()) return
        client.types(uri()).whenComplete { res, err ->
            if (err != null || res == null) return@whenComplete
            ApplicationManager.getApplication().invokeLater {
                val o = res.asJsonObject
                val typed = namespace.editor.item?.toString().orEmpty()
                namespace.removeAllItems()
                o.getAsJsonArray("namespaces")?.forEach { namespace.addItem(it.asString) }
                if (typed.isNotBlank()) namespace.editor.item = typed
                o.getAsJsonArray("schemas")?.forEach { s ->
                    if (s.asString !in typeChoices) typeChoices.add(s.asString)
                }
            }
        }
    }

    private fun fieldsModel() = DefaultTableModel(arrayOf("Name", "Type", "Description"), 0)

    private fun fieldsTable(model: DefaultTableModel): JComponent {
        val table = JBTable(model)
        val types = ComboBox<String>().apply { isEditable = true }
        table.columnModel.getColumn(1).cellEditor = object : DefaultCellEditor(types) {
            override fun getTableCellEditorComponent(
                t: JTable?,
                value: Any?,
                sel: Boolean,
                row: Int,
                col: Int,
            ): Component {
                types.removeAllItems()
                typeChoices.forEach {
                    types.addItem(it)
                    types.addItem("[$it]")
                }
                return super.getTableCellEditorComponent(t, value, sel, row, col)
            }
        }
        return ToolbarDecorator.createDecorator(table)
            .setAddAction {
                if (table.isEditing) table.cellEditor.stopCellEditing()
                model.addRow(arrayOf("", "String", ""))
                table.editCellAt(model.rowCount - 1, 0)
            }
            .setRemoveAction {
                if (table.isEditing) table.cellEditor.stopCellEditing()
                table.selectedRows.sortedDescending().forEach { model.removeRow(it) }
            }
            .disableUpDownActions()
            .createPanel()
            .apply { preferredSize = Dimension(520, 130) }
    }

    override fun createCenterPanel(): JComponent = FormBuilder.createFormBuilder()
        .addLabeledComponent("FFL file:", file)
        .addLabeledComponent("Namespace:", namespace)
        .addLabeledComponent("Event facet name:", name)
        .addLabeledComponent("What it does:", JBScrollPane(doc))
        .addLabeledComponent("Parameters:", fieldsTable(params), true)
        .addLabeledComponent("Returns:", fieldsTable(returns), true)
        .addLabeledComponent("Handler language:", lang)
        .addLabeledComponent("Effect (optional):", effect)
        .addLabeledComponent("Cost (optional):", cost)
        .addLabeledComponent("Timeout, minutes (optional):", timeout)
        .panel

    override fun getPreferredFocusedComponent(): JComponent = name

    override fun doValidate(): ValidationInfo? {
        val path = file.text.trim()
        if (!path.endsWith(".ffl")) return ValidationInfo("Choose an .ffl file (it is created if missing)", file)
        if (namespace.editor.item?.toString().isNullOrBlank()) return ValidationInfo("A namespace is required", namespace)
        if (name.text.isBlank()) return ValidationInfo("A facet name is required", name)
        val minutes = timeout.text.trim()
        if (minutes.isNotEmpty() && (minutes.toIntOrNull() ?: 0) <= 0) {
            return ValidationInfo("Minutes must be a positive whole number", timeout)
        }
        return null
    }

    private fun rows(model: DefaultTableModel): JsonArray {
        val out = JsonArray()
        for (r in 0 until model.rowCount) {
            val n = model.getValueAt(r, 0)?.toString()?.trim().orEmpty()
            if (n.isEmpty()) continue
            val type = model.getValueAt(r, 1)?.toString()?.trim().orEmpty().ifEmpty { "String" }
            out.add(
                FflCatalogClient.obj(
                    "name" to n,
                    "type" to type,
                    "doc" to model.getValueAt(r, 2)?.toString()?.trim().orEmpty(),
                ),
            )
        }
        return out
    }

    /** Ask the server to render and check the declaration; stay open on a problem. */
    override fun doOKAction() {
        val p: JsonObject = FflCatalogClient.obj(
            "uri" to uri(),
            "namespace" to namespace.editor.item?.toString()?.trim(),
            "name" to name.text.trim(),
            "doc" to doc.text.trim(),
            "effect" to effect.selectedItem as String,
            "cost" to cost.selectedItem as String,
            "timeout_minutes" to timeout.text.trim().toIntOrNull(),
        )
        p.add("params", rows(params))
        p.add("returns", rows(returns))
        // the server reads the file from disk unless it has it open under the same URI
        LocalFileSystem.getInstance().findFileByPath(file.text.trim())?.let { vf ->
            FileDocumentManager.getInstance().getDocument(vf)?.let { FileDocumentManager.getInstance().saveDocument(it) }
        }
        var error: String? = null
        var rendered: Rendered? = null
        ProgressManager.getInstance().runProcessWithProgressSynchronously({
            try {
                val o = client.newEventFacet(p).get(60, TimeUnit.SECONDS).asJsonObject
                val problems = o.getAsJsonArray("problems")?.map { it.asString }.orEmpty()
                if (problems.isNotEmpty()) {
                    error = problems.joinToString("\n")
                } else {
                    rendered = Rendered(
                        file.text.trim(),
                        o.get("text").asString,
                        o.get("line").asInt,
                        o.get("character").asInt,
                        o.get("facet_line").asInt,
                        o.get("qualified_name").asString,
                    )
                }
            } catch (t: Throwable) {
                error = FflCatalogClient.message(t)
            }
        }, "Checking the declaration", false, project)
        error?.let {
            setErrorText(it)
            return
        }
        result = rendered
        super.doOKAction()
    }
}
