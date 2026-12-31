import json
import os
import shutil
import subprocess
import tempfile
from unittest import TestCase, mock

from nimrod.core.merge_scenario_under_analysis import (
    MergeScenarioUnderAnalysis,
    ScenarioInformation,
)
from nimrod.test_suite_generation.generators.opencode_test_suite_generator import (
    OpencodeTestSuiteGenerator,
)


class OpencodeGeneratorTestCase(TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="smat_opencode_test_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.jar_path = os.path.join(self.tmp, "scenario.jar")
        with open(self.jar_path, "wb") as jar:
            jar.write(b"")

        self.scenario = MergeScenarioUnderAnalysis(
            project_name="test-project",
            run_analysis=True,
            scenario_commits=ScenarioInformation(
                base="a" * 40, left="b" * 40, right="c" * 40, merge="d" * 40),
            targets={},
            scenario_jars=ScenarioInformation(
                base=self.jar_path, left=self.jar_path,
                right=self.jar_path, merge=self.jar_path),
            jar_type="transformed",
        )

    def make_generator(self, params=None):
        return OpencodeTestSuiteGenerator(java_tool=None, params=params)

    # ------------------------------------------------------------------
    # Scaffolding
    # ------------------------------------------------------------------
    def test_scaffold_project_creates_expected_files(self):
        project_dir = os.path.join(self.tmp, "project")
        generator = self.make_generator()
        generator._scaffold_project(project_dir, self.scenario, self.jar_path, "left")

        self.assertTrue(os.path.isfile(os.path.join(project_dir, "pom.xml")))
        self.assertTrue(os.path.isfile(os.path.join(project_dir, "opencode.json")))
        self.assertTrue(os.path.isfile(os.path.join(project_dir, "AGENTS.md")))
        self.assertTrue(os.path.isfile(os.path.join(project_dir, ".gitignore")))
        self.assertTrue(os.path.isfile(os.path.join(project_dir, "context", "targets.json")))
        self.assertTrue(os.path.isfile(os.path.join(project_dir, "context", "scenario.json")))

        for lib in ("scenario.jar", "junit-4.12.jar", "hamcrest-core-1.3.jar"):
            self.assertTrue(os.path.isfile(os.path.join(project_dir, "libs", lib)),
                            f"missing lib {lib}")

        with open(os.path.join(project_dir, "pom.xml")) as pom:
            pom_content = pom.read()
        self.assertIn("${project.basedir}/libs/scenario.jar", pom_content)
        self.assertIn("maven-surefire-plugin", pom_content)

        if shutil.which("git"):
            self.assertTrue(os.path.isdir(os.path.join(project_dir, ".git")))

    def test_opencode_config_is_deny_first(self):
        project_dir = os.path.join(self.tmp, "project")
        generator = self.make_generator()
        generator._scaffold_project(project_dir, self.scenario, self.jar_path, "left")

        with open(os.path.join(project_dir, "opencode.json")) as config_file:
            config = json.load(config_file)

        permissions = config["permissions"]
        shell_rules = [rule for rule in permissions if rule["action"] == "shell"]

        # Broad shell deny must come FIRST (last-match-wins) so the allowlist
        # exceptions after it take effect and the shell tool stays available.
        self.assertEqual({"action": "shell", "resource": "*", "effect": "deny"},
                         shell_rules[0])
        shell_allowed = [rule["resource"] for rule in shell_rules[1:]]
        self.assertIn("mvn *", shell_allowed)
        self.assertIn("javac *", shell_allowed)
        self.assertIn("javap *", shell_allowed)
        self.assertIn("java *", shell_allowed)
        # File-reading commands must NOT be in the shell allowlist: their
        # prefixes cannot be restricted to the scaffold (the sandboxed
        # read/glob/grep tools are used for file inspection instead).
        for reading_command in ("cat", "find", "grep", "head", "tail", "sed"):
            self.assertNotIn(f"{reading_command} *", shell_allowed)

        self.assertIn(
            {"action": "external_directory", "resource": "*", "effect": "deny"},
            permissions)
        self.assertIn(
            {"action": "edit", "resource": "*", "effect": "allow"},
            permissions)
        self.assertIn(
            {"action": "webfetch", "resource": "*", "effect": "deny"},
            permissions)

    def test_context_sources_copied_per_branch(self):
        # Simulate the dataset layout: <tmp>/transformed/<commit>.jar with a
        # sibling 'source' directory holding base/left/right/merge sources
        # (named after the branch, e.g. source/Calculator/left.java).
        jar_dir = os.path.join(self.tmp, "transformed")
        source_dir = os.path.join(self.tmp, "source", "Calculator")
        os.makedirs(jar_dir)
        os.makedirs(source_dir)
        for branch in ("base", "left", "right", "merge"):
            with open(os.path.join(source_dir, f"{branch}.java"), "w") as source:
                source.write(f"package pkg; // {branch}\npublic class Calculator {{}}")

        input_jar = os.path.join(jar_dir, "left-commit.jar")
        with open(input_jar, "wb") as jar:
            jar.write(b"")

        scenario = MergeScenarioUnderAnalysis(
            project_name="test-project",
            run_analysis=True,
            scenario_commits=ScenarioInformation(
                base="a" * 40, left="b" * 40, right="c" * 40, merge="d" * 40),
            targets={"pkg.Calculator": ["sum()"]},
            scenario_jars=ScenarioInformation(
                base=input_jar, left=input_jar, right=input_jar, merge=input_jar),
            jar_type="transformed",
        )

        project_dir = os.path.join(self.tmp, "project")
        generator = self.make_generator()
        generator._scaffold_project(project_dir, scenario, input_jar, "left")

        for branch in ("base", "left", "right", "merge"):
            context_file = os.path.join(
                project_dir, "context", branch, "Calculator.java")
            self.assertTrue(os.path.isfile(context_file),
                            f"missing context source for branch {branch}")

    def test_write_prompt_substitutes_placeholders(self):
        template = ("project={project_dir} jar={input_jar} branch={branch} "
                    "name={project_name} type={jar_type} targets={targets_json} "
                    "context={context_dir} tests={test_dir}")
        template_path = os.path.join(self.tmp, "my_prompt.md")
        with open(template_path, "w") as template_file:
            template_file.write(template)

        project_dir = os.path.join(self.tmp, "project")
        os.makedirs(project_dir)
        generator = self.make_generator({"prompt_template_path": template_path})
        generator._write_prompt(project_dir, self.scenario, self.jar_path, "left")

        with open(os.path.join(project_dir, "PROMPT.md")) as prompt_file:
            prompt = prompt_file.read()

        self.assertIn(f"project={project_dir}", prompt)
        self.assertIn(f"jar={self.jar_path}", prompt)
        self.assertIn("branch=left", prompt)
        self.assertIn("name=test-project", prompt)
        self.assertNotIn("{project_dir}", prompt)
        self.assertNotIn("{targets_json}", prompt)

    # ------------------------------------------------------------------
    # Result collection
    # ------------------------------------------------------------------
    def test_collect_tests_strips_package_and_copies_flat(self):
        project_dir = os.path.join(self.tmp, "project")
        suite_dir = os.path.join(self.tmp, "suite")
        test_dir = os.path.join(project_dir, "src", "test", "java", "com", "example")
        os.makedirs(test_dir)
        os.makedirs(suite_dir)

        with open(os.path.join(test_dir, "FooTest.java"), "w") as test_file:
            test_file.write(
                "package com.example;\n\n"
                "import org.junit.Test;\n\n"
                "public class FooTest {\n"
                "  @Test public void test0() {}\n"
                "  @Test public void test1() {}\n"
                "}\n")

        generator = self.make_generator()
        collected = generator._collect_tests(project_dir, suite_dir)

        self.assertEqual(1, len(collected))
        dest = os.path.join(suite_dir, "FooTest.java")
        self.assertTrue(os.path.isfile(dest))
        with open(dest) as test_file:
            content = test_file.read()
        self.assertNotIn("package com.example", content)
        self.assertIn("public class FooTest", content)

    def test_collect_tests_dedupes_basename_collisions(self):
        project_dir = os.path.join(self.tmp, "project")
        suite_dir = os.path.join(self.tmp, "suite")
        os.makedirs(suite_dir)

        for package in ("com.a", "com.b"):
            test_dir = os.path.join(project_dir, "src", "test", "java", *package.split("."))
            os.makedirs(test_dir)
            with open(os.path.join(test_dir, "FooTest.java"), "w") as test_file:
                test_file.write(f"package {package};\npublic class FooTest {{}}\n")

        generator = self.make_generator()
        collected = generator._collect_tests(project_dir, suite_dir)

        self.assertEqual(2, len(collected))
        self.assertTrue(os.path.isfile(os.path.join(suite_dir, "FooTest.java")))
        self.assertTrue(os.path.isfile(os.path.join(suite_dir, "FooTest_1.java")))

    def test_collect_tests_raises_when_no_tests_generated(self):
        project_dir = os.path.join(self.tmp, "project")
        os.makedirs(os.path.join(project_dir, "src", "test", "java"))
        suite_dir = os.path.join(self.tmp, "suite")
        os.makedirs(suite_dir)

        generator = self.make_generator()
        with self.assertRaises(ValueError):
            generator._collect_tests(project_dir, suite_dir)

    def test_copy_compiled_classes_default_package_only(self):
        project_dir = os.path.join(self.tmp, "project")
        compiled_dir = os.path.join(project_dir, "target", "test-classes", "com", "example")
        os.makedirs(compiled_dir)
        with open(os.path.join(compiled_dir, "FooTest.class"), "wb") as class_file:
            class_file.write(b"\xca\xfe\xba\xbe")

        suite_dir = os.path.join(self.tmp, "suite")
        classes_dir = os.path.join(suite_dir, "classes")
        os.makedirs(classes_dir)

        generator = self.make_generator()
        generator._copy_compiled_classes(project_dir, suite_dir)

        # Only root-level classes are copied (default package layout).
        self.assertFalse(os.listdir(classes_dir))

        with open(os.path.join(project_dir, "target", "test-classes", "FooTest.class"),
                  "wb") as class_file:
            class_file.write(b"\xca\xfe\xba\xbe")
        generator._copy_compiled_classes(project_dir, suite_dir)
        self.assertTrue(os.path.isfile(os.path.join(classes_dir, "FooTest.class")))

    # ------------------------------------------------------------------
    # opencode invocation
    # ------------------------------------------------------------------
    def test_invoke_opencode_builds_command(self):
        project_dir = os.path.join(self.tmp, "project")
        os.makedirs(project_dir)
        prompt_path = os.path.join(project_dir, "PROMPT.md")
        with open(prompt_path, "w") as prompt_file:
            prompt_file.write("prompt")

        generator = self.make_generator(
            {"model": "provider/model", "agent": "build",
             "timeout_seconds": 123, "use_standalone": True})

        run_calls = []

        def fake_run(command, cwd=None, timeout=None, **kwargs):
            run_calls.append((command, cwd, timeout))
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.subprocess.run",
                        side_effect=fake_run), \
             mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.shutil.which",
                        return_value="/usr/bin/opencode"):
            generator._invoke_opencode(project_dir)

        self.assertEqual(1, len(run_calls))
        command, cwd, timeout = run_calls[0]
        self.assertEqual(
            command,
            ["/usr/bin/opencode", "run", "--auto", "--standalone",
             "--model", "provider/model", "--agent", "build",
             "--file", prompt_path, generator._task_message()])
        self.assertEqual(cwd, project_dir)
        self.assertEqual(timeout, 123)

    def test_invoke_opencode_without_standalone(self):
        project_dir = os.path.join(self.tmp, "project")
        os.makedirs(project_dir)
        with open(os.path.join(project_dir, "PROMPT.md"), "w") as prompt_file:
            prompt_file.write("prompt")

        generator = self.make_generator({"use_standalone": False})
        run_calls = []

        def fake_run(command, cwd=None, timeout=None, **kwargs):
            run_calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.subprocess.run",
                        side_effect=fake_run), \
             mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.shutil.which",
                        return_value="/usr/bin/opencode"):
            generator._invoke_opencode(project_dir)

        self.assertNotIn("--standalone", run_calls[0])
        self.assertIn("--auto", run_calls[0])

    def test_invoke_opencode_raises_when_binary_missing(self):
        project_dir = os.path.join(self.tmp, "project")
        os.makedirs(project_dir)

        generator = self.make_generator()
        with mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.shutil.which",
                        return_value=None):
            with self.assertRaises(FileNotFoundError):
                generator._invoke_opencode(project_dir)

    def test_invoke_opencode_raises_on_failure(self):
        project_dir = os.path.join(self.tmp, "project")
        os.makedirs(project_dir)
        with open(os.path.join(project_dir, "PROMPT.md"), "w") as prompt_file:
            prompt_file.write("prompt")

        generator = self.make_generator()
        with mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.subprocess.run",
                        return_value=subprocess.CompletedProcess(["opencode"], 1, "", "boom")), \
             mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.shutil.which",
                        return_value="/usr/bin/opencode"):
            with self.assertRaises(RuntimeError):
                generator._invoke_opencode(project_dir)

    # ------------------------------------------------------------------
    # Discovery overrides
    # ------------------------------------------------------------------
    def test_get_test_suite_class_paths_only_root(self):
        suite_dir = os.path.join(self.tmp, "suite")
        os.makedirs(os.path.join(suite_dir, "project", "src", "test", "java"))
        for name in ("ATest.java", "BTest.java", "notes.txt"):
            with open(os.path.join(suite_dir, name), "w") as file:
                file.write("")
        with open(os.path.join(suite_dir, "project", "src", "test", "java", "CTest.java"),
                  "w") as file:
            file.write("")

        generator = self.make_generator()
        paths = sorted(generator._get_test_suite_class_paths(suite_dir))
        self.assertEqual(
            [os.path.join(suite_dir, "ATest.java"), os.path.join(suite_dir, "BTest.java")],
            paths)
        self.assertEqual(
            ["ATest", "BTest"], sorted(generator._get_test_suite_class_names(suite_dir)))

    # ------------------------------------------------------------------
    # End to end (mocked opencode)
    # ------------------------------------------------------------------
    def test_execute_tool_end_to_end(self):
        project_root = os.path.join(self.tmp, "smat_opencode")
        suite_dir = os.path.join(self.tmp, "suite")
        os.makedirs(os.path.join(suite_dir, "classes"))

        generator = self.make_generator(
            {"project_root": project_root, "model": "provider/model",
             "agent": "build", "timeout_seconds": 60})

        run_calls = []

        def fake_run(command, cwd=None, timeout=None, **kwargs):
            run_calls.append((command, cwd))
            if command and command[0] == "git":
                return subprocess.CompletedProcess(command, 0, "", "")
            test_dir = os.path.join(cwd, "src", "test", "java")
            os.makedirs(test_dir, exist_ok=True)
            with open(os.path.join(test_dir, "FooTest.java"), "w") as test_file:
                test_file.write(
                    "package com.example;\n"
                    "import org.junit.Test;\n"
                    "public class FooTest {\n"
                    "  @Test public void test0() {}\n"
                    "}\n")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.subprocess.run",
                        side_effect=fake_run), \
             mock.patch("nimrod.test_suite_generation.generators.opencode_test_suite_generator.shutil.which",
                        return_value="/usr/bin/opencode"):
            generator._execute_tool_for_tests_generation(
                self.jar_path, suite_dir, self.scenario, use_determinism=False)

        # Test class was collected at the suite root, package declaration stripped.
        self.assertTrue(os.path.isfile(os.path.join(suite_dir, "FooTest.java")))
        with open(os.path.join(suite_dir, "FooTest.java")) as test_file:
            self.assertNotIn("package", test_file.read())

        # Scaffold archived next to the suite; temp working dir cleaned up.
        self.assertTrue(os.path.isdir(os.path.join(suite_dir, "project")))
        scaffolds = [entry for entry in os.listdir(project_root)
                     if os.path.isdir(os.path.join(project_root, entry))]
        self.assertEqual([], scaffolds)

        # opencode was invoked with the right flags inside the scaffold.
        opencode_calls = [call for call in run_calls if call[0][:2] == ["/usr/bin/opencode", "run"]]
        self.assertEqual(1, len(opencode_calls))
        command, cwd = opencode_calls[0]
        self.assertIn("--standalone", command)
        self.assertIn("--auto", command)
        model_index = command.index("--model")
        self.assertEqual(command[model_index + 1], "provider/model")
        self.assertTrue(cwd.endswith(os.path.join("project")))
