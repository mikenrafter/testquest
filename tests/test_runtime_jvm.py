"""Real JVM boundaries for the optional Gradle switch, using cached JUnit 5.11.4."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from test_runtime_faults import edit
from tq_rules import runtime_faults


@unittest.skipUnless(os.environ.get("TQ_RUNTIME_GRADLE"), "set TQ_RUNTIME_GRADLE=1 with Gradle and JUnit cached")
class SwitchPropagation(TqCase):
    def setUp(self):
        super().setUp()
        self.write("settings.gradle", "rootProject.name = 'propagation'")
        self.write("build.gradle", """
            plugins { id 'java' }
            repositories { mavenCentral() }
            dependencies {
                testImplementation platform("org.junit:junit-bom:5.11.4")
                testImplementation "org.junit.jupiter:junit-jupiter"
            }
            test { useJUnitPlatform() }
        """)
        product = self.write("src/main/java/example/V.java", """
            package example;
            public class V {
                static int value() { return 3; }
                public static void main(String[] args) { System.out.print(value()); }
            }
        """)
        self.variant = edit(str(product.relative_to(self.repo)), product.read_text(), "3", "4")
        self.path = Path("src/test/java/example/VTest.java")
        self.write(str(self.path), """
            package example;
            import org.junit.jupiter.api.*;
            import static org.junit.jupiter.api.Assertions.assertEquals;
            class VTest {
                private final java.util.Properties saved = System.getProperties();
                @AfterEach void restore() { System.setProperties(saved); }
                @BeforeEach void setup(TestInfo test) {
                    if (test.getTestMethod().get().getName().equals("clear")) {
                        System.setProperties(new java.util.Properties());
                    }
                }
                @Test void clear() {
                    assertEquals(4, V.value());
                }
                @Test void child() throws Exception {
                    String classes = V.class.getProtectionDomain().getCodeSource().getLocation().toURI().getPath();
                    Process process = new ProcessBuilder(System.getProperty("java.home") + "/bin/java",
                        "-cp", classes, "example.V").start();
                    String result = new String(process.getInputStream().readAllBytes());
                    assertEquals(0, process.waitFor());
                    assertEquals("4", result);
                }
            }
        """)

    def check_switch(self, method):
        selector = "example.VTest." + method
        batch = runtime_faults.Batch(self.repo, self.scratch,
                                     "gradle --offline --max-workers=1 :test --tests {test}",
                                     self.path, selector, os.environ.copy(), None)
        batch.candidates[self.variant["id"]] = self.variant
        batch.prepare()
        self.assertFalse(batch.refused)
        result = batch.run(self.path, selector, self.variant["id"])
        self.assertEqual(result.outcome, "pass", result.detail[:350])

    def test_switch_reaches_child_jvm(self):
        self.check_switch("child")

    def test_switch_survives_property_reset_in_setup(self):
        self.check_switch("clear")


@unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "requires a JDK")
class ClassIdentity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        root = Path(scratch.name)
        source = """
            class V {
                static Object value() {
                    int n = 3;
                    return new Object() {};
                }
                static Object later() { return new Object() {}; }
                public static void main(String[] args) {
                    System.out.println(value().getClass().getName());
                    System.out.println(later().getClass().getName());
                }
            }
        """
        candidates = [edit("V.java", source, "3", number) for number in ("4", "5")]
        guarded, _, _ = runtime_faults.guard(source, candidates, root)

        def names(directory, code):
            directory.mkdir()
            (directory / "V.java").write_text(code)
            subprocess.run(["javac", "V.java"], cwd=directory, check=True)
            return subprocess.check_output(["java", "-cp", ".", "V"], cwd=directory, text=True).splitlines()

        cls.serial = names(root / "serial", source)
        cls.control = names(root / "control", guarded)

    def test_fault_off_class_name_matches_original(self):
        self.assertEqual(self.serial[0], "V$1")
        self.assertEqual(self.control[0], self.serial[0])

    def test_other_method_keeps_anonymous_class_name(self):
        self.assertEqual(self.serial[1], "V$2")
        self.assertEqual(self.control[1], self.serial[1])
