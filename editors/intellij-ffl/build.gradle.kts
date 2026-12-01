import org.jetbrains.kotlin.gradle.dsl.JvmTarget
import org.jetbrains.kotlin.gradle.dsl.KotlinVersion

plugins {
    id("org.jetbrains.kotlin.jvm") version "2.3.21"
    id("org.jetbrains.intellij.platform") version "2.20.1"
}

group = providers.gradleProperty("pluginGroup").get()
version = providers.gradleProperty("pluginVersion").get()

repositories {
    mavenCentral()
    intellijPlatform { defaultRepositories() }
}

dependencies {
    intellijPlatform {
        // -PideaLocalPath=/path/to/IntelliJ IDEA.app builds against an installed
        // IDE instead of downloading one (the path stays on the command line,
        // never in this file).
        val local = providers.gradleProperty("ideaLocalPath").orNull
        if (local != null) local(local) else intellijIdea(providers.gradleProperty("platformVersion"))
        plugin("com.redhat.devtools.lsp4ij", providers.gradleProperty("lsp4ijVersion").get())
        bundledPlugin("org.jetbrains.plugins.textmate")
        // CompileTask (the FFL check in Build) lives in the Java plugin; the
        // plugin.xml dependency on it is optional
        bundledPlugin("com.intellij.java")
    }
    testImplementation("junit:junit:4.13.2")
}

kotlin {
    compilerOptions {
        jvmTarget.set(JvmTarget.JVM_21)
        // 2024.2 ships the Kotlin 2.0 stdlib: do not call anything newer
        apiVersion.set(KotlinVersion.KOTLIN_2_0)
        languageVersion.set(KotlinVersion.KOTLIN_2_0)
    }
}

// The TextMate grammar has one home, editors/vscode-ffl; the plugin ships a
// copy of that directory next to its jar (a TextMate bundle must be real files
// on disk, not a jar resource).
val textmateBundle = layout.projectDirectory.dir("../vscode-ffl")

intellijPlatform {
    pluginConfiguration {
        ideaVersion {
            sinceBuild = providers.gradleProperty("pluginSinceBuild")
            untilBuild = provider { null }
        }
    }
    buildSearchableOptions = false
}

tasks {
    runIde {
        // -PopenPaths=DIR|FILE opens a project (and a file in it) in the sandbox IDE
        providers.gradleProperty("openPaths").orNull?.let { args(it.split("|")) }
        jvmArgs(
            "-Didea.trust.all.projects=true",
            "-Djb.consents.confirmation.enabled=false",
            "-Dide.show.tips.on.startup.default.value=false",
            "-Didea.log.debug.categories=#com.redhat.devtools.lsp4ij,#com.facetwork.ffl",        )
    }
    // every sandbox (buildPlugin's and runIde's), not only the default one
    withType<org.jetbrains.intellij.platform.gradle.tasks.PrepareSandboxTask>().configureEach {
        from(textmateBundle) {
            include("package.json", "language-configuration.json", "syntaxes/**")
            into(intellijPlatform.projectName.map { "$it/textmate" })
        }
    }
}
