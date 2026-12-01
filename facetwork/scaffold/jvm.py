# Copyright 2025 Ralph Lemke
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Java and Scala handler scaffolds for the polyglot agent SDKs.

Each language gets the same four pieces as the Python scaffold: a handler
whose params are read into typed variables and whose return fields are
listed, a runnable agent that registers it, a test, and a build file. The
SDKs are agents/java/fw-agent (package afl.agent) and agents/scala/fw-agent
(package fw.agent).
"""

from __future__ import annotations

import re

from . import FacetSpec

_RESERVED = {
    "abstract",
    "assert",
    "boolean",
    "break",
    "byte",
    "case",
    "catch",
    "char",
    "class",
    "const",
    "continue",
    "default",
    "do",
    "double",
    "else",
    "enum",
    "extends",
    "final",
    "finally",
    "float",
    "for",
    "goto",
    "if",
    "implements",
    "import",
    "instanceof",
    "int",
    "interface",
    "long",
    "native",
    "new",
    "package",
    "private",
    "protected",
    "public",
    "return",
    "short",
    "static",
    "strictfp",
    "super",
    "switch",
    "synchronized",
    "this",
    "throw",
    "throws",
    "transient",
    "try",
    "void",
    "volatile",
    "while",
    "var",
    "record",
    "yield",
    "type",
    "object",
    "val",
    "def",
    "given",
    "match",
    "then",
    "with",
    "trait",
    "lazy",
    "sealed",
    "override",
    "implicit",
    "using",
    "end",
    "export",
}

# Names the generated handler already uses for the runtime callbacks.
_TAKEN = {"params", "log", "heartbeat", "cancelled", "result"}


def _ident(name: str) -> str:
    """A name usable as a Java/Scala identifier (FFL names usually already are)."""
    s = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if not s or s[0].isdigit():
        s = "_" + s
    return s + "_" if (s in _RESERVED or s in _TAKEN) else s


def _kebab(name: str) -> str:
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", s).lower()


def default_package(spec: FacetSpec) -> str:
    """osm.Routing.GraphHopper -> osm.routing.graphhopper."""
    ns = spec.namespace or "handlers"
    return ".".join(_ident(seg.lower()) for seg in ns.split("."))


def _comment(text: str) -> str:
    return text.replace("*/", "* /")


def _sig_line(spec: FacetSpec) -> str:
    params = ", ".join(f"{n}: {t}" for n, t in spec.params)
    rets = ", ".join(f"{n}: {t}" for n, t in spec.returns)
    return f"event facet {spec.short_name}({params})" + (f" => ({rets})" if rets else "")


def _strlit(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ret_doc(spec: FacetSpec, n: str) -> str:
    return f" -- {spec.return_docs[n]}" if spec.return_docs.get(n) else ""


def _param_doc(spec: FacetSpec, n: str) -> str:
    return f"  // {spec.param_docs[n]}" if spec.param_docs.get(n) else ""


# ---------------------------------------------------------------------------
# Java
# ---------------------------------------------------------------------------

_JAVA_READ = {
    "String": ("String", "(String) params.get({k})"),
    "Int": ("int", "((Number) params.get({k})).intValue()"),
    "Long": ("long", "((Number) params.get({k})).longValue()"),
    "Double": ("double", "((Number) params.get({k})).doubleValue()"),
    "Boolean": ("boolean", "(Boolean) params.get({k})"),
    "Json": ("Object", "params.get({k})"),
}

_JAVA_SAMPLE = {
    "String": '""',
    "Int": "0",
    "Long": "0L",
    "Double": "0.0",
    "Boolean": "false",
    "Json": "new HashMap<String, Object>()",
}


def _java_read(ffl_type: str) -> tuple[str, str]:
    if ffl_type.startswith("["):
        return "List<Object>", "(List<Object>) params.get({k})"
    return _JAVA_READ.get(
        ffl_type, ("Map<String, Object>", "(Map<String, Object>) params.get({k})")
    )


def _java_sample(ffl_type: str) -> str:
    if ffl_type.startswith("["):
        return "new ArrayList<Object>()"
    return _JAVA_SAMPLE.get(ffl_type, "new HashMap<String, Object>()")


def java_handler(spec: FacetSpec, package: str) -> str:
    cls = f"{spec.short_name}Handler"
    reads = (
        "\n".join(
            f"        {_java_read(t)[0]} {_ident(n)} = {_java_read(t)[1].format(k=_strlit(n))};"
            f"  // FFL {t}{_param_doc(spec, n)}"
            for n, t in spec.params
        )
        or "        // (the facet takes no parameters)"
    )
    puts = "\n".join(
        f"        // result.put({_strlit(n)}, ...);  // FFL {t}{_ret_doc(spec, n)}"
        for n, t in (spec.returns or [("ok", "Boolean")])
    )
    returns_set = ", ".join(_strlit(n) for n in spec.return_names)
    doc = _comment(spec.doc or "TODO: say what this facet does.")
    return f"""package {package};

import afl.agent.Handler;
import afl.agent.PermanentError;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.BiConsumer;
import java.util.function.Supplier;

/**
 * Handler for {{@code {spec.qualified_name}}}: SCAFFOLD, generated by
 * {{@code fw ffl scaffold --lang java}}. Implement and review before deploying.
 *
 * <p>{doc}
 *
 * <p>The FFL contract:
 * <pre>
 * {_comment(_sig_line(spec))}
 * </pre>
 */
public final class {cls} implements Handler {{

    /** The facet this handles, exactly as the FFL names it. */
    public static final String FACET = {_strlit(spec.qualified_name)};

    /**
     * The return fields the FFL declares. {{@link #handle}} must return exactly
     * these keys; the generated test checks it, so a later FFL change shows up there.
     */
    public static final Set<String> RETURNS = Set.of({returns_set});

    @Override
    @SuppressWarnings("unchecked")
    public Map<String, Object> handle(Map<String, Object> params) throws Exception {{
        // Callbacks the agent puts next to the facet's params (null in a plain unit test).
        // log.accept(message, "info"|"warning"|"error") writes to the step's log.
        BiConsumer<String, String> log = (BiConsumer<String, String>) params.get("_step_log");
        // heartbeat.accept(percent, message) keeps a long task's lease alive.
        BiConsumer<Integer, String> heartbeat =
                (BiConsumer<Integer, String>) params.get("_task_heartbeat");
        // cancelled.get() is true once the run was terminated or the task reclaimed:
        // check it between batches and stop early.
        Supplier<Boolean> cancelled = (Supplier<Boolean>) params.get("_is_cancelled");

{reads}

        // TODO: implement. Throw PermanentError for input that no retry can fix;
        // any other exception is retried. Fill result with exactly the RETURNS keys.
        Map<String, Object> result = new LinkedHashMap<>();
{puts}
        throw new UnsupportedOperationException("scaffold: implement " + FACET);
        // return result;
    }}
}}
"""


def java_agent(spec: FacetSpec, package: str) -> str:
    handler = f"{spec.short_name}Handler"
    return f"""package {package};

import afl.agent.AgentPoller;
import afl.agent.AgentPollerConfig;

/**
 * Runs {{@link {handler}}} as a Facetwork agent: claims {{@code {spec.qualified_name}}}
 * tasks from MongoDB, runs the handler, and writes the returns back.
 *
 * <p>Configuration comes from the environment, like the Python runners:
 * {{@code FW_MONGODB_URL}}, {{@code FW_MONGODB_DATABASE}}, {{@code FW_MAX_CONCURRENT}}.
 * Tasks for this facet are on the task list {{@code {spec.top_namespace}}} (its
 * top-level namespace). Register more handlers on the same poller to serve more
 * facets from one process.
 */
public final class {spec.short_name}Agent {{

    public static void main(String[] args) throws Exception {{
        AgentPollerConfig config = AgentPollerConfig.fromEnvironment()
                .withServiceName({_strlit(_kebab(spec.short_name) + "-agent")})
                .withTaskList({_strlit(spec.top_namespace)});
        AgentPoller poller = new AgentPoller(config);
        poller.register({handler}.FACET, new {handler}());
        Runtime.getRuntime().addShutdownHook(new Thread(poller::stop));
        System.out.println("[" + config.serviceName() + "] handlers=" + poller.registeredHandlers());
        poller.start();  // blocks
    }}
}}
"""


def java_test(spec: FacetSpec, package: str) -> str:
    handler = f"{spec.short_name}Handler"
    puts = "\n".join(f"        p.put({_strlit(n)}, {_java_sample(t)});" for n, t in spec.params)
    return f"""package {package};

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.Map;
import org.junit.jupiter.api.Disabled;
import org.junit.jupiter.api.Test;

class {handler}Test {{

    /** Replace these with realistic inputs once the handler does something. */
    private static Map<String, Object> sample() {{
        Map<String, Object> p = new HashMap<>();
{puts}
        return p;
    }}

    @Test
    void notYetImplemented() {{
        // Delete this test once handle() is implemented.
        assertThrows(UnsupportedOperationException.class, () -> new {handler}().handle(sample()));
    }}

    @Disabled("enable once handle() is implemented")
    @Test
    void returnsExactlyTheDeclaredFields() throws Exception {{
        // Fails when the FFL return clause and the handler disagree.
        assertEquals({handler}.RETURNS, new {handler}().handle(sample()).keySet());
    }}
}}
"""


def java_pom(spec: FacetSpec, package: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!-- Generated by fw ffl scaffold. Needs the Facetwork agent library in the local
     Maven repository: (cd <facetwork>/agents/java/fw-agent && mvn install).
     Run the agent with: mvn -q compile exec:java -->
<project xmlns="http://maven.apache.org/POM/4.0.0"
         xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
         xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 http://maven.apache.org/xsd/maven-4.0.0.xsd">
    <modelVersion>4.0.0</modelVersion>

    <groupId>{package}</groupId>
    <artifactId>{_kebab(spec.short_name)}-agent</artifactId>
    <version>0.1.0</version>
    <packaging>jar</packaging>

    <properties>
        <maven.compiler.release>17</maven.compiler.release>
        <project.build.sourceEncoding>UTF-8</project.build.sourceEncoding>
    </properties>

    <dependencies>
        <dependency>
            <groupId>afl</groupId>
            <artifactId>fw-agent</artifactId>
            <version>0.1.0</version>
        </dependency>
        <dependency>
            <groupId>org.junit.jupiter</groupId>
            <artifactId>junit-jupiter</artifactId>
            <version>5.10.0</version>
            <scope>test</scope>
        </dependency>
    </dependencies>

    <build>
        <plugins>
            <plugin>
                <groupId>org.apache.maven.plugins</groupId>
                <artifactId>maven-compiler-plugin</artifactId>
                <version>3.11.0</version>
            </plugin>
            <plugin>
                <groupId>org.apache.maven.plugins</groupId>
                <artifactId>maven-surefire-plugin</artifactId>
                <version>3.1.2</version>
            </plugin>
            <plugin>
                <groupId>org.codehaus.mojo</groupId>
                <artifactId>exec-maven-plugin</artifactId>
                <version>3.1.0</version>
                <configuration>
                    <mainClass>{package}.{spec.short_name}Agent</mainClass>
                </configuration>
            </plugin>
        </plugins>
    </build>
</project>
"""


# ---------------------------------------------------------------------------
# Scala
# ---------------------------------------------------------------------------

_SCALA_READ = {
    "String": ("String", "params({k}).asInstanceOf[String]"),
    "Int": ("Int", "params({k}).asInstanceOf[Number].intValue"),
    "Long": ("Long", "params({k}).asInstanceOf[Number].longValue"),
    "Double": ("Double", "params({k}).asInstanceOf[Number].doubleValue"),
    "Boolean": ("Boolean", "params({k}).asInstanceOf[Boolean]"),
    "Json": ("Any", "params({k})"),
}

_SCALA_SAMPLE = {
    "String": '""',
    "Int": "0",
    "Long": "0L",
    "Double": "0.0",
    "Boolean": "false",
    "Json": "Map.empty[String, Any]",
}


def _scala_read(ffl_type: str) -> tuple[str, str]:
    if ffl_type.startswith("["):
        return "Seq[Any]", "params({k}).asInstanceOf[Seq[Any]]"
    return _SCALA_READ.get(
        ffl_type, ("Map[String, Any]", "params({k}).asInstanceOf[Map[String, Any]]")
    )


def _scala_sample(ffl_type: str) -> str:
    if ffl_type.startswith("["):
        return "Seq.empty[Any]"
    return _SCALA_SAMPLE.get(ffl_type, "Map.empty[String, Any]")


def scala_handler(spec: FacetSpec, package: str) -> str:
    obj = f"{spec.short_name}Handler"
    reads = (
        "\n".join(
            f"    val {_ident(n)}: {_scala_read(t)[0]} = {_scala_read(t)[1].format(k=_strlit(n))}"
            f"  // FFL {t}{_param_doc(spec, n)}"
            for n, t in spec.params
        )
        or "    // (the facet takes no parameters)"
    )
    rets = "\n".join(
        f"    //   {_strlit(n)} -> ...,  // FFL {t}{_ret_doc(spec, n)}"
        for n, t in (spec.returns or [("ok", "Boolean")])
    )
    returns_set = ", ".join(_strlit(n) for n in spec.return_names)
    doc = _comment(spec.doc or "TODO: say what this facet does.")
    return f"""package {package}

import fw.agent.PermanentError

/** Handler for `{spec.qualified_name}`: SCAFFOLD, generated by
  * `fw ffl scaffold --lang scala`. Implement and review before deploying.
  *
  * {doc}
  *
  * The FFL contract:
  * {{{{{{
  * {_comment(_sig_line(spec))}
  * }}}}}}
  */
object {obj}:

  /** The facet this handles, exactly as the FFL names it. */
  val Facet = {_strlit(spec.qualified_name)}

  /** The return fields the FFL declares. `handle` must return exactly these keys;
    * the generated test checks it, so a later FFL change shows up there.
    */
  val Returns: Set[String] = Set({returns_set})

  def handle(params: Map[String, Any]): Map[String, Any] =
    // Callbacks the agent puts next to the facet's params (absent in a plain unit test).
    // log(message, "info"|"warning"|"error") writes to the step's log.
    val log: (String, String) => Unit =
      params.get("_step_log").map(_.asInstanceOf[(String, String) => Unit]).getOrElse((_, _) => ())
    // heartbeat(Some(percent), Some(message)) keeps a long task's lease alive.
    val heartbeat: (Option[Int], Option[String]) => Unit =
      params.get("_task_heartbeat").map(_.asInstanceOf[(Option[Int], Option[String]) => Unit])
        .getOrElse((_, _) => ())
    // cancelled() is true once the run was terminated or the task reclaimed:
    // check it between batches and stop early.
    val cancelled: () => Boolean =
      params.get("_is_cancelled").map(_.asInstanceOf[() => Boolean]).getOrElse(() => false)

{reads}

    // TODO: implement. Throw PermanentError for input that no retry can fix;
    // any other exception is retried. Then return exactly the Returns keys:
    // Map(
{rets}
    // )
    throw new UnsupportedOperationException(s"scaffold: implement ${{Facet}}")
"""


def scala_agent(spec: FacetSpec, package: str) -> str:
    handler = f"{spec.short_name}Handler"
    return f"""package {package}

import fw.agent.{{AgentPoller, AgentPollerConfig}}

/** Runs [[{handler}]] as a Facetwork agent: claims `{spec.qualified_name}` tasks
  * from MongoDB, runs the handler, and writes the returns back.
  *
  * Configuration comes from the environment, like the Python runners
  * (`FW_MONGODB_URL`, `FW_MONGODB_DATABASE`). Tasks for this facet are on the
  * task list `{spec.top_namespace}` (its top-level namespace). Register more
  * handlers on the same poller to serve more facets from one process.
  */
@main def run{spec.short_name}Agent(): Unit =
  val config = AgentPollerConfig.fromEnvironment()
    .copy(serviceName = {_strlit(_kebab(spec.short_name) + "-agent")}, taskList = {_strlit(spec.top_namespace)})
  val poller = AgentPoller(config)
  poller.register({handler}.Facet)({handler}.handle)
  sys.addShutdownHook(poller.stop())
  println(s"[${{config.serviceName}}] handlers=${{poller.registeredNames.mkString(",")}}")
  poller.start() // blocks
"""


def scala_test(spec: FacetSpec, package: str) -> str:
    handler = f"{spec.short_name}Handler"
    entries = ", ".join(f"{_strlit(n)} -> {_scala_sample(t)}" for n, t in spec.params)
    return f"""package {package}

import org.scalatest.funsuite.AnyFunSuite

class {handler}Spec extends AnyFunSuite:

  // Replace these with realistic inputs once the handler does something.
  private val sample: Map[String, Any] = Map({entries})

  test("not yet implemented") {{
    // Delete this test once handle is implemented.
    assertThrows[UnsupportedOperationException]({handler}.handle(sample))
  }}

  ignore("returns exactly the declared fields") {{
    // Fails when the FFL return clause and the handler disagree.
    assert({handler}.handle(sample).keySet == {handler}.Returns)
  }}
"""


def scala_build(spec: FacetSpec, package: str) -> str:
    return f"""// Generated by fw ffl scaffold. Needs the Facetwork agent library published
// locally: (cd <facetwork>/agents/scala/fw-agent && sbt publishLocal).
// Run the agent with: sbt run
lazy val root = (project in file("."))
  .settings(
    name := {_strlit(_kebab(spec.short_name) + "-agent")},
    organization := {_strlit(package)},
    version := "0.1.0",
    scalaVersion := "3.3.4",
    libraryDependencies ++= Seq(
      "afl" %% "fw-agent" % "0.1.0",
      "org.scalatest" %% "scalatest" % "3.2.19" % Test
    )
  )
"""


def jvm_files(spec: FacetSpec, lang: str, package: str | None = None) -> dict[str, str]:
    """Relative path -> content for a Maven (java) or sbt (scala) project."""
    pkg = package or default_package(spec)
    path = pkg.replace(".", "/")
    s = spec.short_name
    if lang == "java":
        return {
            f"src/main/java/{path}/{s}Handler.java": java_handler(spec, pkg),
            f"src/main/java/{path}/{s}Agent.java": java_agent(spec, pkg),
            f"src/test/java/{path}/{s}HandlerTest.java": java_test(spec, pkg),
            "pom.xml": java_pom(spec, pkg),
        }
    if lang == "scala":
        return {
            f"src/main/scala/{path}/{s}Handler.scala": scala_handler(spec, pkg),
            f"src/main/scala/{path}/{s}Agent.scala": scala_agent(spec, pkg),
            f"src/test/scala/{path}/{s}HandlerSpec.scala": scala_test(spec, pkg),
            "build.sbt": scala_build(spec, pkg),
            # the SDK's own sbt; without a pin, whatever sbt is installed rewrites it
            "project/build.properties": "sbt.version=1.10.7\n",
        }
    raise ValueError(f"unknown language {lang!r}: expected python, java or scala")
