package com.facetwork.ffl

import com.google.gson.GsonBuilder
import com.google.gson.JsonElement
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.intellij.icons.AllIcons
import com.intellij.ide.scratch.ScratchFileService
import com.intellij.ide.scratch.ScratchRootType
import com.intellij.lang.Language
import com.intellij.notification.NotificationGroupManager
import com.intellij.notification.NotificationType
import com.intellij.openapi.actionSystem.ActionManager
import com.intellij.openapi.actionSystem.ActionUpdateThread
import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.actionSystem.DefaultActionGroup
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.application.WriteAction
import com.intellij.openapi.fileEditor.FileEditorManager
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.project.Project
import com.intellij.openapi.ui.ComboBox
import com.intellij.openapi.ui.DialogWrapper
import com.intellij.openapi.ui.SimpleToolWindowPanel
import com.intellij.openapi.wm.ToolWindow
import com.intellij.openapi.wm.ToolWindowFactory
import com.intellij.ui.JBSplitter
import com.intellij.ui.SearchTextField
import com.intellij.ui.components.JBCheckBox
import com.intellij.ui.components.JBLabel
import com.intellij.ui.components.JBScrollPane
import com.intellij.ui.components.JBTextArea
import com.intellij.ui.content.ContentFactory
import com.intellij.ui.table.JBTable
import com.intellij.util.ui.FormBuilder
import com.intellij.util.ui.JBUI
import java.awt.BorderLayout
import javax.swing.JComponent
import javax.swing.JPanel
import javax.swing.ListSelectionModel
import javax.swing.table.AbstractTableModel

class FflCatalogToolWindowFactory : ToolWindowFactory, DumbAware {
    override fun createToolWindowContent(project: Project, toolWindow: ToolWindow) {
        val panel = FflCatalogPanel(project)
        toolWindow.contentManager.addContent(ContentFactory.getInstance().createContent(panel, null, false))
        panel.refresh()
    }
}

private val pretty = GsonBuilder().setPrettyPrinting().create()

private fun JsonObject.str(k: String): String = get(k)?.takeUnless { it.isJsonNull }?.let { if (it.isJsonPrimitive) it.asString else it.toString() } ?: ""

private fun JsonObject.int(k: String): Int? = get(k)?.takeUnless { it.isJsonNull }?.asInt

fun notify(project: Project, text: String, type: NotificationType = NotificationType.INFORMATION) {
    NotificationGroupManager.getInstance().getNotificationGroup("FFL").createNotification(text, type).notify(project)
}

private class EntryModel : AbstractTableModel() {
    val cols = listOf("Slug", "Kind", "Version", "Status", "Title")
    var rows: List<JsonObject> = emptyList()

    override fun getRowCount() = rows.size

    override fun getColumnCount() = cols.size

    override fun getColumnName(c: Int) = cols[c]

    override fun getValueAt(r: Int, c: Int): Any {
        val o = rows[r]
        return when (c) {
            0 -> o.str("slug")
            1 -> o.str("kind")
            2 -> o.str("version").ifEmpty { o.str("latest_version") }
            3 -> o.str("status") + if (o.has("is_valid") && !o.get("is_valid").isJsonNull && !o.get("is_valid").asBoolean) " (invalid)" else ""
            else -> o.str("title")
        }
    }
}

class FflCatalogPanel(private val project: Project) : SimpleToolWindowPanel(true, true) {
    private val client = FflCatalogClient(project)
    private val search = SearchTextField(false)
    private val kind = ComboBox(arrayOf("all", "workflow", "library"))
    private val model = EntryModel()
    private val table = JBTable(model)
    private val detail = JBTextArea().apply { isEditable = false; lineWrap = true; wrapStyleWord = true }
    private val status = JBLabel(" ")

    init {
        table.selectionModel.selectionMode = ListSelectionModel.SINGLE_SELECTION
        table.selectionModel.addListSelectionListener { if (!it.valueIsAdjusting) showDetail() }
        search.textEditor.addActionListener { refresh() }
        kind.addActionListener { refresh() }

        val top = JPanel(BorderLayout(JBUI.scale(4), 0))
        top.add(search, BorderLayout.CENTER)
        top.add(kind, BorderLayout.EAST)
        val split = JBSplitter(true, 0.6f)
        split.firstComponent = JBScrollPane(table)
        split.secondComponent = JBScrollPane(detail)
        val body = JPanel(BorderLayout())
        body.add(top, BorderLayout.NORTH)
        body.add(split, BorderLayout.CENTER)
        body.add(status, BorderLayout.SOUTH)
        setContent(body)

        val group = DefaultActionGroup(
            act("Refresh", AllIcons.Actions.Refresh) { refresh() },
            act("Open in Editor", AllIcons.Actions.MenuOpen) { openSelected() },
            act("Save Current File to Catalog", AllIcons.Actions.MenuSaveall) { saveCurrentFile(project, client) { refresh() } },
            act("Publish", AllIcons.Actions.Commit) { publishSelected() },
            act("Run", AllIcons.Actions.Execute) { runSelected() },
        )
        val tb = ActionManager.getInstance().createActionToolbar("FflCatalog", group, true)
        tb.targetComponent = this
        toolbar = tb.component
    }

    private fun act(text: String, icon: javax.swing.Icon, f: () -> Unit) = object : AnAction(text, null, icon), DumbAware {
        override fun actionPerformed(e: AnActionEvent) = f()

        override fun getActionUpdateThread() = ActionUpdateThread.EDT
    }

    private fun selected(): JsonObject? = table.selectedRow.takeIf { it >= 0 }?.let { model.rows[table.convertRowIndexToModel(it)] }

    private fun ui(f: () -> Unit) = ApplicationManager.getApplication().invokeLater(f)

    fun refresh() {
        status.text = "Loading..."
        val k = (kind.selectedItem as String).takeIf { it != "all" }
        client.search(search.text.trim(), k).whenComplete { res, err ->
            ui {
                if (err != null) {
                    model.rows = emptyList()
                    status.text = "Catalog: " + FflCatalogClient.message(err)
                } else {
                    model.rows = res.asJsonArray.map { it.asJsonObject }
                    status.text = "${model.rows.size} entries"
                }
                model.fireTableDataChanged()
            }
        }
    }

    private fun showDetail() {
        val o = selected() ?: return
        val params = o.get("param_schema")?.takeUnless { it.isJsonNull }
        detail.text = buildString {
            appendLine(o.str("slug") + "  v" + o.str("version") + "  " + o.str("status"))
            if (o.str("title").isNotEmpty()) appendLine(o.str("title"))
            if (o.str("description").isNotEmpty()) appendLine().appendLine(o.str("description"))
            if (o.str("entry_workflow").isNotEmpty()) appendLine().appendLine("Entry workflow: " + o.str("entry_workflow"))
            if (params != null) appendLine().appendLine("Parameters:").appendLine(pretty.toJson(params))
            if (o.str("tags").isNotEmpty()) appendLine().appendLine("Tags: " + o.str("tags"))
        }
        detail.caretPosition = 0
    }

    private fun openSelected() {
        val o = selected() ?: return
        client.get(o.str("slug"), o.int("version")).whenComplete { res, err ->
            ui {
                if (err != null) return@ui notify(project, FflCatalogClient.message(err), NotificationType.ERROR)
                val d = res.asJsonObject
                // a scratch file is a real file on disk, so the language server
                // checks it as you edit, unlike an in-memory view
                val name = d.str("slug") + "-v" + d.str("version") + ".ffl"
                val vf = WriteAction.compute<com.intellij.openapi.vfs.VirtualFile?, RuntimeException> {
                    ScratchRootType.getInstance().createScratchFile(
                        project, name, Language.ANY, d.str("ffl_source"), ScratchFileService.Option.create_new_always,
                    )
                }
                if (vf != null) {
                    vf.putUserData(CATALOG_SLUG, d.str("slug"))
                    FileEditorManager.getInstance(project).openFile(vf, true)
                }
            }
        }
    }

    private fun publishSelected() {
        val o = selected() ?: return
        client.publish(o.str("slug"), o.int("version")).whenComplete { res, err ->
            ui {
                if (err != null) {
                    notify(project, "Publish failed: " + FflCatalogClient.message(err), NotificationType.ERROR)
                } else {
                    val r = res.asJsonObject
                    notify(project, "Published ${r.str("slug")} v${r.str("version")}")
                    refresh()
                }
            }
        }
    }

    private fun runSelected() {
        val o = selected() ?: return
        val dlg = RunDialog(project, o)
        if (!dlg.showAndGet()) return
        val inputs = try {
            JsonParser.parseString(dlg.inputs.text.ifBlank { "{}" }).asJsonObject
        } catch (e: Exception) {
            return notify(project, "Inputs must be a JSON object: ${e.message}", NotificationType.ERROR)
        }
        client.run(o.str("slug"), o.int("version"), inputs, dlg.allowUnpublished.isSelected).whenComplete { res, err ->
            ui {
                if (err != null) {
                    notify(project, "Run refused: " + FflCatalogClient.message(err), NotificationType.ERROR)
                } else {
                    notify(project, "Submitted ${o.str("slug")}: " + res.toString().take(300))
                }
            }
        }
    }
}

private class RunDialog(project: Project, entry: JsonObject) : DialogWrapper(project) {
    val inputs = JBTextArea(10, 60)
    val allowUnpublished = JBCheckBox("Allow an unpublished revision (interactive testing)")

    init {
        title = "Run " + entry.str("slug")
        // prefill every parameter with its default, so the shape is visible
        val prefill = JsonObject()
        entry.get("param_schema")?.takeIf { it.isJsonArray }?.asJsonArray?.forEach { p ->
            val po = p.asJsonObject
            val name = po.str("name")
            if (name.isNotEmpty()) prefill.add(name, po.get("default") ?: com.google.gson.JsonNull.INSTANCE)
        }
        inputs.text = pretty.toJson(prefill)
        allowUnpublished.isSelected = entry.str("status") != "published"
        init()
    }

    override fun createCenterPanel(): JComponent = FormBuilder.createFormBuilder()
        .addLabeledComponentFillVertically("Inputs (JSON):", JBScrollPane(inputs))
        .addComponent(allowUnpublished)
        .panel
}
