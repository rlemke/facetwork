package com.facetwork.ffl

import com.google.gson.JsonArray
import com.intellij.ide.util.PropertiesComponent
import com.intellij.notification.NotificationType
import com.intellij.openapi.actionSystem.ActionUpdateThread
import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.actionSystem.CommonDataKeys
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.fileEditor.FileDocumentManager
import com.intellij.openapi.fileEditor.FileEditorManager
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.project.Project
import com.intellij.openapi.ui.ComboBox
import com.intellij.openapi.ui.DialogWrapper
import com.intellij.openapi.util.Key
import com.intellij.openapi.vfs.VirtualFile
import com.intellij.ui.components.JBTextField
import com.intellij.util.ui.FormBuilder
import javax.swing.JComponent

/** The catalog slug a file was opened from (set on scratch files by Open). */
val CATALOG_SLUG = Key.create<String>("ffl.catalog.slug")

private const val SLUG_PREFIX = "ffl.catalog.slug:"

/** Tools > Save FFL to Catalog, and the tool window's Save button. */
class SaveToCatalogAction : AnAction(), DumbAware {
    override fun actionPerformed(e: AnActionEvent) {
        val project = e.project ?: return
        saveCurrentFile(project, FflCatalogClient(project)) {}
    }

    override fun update(e: AnActionEvent) {
        val f = e.getData(CommonDataKeys.VIRTUAL_FILE)
        e.presentation.isEnabledAndVisible = e.project != null && f?.extension == "ffl"
    }

    override fun getActionUpdateThread() = ActionUpdateThread.BGT
}

fun saveCurrentFile(project: Project, client: FflCatalogClient, after: () -> Unit) {
    val file: VirtualFile? = FileEditorManager.getInstance(project).selectedFiles.firstOrNull { it.extension == "ffl" }
    if (file == null) return notify(project, "Open an .ffl file first", NotificationType.WARNING)
    val doc = FileDocumentManager.getInstance().getDocument(file) ?: return
    val props = PropertiesComponent.getInstance(project)
    val remembered = file.getUserData(CATALOG_SLUG) ?: props.getValue(SLUG_PREFIX + file.path)
    val dlg = SaveDialog(project, remembered ?: file.nameWithoutExtension.substringBefore("-v"))
    if (!dlg.showAndGet()) return
    val slug = dlg.slug.text.trim()
    val params = FflCatalogClient.obj(
        "slug" to slug,
        "source" to doc.text,
        "kind" to dlg.kind.selectedItem as String,
        "title" to dlg.title.text.trim(),
        "note" to dlg.note.text.trim(),
        "summary" to dlg.summary.text.trim(),
        "author" to FflSettings.getInstance().state.author,
    )
    val tags = JsonArray()
    dlg.tags.text.split(',').map { it.trim() }.filter { it.isNotEmpty() }.forEach { tags.add(it) }
    params.add("tags", tags)
    client.save(params).whenComplete { res, err ->
        ApplicationManager.getApplication().invokeLater {
            if (err != null) {
                notify(project, "Save failed: " + FflCatalogClient.message(err), NotificationType.ERROR)
            } else {
                props.setValue(SLUG_PREFIX + file.path, slug)
                val r = res.asJsonObject
                val v = r.get("version")?.toString() ?: "?"
                val how = if (r.get("deduped")?.asBoolean == true) "unchanged, still" else "saved as"
                notify(project, "$slug $how v$v (draft until published)")
                after()
            }
        }
    }
}

private class SaveDialog(project: Project, slugGuess: String) : DialogWrapper(project) {
    val slug = JBTextField(slugGuess)
    val kind = ComboBox(arrayOf("workflow", "library"))
    val title = JBTextField()
    val tags = JBTextField()
    val summary = JBTextField()
    val note = JBTextField()

    init {
        this.setTitle("Save to FFL Catalog")
        init()
    }

    override fun createCenterPanel(): JComponent = FormBuilder.createFormBuilder()
        .addLabeledComponent("Slug:", slug)
        .addLabeledComponent("Kind:", kind)
        .addLabeledComponent("Title:", title)
        .addLabeledComponent("Tags (comma-separated):", tags)
        .addLabeledComponent("Summary (what it is for):", summary)
        .addLabeledComponent("Note (this revision):", note)
        .panel

    override fun doValidate() = if (slug.text.isBlank()) com.intellij.openapi.ui.ValidationInfo("A slug is required", slug) else null
}
