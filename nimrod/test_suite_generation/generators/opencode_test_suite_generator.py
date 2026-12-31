import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from time import time
from typing import Any, Dict, List, Optional

from nimrod.core.merge_scenario_under_analysis import MergeScenarioUnderAnalysis
from nimrod.test_suite_generation.generators.scenario_context import find_source_code_paths
from nimrod.test_suite_generation.generators.test_suite_generator import TestSuiteGenerator
from nimrod.tests.utils import get_config
from nimrod.tools.bin import HAMCREST, JUNIT

# Commands the agent is allowed to run inside the scaffold (see opencode.json).
# NOTE: execution-only commands. File-reading commands (cat/find/grep/head/tail/
# sed/diff...) are intentionally NOT listed: command-prefix patterns cannot see
# file paths (e.g. "cat *" would also match "cat /etc/passwd"), so the agent
# must use the read/glob/grep TOOLS to inspect files. Those tools are confined
# to the scaffold by the "external_directory" deny rule.
_ALLOWED_SHELL_COMMANDS = [
    "mvn", "javac", "javap", "java", "jar",
    "ls", "mkdir", "rm", "cp", "mv", "touch", "echo",
    "git",
]

# Placeholders that may appear in the configured prompt template.
_PROMPT_PLACEHOLDERS = [
    "{project_dir}", "{input_jar}", "{branch}", "{project_name}",
    "{jar_type}", "{targets_json}", "{context_dir}", "{test_dir}",
]


class OpencodeTestSuiteGenerator(TestSuiteGenerator):
    """Generates test suites by delegating to the opencode coding agent (CLI mode).

    For each scenario, SMAT scaffolds a blank Maven project in a directory
    outside of the SMAT repository, containing the scenario jar (as a system
    dependency), JUnit/Hamcrest jars, and the scenario source files as context.
    opencode is then invoked on that project with a user-provided prompt. The
    agent iterates on test generation, compiling and running the tests with
    ``mvn test`` until they compile and pass. Afterwards, the generated test
    files are collected back into SMAT's test suite directory.
    """

    DEFAULT_PROMPT_TEMPLATE = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "opencode_prompt_template.md")

    def __init__(self, java_tool, params: Optional[Dict[str, Any]] = None):
        super().__init__(java_tool)
        global_config = get_config()
        self.params: Dict[str, Any] = {}
        self.params.update(global_config.get("opencode_params", {}))
        if params:
            self.params.update(params)

    def get_generator_tool_name(self) -> str:
        return "OPENCODE"

    # ------------------------------------------------------------------
    # Test suite discovery (only the root of the test suite directory is
    # scanned, so the archived opencode scaffold under 'project/' is
    # neither compiled nor executed as part of the test suite).
    # ------------------------------------------------------------------
    def _get_test_suite_class_paths(self, test_suite_path: str) -> List[str]:
        if not os.path.isdir(test_suite_path):
            return []
        return [
            os.path.join(test_suite_path, entry)
            for entry in os.listdir(test_suite_path)
            if entry.endswith(".java")
            and os.path.isfile(os.path.join(test_suite_path, entry))
        ]

    def _get_test_suite_class_names(self, test_suite_path: str) -> List[str]:
        return [
            os.path.basename(path).replace(".java", "")
            for path in self._get_test_suite_class_paths(test_suite_path)
        ]

    # ------------------------------------------------------------------
    # Main flow
    # ------------------------------------------------------------------
    def _execute_tool_for_tests_generation(self, input_jar: str, test_suite_path: str,
                                           scenario: MergeScenarioUnderAnalysis, use_determinism: bool) -> None:
        if use_determinism:
            logging.debug("Deterministic test suite generation requested; opencode generation is inherently non-deterministic")

        project_root = self.params.get("project_root") or os.path.join(
            tempfile.gettempdir(), "smat_opencode")
        os.makedirs(project_root, exist_ok=True)

        run_id = f"{scenario.project_name}_{scenario.scenario_commits.merge[:6]}_{int(time())}"
        workdir = os.path.join(project_root, run_id)
        project_dir = os.path.join(workdir, "project")
        os.makedirs(project_dir, exist_ok=True)

        branch = self._detect_branch(input_jar, scenario)

        logging.info("Scaffolding opencode project for scenario '%s' (branch: %s) at %s",
                     scenario.project_name, branch, project_dir)
        self._scaffold_project(project_dir, scenario, input_jar, branch)
        self._write_prompt(project_dir, scenario, input_jar, branch)

        try:
            self._invoke_opencode(project_dir)
            self._collect_tests(project_dir, test_suite_path)
            self._copy_compiled_classes(project_dir, test_suite_path)
        except Exception as error:
            logging.error("opencode test suite generation failed for project '%s'. Scaffold kept at %s for debugging: %s",
                          scenario.project_name, project_dir, error)
            raise

        # Keep a copy of the scaffold next to the generated suite (for debugging),
        # then clean up the temporary working directory.
        self._archive_scaffold(project_dir, test_suite_path)
        shutil.rmtree(workdir, ignore_errors=True)

    def _detect_branch(self, input_jar: str, scenario: MergeScenarioUnderAnalysis) -> str:
        """Returns the merge-scenario branch (base/left/right/merge) the given jar belongs to."""
        jar_path = input_jar.split(":")[0]
        for branch in ["base", "left", "right", "merge"]:
            candidate = getattr(scenario.scenario_jars, branch, "")
            if candidate and candidate.split(":")[0] == jar_path:
                return branch
        return "unknown"

    # ------------------------------------------------------------------
    # Scaffolding
    # ------------------------------------------------------------------
    def _scaffold_project(self, project_dir: str, scenario: MergeScenarioUnderAnalysis,
                          input_jar: str, branch: str) -> None:
        src_main = os.path.join(project_dir, "src", "main", "java")
        src_test = os.path.join(project_dir, "src", "test", "java")
        libs_dir = os.path.join(project_dir, "libs")
        context_dir = os.path.join(project_dir, "context")

        for directory in (src_main, src_test, libs_dir, context_dir):
            os.makedirs(directory, exist_ok=True)

        # Scenario jar and test dependencies, as system-scoped dependencies.
        scenario_jar = os.path.join(libs_dir, "scenario.jar")
        shutil.copy2(input_jar.split(":")[0], scenario_jar)
        shutil.copy2(JUNIT, os.path.join(libs_dir, os.path.basename(JUNIT)))
        shutil.copy2(HAMCREST, os.path.join(libs_dir, os.path.basename(HAMCREST)))

        self._write_pom(project_dir)
        self._write_opencode_config(project_dir)
        self._write_gitignore(project_dir)
        self._write_agents_md(project_dir, scenario, input_jar, branch)
        self._copy_context_sources(context_dir, scenario, input_jar)
        self._write_context_files(context_dir, scenario, input_jar, branch)

        self._init_git_repository(project_dir)

    def _init_git_repository(self, project_dir: str) -> None:
        """Makes the scaffold its own git repository so opencode treats it as the
        project root (and never discovers a parent repository such as SMAT's)."""
        try:
            subprocess.run(["git", "init"], cwd=project_dir, check=True,
                           capture_output=True, text=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as error:
            logging.warning("Could not initialize git repository in scaffold at %s: %s", project_dir, error)

    def _copy_context_sources(self, context_dir: str, scenario: MergeScenarioUnderAnalysis,
                              input_jar: str) -> None:
        """Copies the scenario source files (base/left/right/merge) into the
        scaffold as read-only context for the agent. These files are NOT
        compiled by the scaffold's build."""
        targets = scenario.targets or {}
        for class_name in targets.keys():
            short_name = class_name.split('.')[-1]
            try:
                source_paths = find_source_code_paths(
                    input_jar, scenario.jar_type, short_name, scenario.project_name)
            except Exception as error:
                logging.warning("Could not find source code for class '%s' (context will be jar-only): %s",
                                class_name, error)
                continue

            for branch_name, source_path in source_paths.items():
                if not source_path:
                    continue
                dest = os.path.join(context_dir, branch_name, f"{short_name}.java")
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(source_path, dest)

    def _write_context_files(self, context_dir: str, scenario: MergeScenarioUnderAnalysis,
                             input_jar: str, branch: str) -> None:
        targets = scenario.targets or {}
        with open(os.path.join(context_dir, "targets.json"), "w") as file:
            json.dump(targets, file, indent=4)

        scenario_info = {
            "project_name": scenario.project_name,
            "branch": branch,
            "jar_type": scenario.jar_type,
            "input_jar": input_jar,
            "scenario_commits": {
                name: getattr(scenario.scenario_commits, name)
                for name in ["base", "left", "right", "merge"]
            },
            "scenario_jars": {
                name: getattr(scenario.scenario_jars, name)
                for name in ["base", "left", "right", "merge"]
            },
        }
        with open(os.path.join(context_dir, "scenario.json"), "w") as file:
            json.dump(scenario_info, file, indent=4)

    def _write_pom(self, project_dir: str) -> None:
        pom = """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0"
         xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
         xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 http://maven.apache.org/maven-v4_0_0.xsd">
    <modelVersion>4.0.0</modelVersion>

    <groupId>smat.opencode</groupId>
    <artifactId>opencode-test-suite</artifactId>
    <version>1.0-SNAPSHOT</version>
    <packaging>jar</packaging>

    <properties>
        <maven.compiler.source>1.8</maven.compiler.source>
        <maven.compiler.target>1.8</maven.compiler.target>
        <project.build.sourceEncoding>UTF-8</project.build.sourceEncoding>
    </properties>

    <dependencies>
        <dependency>
            <groupId>smat.scenario</groupId>
            <artifactId>scenario-jar</artifactId>
            <version>1.0</version>
            <scope>system</scope>
            <systemPath>${project.basedir}/libs/scenario.jar</systemPath>
        </dependency>
        <dependency>
            <groupId>junit</groupId>
            <artifactId>junit</artifactId>
            <version>4.12</version>
            <scope>system</scope>
            <systemPath>${project.basedir}/libs/junit-4.12.jar</systemPath>
        </dependency>
        <dependency>
            <groupId>org.hamcrest</groupId>
            <artifactId>hamcrest-core</artifactId>
            <version>1.3</version>
            <scope>system</scope>
            <systemPath>${project.basedir}/libs/hamcrest-core-1.3.jar</systemPath>
        </dependency>
    </dependencies>

    <build>
        <plugins>
            <plugin>
                <groupId>org.apache.maven.plugins</groupId>
                <artifactId>maven-compiler-plugin</artifactId>
                <version>3.8.0</version>
                <configuration>
                    <source>1.8</source>
                    <target>1.8</target>
                </configuration>
            </plugin>
            <plugin>
                <groupId>org.apache.maven.plugins</groupId>
                <artifactId>maven-surefire-plugin</artifactId>
                <version>2.22.2</version>
            </plugin>
        </plugins>
    </build>
</project>
"""
        with open(os.path.join(project_dir, "pom.xml"), "w") as file:
            file.write(pom)

    def _write_opencode_config(self, project_dir: str) -> None:
        """Writes a deny-first opencode.json that confines the agent to the
        scaffold directory.

        Rules use last-match-wins semantics, so broad deny rules MUST come
        before the narrower allow rules:
          - 'external_directory * deny' blocks the read/edit/write tools (and
            inferred shell paths) outside the scaffold;
          - 'shell * deny' + an execution-only allowlist after it: the agent
            can run the build (mvn, javac, java, ...) but any other command is
            hard-denied (file inspection must go through the sandboxed
            read/glob/grep tools);
          - network tools, skills, subagents, questions and code mode are denied.

        Important: the shell catch-all must come FIRST, otherwise it would
        match after the allowlist (last match wins) and either deny every
        command or make opencode drop the shell tool altogether.
        """
        permissions: List[Dict[str, str]] = [
            {"action": "external_directory", "resource": "*", "effect": "deny"},
            {"action": "edit", "resource": "*", "effect": "allow"},
            {"action": "read", "resource": "*", "effect": "allow"},
            # Shell: broad deny first, execution-only exceptions after it.
            {"action": "shell", "resource": "*", "effect": "deny"},
        ]
        for command in _ALLOWED_SHELL_COMMANDS:
            permissions.append({"action": "shell", "resource": f"{command} *", "effect": "allow"})
        permissions += [
            {"action": "webfetch", "resource": "*", "effect": "deny"},
            {"action": "websearch", "resource": "*", "effect": "deny"},
            {"action": "skill", "resource": "*", "effect": "deny"},
            {"action": "subagent", "resource": "*", "effect": "deny"},
            {"action": "question", "resource": "*", "effect": "deny"},
            {"action": "execute", "resource": "*", "effect": "deny"},
        ]
        config = {
            "$schema": "https://opencode.ai/config.json",
            "permissions": permissions,
        }
        with open(os.path.join(project_dir, "opencode.json"), "w") as file:
            json.dump(config, file, indent=2)

    def _write_gitignore(self, project_dir: str) -> None:
        with open(os.path.join(project_dir, ".gitignore"), "w") as file:
            file.write("target/\n*.class\n")

    def _write_agents_md(self, project_dir: str, scenario: MergeScenarioUnderAnalysis,
                         input_jar: str, branch: str) -> None:
        agents_md = f"""# SMAT OpenCode Test Suite Generation Sandbox

This project is a sandbox used to generate a JUnit 4 test suite for a Java
library provided as `libs/scenario.jar` (scenario branch: {branch}).

## Hard rules
- Write all test classes in `src/test/java` in the **default package**
  (no `package` declaration).
- Use JUnit 4 only (`org.junit.Test`, `org.junit.Assert`).
- Name test methods `test0`, `test1`, `test2`, ... (unique within each class).
- Only use the public API of the classes under test. Context material lives in
  `context/` (source files per branch and `context/targets.json` with the
  target classes and methods).
- Do not read or write any file outside this project directory.

## Verify your work
- Compile and run the tests with: `mvn test`
- Iterate until `mvn test` succeeds and all tests pass.

## Tool usage
- The shell is reserved for build commands (`mvn`, `javac`, `javap`, `java`,
  `jar`, `ls`, `git`, ...). Use the `read`, `glob` and `grep` tools to inspect
  files instead of `cat`/`find`/`grep` shell commands.
"""
        with open(os.path.join(project_dir, "AGENTS.md"), "w") as file:
            file.write(agents_md)

    # ------------------------------------------------------------------
    # Prompt
    # ------------------------------------------------------------------
    def _write_prompt(self, project_dir: str, scenario: MergeScenarioUnderAnalysis,
                      input_jar: str, branch: str) -> None:
        template_path = self.params.get("prompt_template_path") or self.DEFAULT_PROMPT_TEMPLATE
        if not os.path.isfile(template_path):
            raise FileNotFoundError(f"opencode prompt template not found: {template_path}")

        with open(template_path, "r", encoding="utf-8") as file:
            template = file.read()

        values = {
            "{project_dir}": project_dir,
            "{input_jar}": input_jar,
            "{branch}": branch,
            "{project_name}": scenario.project_name,
            "{jar_type}": scenario.jar_type,
            "{targets_json}": json.dumps(scenario.targets or {}, indent=2),
            "{context_dir}": os.path.join(project_dir, "context"),
            "{test_dir}": os.path.join(project_dir, "src", "test", "java"),
        }
        for placeholder in _PROMPT_PLACEHOLDERS:
            if placeholder in template:
                template = template.replace(placeholder, str(values[placeholder]))

        with open(os.path.join(project_dir, "PROMPT.md"), "w", encoding="utf-8") as file:
            file.write(template)

    @staticmethod
    def _task_message() -> str:
        return ("Complete the task described in the attached PROMPT.md: generate the "
                "JUnit 4 test suite under src/test/java and iterate with `mvn test` "
                "until it compiles and all tests pass.")

    # ------------------------------------------------------------------
    # opencode invocation
    # ------------------------------------------------------------------
    def _invoke_opencode(self, project_dir: str) -> None:
        binary = shutil.which("opencode")
        if binary is None:
            raise FileNotFoundError(
                "The 'opencode' binary was not found in PATH. Install opencode "
                "(https://opencode.ai) to use the OPENCODE test suite generator.")

        command = [binary, "run", "--auto"]
        if self.params.get("use_standalone", True):
            command.append("--standalone")
        model = self.params.get("model")
        if model:
            command += ["--model", str(model)]
        agent = self.params.get("agent")
        if agent:
            command += ["--agent", str(agent)]
        command += ["--file", os.path.join(project_dir, "PROMPT.md"), self._task_message()]

        timeout = int(self.params.get("timeout_seconds", 1800))
        logging.info("Invoking opencode in %s (timeout: %ss)", project_dir, timeout)
        logging.debug("opencode command: %s", " ".join(command))

        try:
            result = subprocess.run(command, cwd=project_dir, timeout=timeout,
                                    capture_output=True, text=True)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"opencode run timed out after {timeout}s") from error
        except FileNotFoundError as error:
            raise FileNotFoundError(
                "The 'opencode' binary was not found in PATH. Install opencode "
                "(https://opencode.ai) to use the OPENCODE test suite generator.") from error

        self._log_command_output(result.stdout, result.stderr)

        if result.returncode != 0:
            raise RuntimeError(f"opencode run exited with status {result.returncode}")

    @staticmethod
    def _log_command_output(stdout: str, stderr: str) -> None:
        for stream, output in (("stdout", stdout), ("stderr", stderr)):
            if output and output.strip():
                logging.debug("opencode %s (last 4000 chars):\n%s", stream, output[-4000:])

    # ------------------------------------------------------------------
    # Result collection
    # ------------------------------------------------------------------
    def _collect_tests(self, project_dir: str, test_suite_path: str) -> List[str]:
        """Collects the test files generated by opencode and copies them (flat,
        without package declarations) into the SMAT test suite directory."""
        tests_root = os.path.join(project_dir, "src", "test", "java")
        test_files: List[str] = []
        for root, _, files in os.walk(tests_root):
            for file_name in files:
                if file_name.endswith(".java"):
                    test_files.append(os.path.join(root, file_name))

        if not test_files:
            raise ValueError(
                f"opencode did not generate any test files under {tests_root}")

        by_name: Dict[str, List[str]] = {}
        for source_path in test_files:
            by_name.setdefault(os.path.basename(source_path), []).append(source_path)

        collected: List[str] = []
        for base_name, sources in by_name.items():
            for index, source_path in enumerate(sources):
                dest_name = base_name
                if len(sources) > 1 and index > 0:
                    stem, ext = os.path.splitext(base_name)
                    dest_name = f"{stem}_{index}{ext}"

                with open(source_path, "r", encoding="utf-8") as file:
                    content = file.read()

                content = self._strip_package_declaration(content)
                self._check_test_method_names(base_name, content)

                dest_path = os.path.join(test_suite_path, dest_name)
                with open(dest_path, "w", encoding="utf-8") as file:
                    file.write(content)
                collected.append(dest_path)
                logging.info("Collected opencode-generated test class %s", dest_name)

        return collected

    @staticmethod
    def _strip_package_declaration(content: str) -> str:
        """Removes the package declaration so tests live in the default package
        (matching SMAT's test suite layout and executor expectations)."""
        return re.sub(r'^\s*package\s+[\w.]+\s*;\s*\n?', '', content, count=1, flags=re.MULTILINE)

    @staticmethod
    def _check_test_method_names(class_file: str, content: str) -> None:
        """Warns when generated test methods do not follow SMAT's `testN`
        convention (which the executor relies on for result parsing)."""
        pattern = re.compile(r'@Test(?:\([^)]*\))?\s*(?:public\s+)?void\s+(\w+)\s*\(')
        names = pattern.findall(content)
        non_conforming = [name for name in names if not re.fullmatch(r'test\d+', name)]
        if non_conforming:
            logging.warning(
                "Test methods %s in %s do not follow the 'testN' naming convention "
                "expected by SMAT's test executor", non_conforming, class_file)

    def _archive_scaffold(self, project_dir: str, test_suite_path: str) -> None:
        """Copies the opencode scaffold next to the generated test suite for debugging."""
        dest = os.path.join(test_suite_path, "project")
        if os.path.exists(dest):
            shutil.rmtree(dest)
        shutil.copytree(project_dir, dest, ignore=shutil.ignore_patterns('.git', 'target'))

    def _copy_compiled_classes(self, project_dir: str, test_suite_path: str) -> None:
        """Copies the maven-compiled test classes (default package only) into the
        suite's ``classes`` directory.

        This is a safety net: the base class compiles test files one at a time
        with javac, which can fail when generated test classes reference each
        other. The classes produced by opencode's successful ``mvn test`` run
        are already correct, and javac only ever overwrites them on success.
        """
        compiled_dir = os.path.join(project_dir, "target", "test-classes")
        classes_dir = os.path.join(test_suite_path, "classes")
        if not os.path.isdir(compiled_dir):
            logging.warning(
                "No maven-compiled test classes found at %s. The agent did not "
                "finish with a successful `mvn test`; falling back to javac-only "
                "compilation, which may fail for unverified tests.", compiled_dir)
            return

        copied = 0
        for entry in os.listdir(compiled_dir):
            if entry.endswith(".class"):
                shutil.copy2(os.path.join(compiled_dir, entry), os.path.join(classes_dir, entry))
                copied += 1
        logging.info("Copied %d compiled test classes from %s", copied, compiled_dir)
