You are generating a JUnit 4 test suite for a Java library in the context of
SMAT, a tool for detecting semantic merge conflicts via behavioral change
detection.

## Environment
- Working directory (this project): {project_dir}
- Scenario jar under test: {input_jar} (branch: {branch})
- Project under analysis: {project_name}
- Jar type: {jar_type}
- Target classes/methods: {targets_json}
- Read-only context (sources per branch, scenario metadata): {context_dir}
- Test output directory: {test_dir}

## Task
Write JUnit 4 test classes under `src/test/java` that exercise the target
classes and methods listed in `context/targets.json`. Study the source files in
`context/` and inspect the classes in `libs/scenario.jar` (e.g. with `javap`)
to understand their observable behavior.

## Hard requirements
- Tests must be in the default package (no `package` declaration).
- Use JUnit 4 only (`org.junit.Test`, `org.junit.Assert`).
- Name test methods `test0`, `test1`, `test2`, ... (unique within each class).
- Compile and run the tests with `mvn test`; iterate until everything
  compiles and all tests pass.

## Note
The final test suite will be executed by SMAT against the base/left/right/merge
versions of the jar to detect semantic conflicts. Tests should therefore
capture the observable behavior of the target methods as assertions.
