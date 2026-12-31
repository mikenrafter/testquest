"""Exercise JVM discovery, gating and source notes through the optional CLI."""
import importlib.util
import json
import sys
import unittest

from test_tq import FIXTURES, TqCase


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
class AstGrepJvm(TqCase):
    def fixture(self, language, name):
        return self.copy(FIXTURES / language / name)

    def findings(self, *paths):
        return json.loads(self.tq("lint", "--engine", "ast-grep", "--json", *paths, code=(0, 1)))["findings"]

    def locations(self, *paths):
        return [(row["line"], row["rule"]) for row in self.findings(*paths)]

    def test_kotlin_discovery_and_evidence(self):
        # why: mixed specification files are unsupported, while annotated functions retain their checks.
        # catches: counting a deferred lambda or an uncalled assertion helper as evidence
        path = self.fixture("kotlin", "Spec.kt")
        self.assertEqual(self.locations(path.name), [(1, "parse-error")])
        source = path.read_text()
        before, specification = source.split("class Spec", 1)
        removed, annotated = specification.split("class Annotated", 1)
        before = before.replace("import io.kotest.core.spec.style.FunSpec", "")
        path.write_text(before + "\n" * removed.count("\n") + "class Annotated" + annotated)
        self.assertEqual(self.locations(path.name), [
            (21, "no-assert"), (24, "self-compare"), (25, "const-truth"), (26, "self-compare"),
            (28, "skip-no-reason"),
            (32, "guarded-assert"), (33, "no-assert"), (36, "no-assert"),
        ])

    def test_java_methods_and_frameworks(self):
        # WHY: JUnit 4's leading message shifts its equality and boolean operands.
        # catches: accepting a disabled test or ignoring the assertion after a message
        path = self.fixture("java", "Instrumented.java")
        self.assertEqual(self.locations(path.name), [
            (8, "no-assert"), (9, "skip-no-reason"), (12, "self-compare"), (13, "const-truth"),
            (14, "self-compare"), (15, "self-compare"), (19, "guarded-assert"), (26, "no-assert"),
            (30, "skip-no-reason"),
        ])

    def test_jqwik_properties_and_examples(self):
        # why: both jqwik entry points run on the JUnit Platform, providers only supply data.
        # catches: missing imported, aliased or qualified tests and counting generators as tests
        self.write("Numbers.kt", """
            import net.jqwik.api.ForAll
            import net.jqwik.api.Property as Check
            import net.jqwik.api.Provide
            class Numbers {
                @Provide fun numbers() = arbitrary()
                @Check(tries = 10) fun positive(@ForAll("numbers") n: Int) {
                    if (n > 0) assertTrue(valid(n))
                }
                @net.jqwik.api.Example fun empty() {}
                @net.jqwik.api.Disabled @Check fun later() {}
            }
        """)
        self.write("Values.java", """
            import net.jqwik.api.*;
            class Values {
                @Provide Arbitrary<Integer> numbers() { return Arbitraries.integers(); }
                @Property void positive(@ForAll("numbers") int n) {
                    if (n > 0) assertTrue(valid(n));
                }
                @Example void empty() {}
                @Disabled @net.jqwik.api.Property void later() {}
            }
        """)
        for path, start in (("Numbers.kt", 6), ("Values.java", 4)):
            with self.subTest(path=path):
                self.assertEqual(self.locations(path), [(start, "guarded-assert"),
                                                       (start + 3, "no-assert"),
                                                       (start + 4, "skip-no-reason")])
                rows = json.loads(self.tq("witness", "--json", path, code=(1,)))
                self.assertEqual([(row["line"], row["rule"]) for row in rows], [(start, "missing-witness")])

    def test_property_and_example_need_jqwik_resolution(self):
        # why: Property and Example can belong to unrelated libraries.
        # catches: short-name matches even in files importing other jqwik annotations
        self.write("Other.kt", """
            import net.jqwik.api.ForAll
            import org.junit.Test
            class Other {
                @Property fun helper() {}
                @Example fun sample() {}
                @Test fun control() {}
            }
        """)
        self.write("Other.java", """
            import net.jqwik.api.*;
            import other.Property;
            class Other {
                @Property void helper() {}
                @other.Example void sample() {}
            }
        """)
        self.assertEqual(self.locations("Other.kt"), [(6, "no-assert")])
        self.assertEqual(self.locations("Other.java"), [])

    def test_java_fluent_and_loop_boundaries(self):
        # WHY: a fluent transformation is only setup, while a one-entry loop runs its check.
        # catches: treating builder options as checks or ignoring the first Java iteration
        path = self.fixture("java", "ControlFlow.java")
        self.assertEqual(self.locations(path.name), [(8, "no-assert"), (17, "guarded-assert"), (35, "const-truth")])

    def test_kotest_styles_are_explicitly_unsupported(self):
        # why: the file mixes several unsupported specification styles.
        # catches: partial inventory silently certifying a specification file
        path = self.fixture("kotlin", "Styles.kt")
        rows = self.findings(path.name)
        self.assertEqual([row["rule"] for row in rows], ["parse-error"])
        self.assertIn("Kotest specification styles are not supported yet: Styles.kt", rows[0]["message"])

    def test_mockk_requires_an_unconditional_control_on_the_same_recorder(self):
        # WHY: neither a different recorder nor a bypassable check witnesses a negative observation.
        # catches: treating a shadowed binding or a conditional positive check as a control
        path = self.fixture("kotlin", "Recorders.kt")
        self.assertEqual(self.locations(path.name), [(line, "absence-no-control")
                                                     for line in (5, 14, 22, 25, 30)])

    def test_mockito_verification_modes(self):
        # WHY: never and times(0) make absence claims that need a positive verification.
        # catches: counting an unrelated Mockito interaction as a same-recorder control
        path = self.fixture("java", "Recorders.java")
        self.assertEqual(self.locations(path.name), [(4, "absence-no-control"), (12, "absence-no-control")])

    def test_notes_and_kotlin_script_scan(self):
        # WHY: Kotlin line and doc comments must reach lint, witness and catches.
        # catches: including Kotlin scripts in lint while dropping them or their notes from witness and catches
        self.fixture("kotlin", "Notes.kts")
        self.assertEqual(self.locations("."), [(12, "guarded-assert"), (17, "guarded-assert")])
        witness = json.loads(self.tq("witness", "--engine", "ast-grep", "--json", ".", code=(1,)))
        self.assertEqual([(row["line"], row["rule"]) for row in witness], [(17, "missing-witness")])
        self.git("init", "-q")
        self.commit("notes")
        catches = json.loads(self.tq("catches", "--engine", "ast-grep", "--repo", self.repo,
                                    "--cmd", f"{sys.executable} -V", "--json"))
        self.assertEqual([(row["test"], row["description"]) for row in catches],
                         [("withNotes", "the wrong error type")])

    def test_history_uses_qualified_methods_when_a_check_is_deleted(self):
        # WHY: Java permits identical short test names in distinct nested classes.
        # catches: using the short name or missing Java deletions when selecting changed tests
        self.git("init", "-q")
        source = """class Suite {
          class First {
            @Test void shared() {
              work();
              assertTrue(ready());
            }
          }
          class Second {
            @Test void shared() { work(); }
          }
        }
        """
        path = self.write("Suite.java", source)
        self.commit("baseline")
        path.write_text(source.replace("      assertTrue(ready());\n", ""))
        self.assertEqual(self.locations("--since", "HEAD"), [(3, "no-assert")])

    def test_wrappers_follow_invoked_callback_bindings(self):
        # WHY: PersonaRotationLockTest.kt:182 and PersonaSeedLoggingTest.kt:32 run checks through a wrapper.
        # catches: counting an unresolved or retained lambda, or missing an invoked lambda across files
        wrappers = self.fixture("jvm", "Wrappers.kt")
        self.fixture("jvm", "Round2Support.kt")
        self.assertEqual(self.locations(wrappers.name), [(26, "no-assert")])

    def test_fixed_inputs_execute_the_loop_body(self):
        # WHY: ActionTypeLabelTest.kt:44, MarkovQueryGeneratorSafetyTest.kt:100,
        # PersonaNamesTest.kt:38 and CircadianRateModulatorTest.kt:69 iterate over fixed fixtures.
        # SelfReportLayerTest.kt:25 can still pass when its product loop is empty.
        # catches: treating fixed inputs and a potentially empty result as interchangeable
        path = self.fixture("jvm", "FixedInputs.kt")
        rows = self.findings(path.name)
        self.assertEqual([(row["line"], row["rule"]) for row in rows], [(18, "guarded-assert")])
        self.assertIn("`weights().values`", rows[0]["message"])

    def test_failure_helpers_and_polls_check_completion(self):
        # WHY: ConnectionFlowTest.kt:243, RoundLimitTest.kt:66 and PersonaSeedParserTest.kt:120
        # check after failure handling. OnboardingScreenTest.kt:134, CustomPoolRepositoryTest.kt:103
        # and TargetingViewModelSeedLedgerTest.kt:60 fail when their condition fails to arrive.
        # catches: letting a try/catch bypass later checks, or overlooking a poll that fails on timeout
        path = self.fixture("jvm", "Completion.kt")
        self.assertEqual(self.locations(path.name), [
            (36, "real-time"),
        ])

    def test_kotlin_sibling_controls_match_actual_recorders(self):
        # WHY: BridgeSupervisionTest.kt:111, PoisonEngineLoopTest.kt:940 and PersonaEgressToggleTest.kt:131
        # have positive siblings. CustomPoolRepositoryTest.kt:76 and TrackerHostsTest.kt:83 check results.
        # catches: ignoring a same-recorder sibling, accepting a different field, or treating a result as a recorder
        path = self.fixture("jvm", "RecorderControls.kt")
        self.assertEqual(self.locations(path.name), [(18, "absence-no-control"), (28, "absence-no-control")])

    def test_java_sibling_verification_matches_the_mock(self):
        # WHY: PlaybackManagerMediaSessionTrimTest.java:82 has a positive verification on the same mock.
        # catches: treating any positive verification as evidence for every mock in the class
        path = self.fixture("jvm", "RecorderControlsJava.java")
        self.assertEqual(self.locations(path.name), [(7, "absence-no-control")])

    def test_expression_body_stops_before_next_registration(self):
        # WHY: Changing the registration after TrackerBlockMonitorTest.kt:222 must select only its own test.
        # catches: selecting a preceding expression-bodied test when changing only its sibling
        path = self.fixture("jvm", "Spans.kt")
        self.git("init", "-q")
        self.commit("baseline")
        path.write_text(path.read_text().replace("        work()", "        moreWork()"))
        self.assertEqual(self.locations("--since", "HEAD"), [(11, "no-assert")])

    def test_object_delegation_does_not_swallow_a_test(self):
        # WHY: LocationResetPathsTest.kt:138 has a delegate before try/use and another test.
        # catches: treating the object's class body as a trailing callback to the delegate
        path = self.fixture("jvm", "DelegatedSpans.kt")
        self.assertEqual(self.locations(path.name), [(16, "no-assert")])

    def test_controls_share_the_resolved_support_field_across_files(self):
        # WHY: PersonaEgressToggleTest.kt:131 uses a rig whose payload recorder is checked elsewhere.
        # catches: requiring identical local receiver names or using a control for a different rig field
        paths = [self.copy(FIXTURES / "jvm" / name, f"src/test/kotlin/example/{name}")
                 for name in ("RigSibling.kt", "RigSupport.kt")]
        self.assertEqual(self.locations(*paths), [(8, "absence-no-control")])

    def test_typed_mock_and_capture_controls(self):
        # WHY: ConsentedUsageObserverTest.kt:61 proves delegate.start in a sibling,
        # and LocationOutputContainmentTest.kt:131 observes a capture on the same mock.
        # catches: requiring local binding identity or accepting a positive on an unrelated mock type
        path = self.write("Controls.kt", """
            import org.junit.Assert.assertTrue
            class Controls {
                @Test fun active() {
                    val observer = mockk<Observer>()
                    verify(exactly = 1) { observer.start() }
                    val manager = mockk<Manager>()
                    val captured = mutableListOf<Fix>()
                    every { manager.publish(capture(captured)) } just Runs
                    exercise(manager)
                    assertTrue("recorded a fix", captured.isNotEmpty())
                }

                @Test fun inactive() {
                    val renamed = mockk<Observer>()
                    val manager = mockk<Manager>()
                    val unrelated = mockk<OtherObserver>()
                    verify(exactly = 0) { renamed.start() }
                    verify(exactly = 0) { manager.publish("gps") }
                    verify(exactly = 0) { unrelated.start() }
                }
            }
        """)
        self.assertEqual(self.locations(path.name), [(19, "absence-no-control")])

    def test_spy_activity_and_on_off_twins_are_controls(self):
        # WHY: ConnoisseurBatchEncodeTest.java:158 witnesses actual activity on the
        # spy; PersonaCharacterTest.kt:160 explicitly checks the on and off results.
        # catches: requiring the exact field on a recording spy or missing a conjunction's positive check
        java = self.write("EncoderTest.java", """
            class EncoderTest {
                static class SpyEncoder implements FrameEncoder {
                    final List<Integer> batchCalls = new ArrayList<>();
                    final List<Integer> oldCalls = new ArrayList<>();
                    void batch(int n) { batchCalls.add(n); }
                    void perFrame(int n) { oldCalls.add(n); }
                }

                @Test void noOldCalls() {
                    SpyEncoder spy = new SpyEncoder();
                    SpyEncoder other = new SpyEncoder();
                    run(spy);
                    assertThat(spy.batchCalls).hasSize(3);
                    assertThat(spy.oldCalls).isEmpty();
                    assertThat(other.oldCalls).isEmpty();
                }
            }
        """)
        kotlin = self.write("CharacterTest.kt", """
            class CharacterTest {
                @Test fun off() {
                    val on = Behavior.view(persona, true)!!
                    val off = Behavior.view(persona, false)!!
                    val different = Behavior.view(otherPersona, false)!!
                    assertTrue(on.flavour.isNotEmpty() && on.visible)
                    assertTrue(off.flavour.isEmpty())
                    assertTrue(different.flavour.isEmpty())
                }
            }
        """)
        self.assertEqual([(row["path"], row["line"], row["rule"]) for row in self.findings(java.name, kotlin.name)],
                         [(kotlin.name, 8, "absence-no-control"), (java.name, 15, "absence-no-control")])

    def test_single_file_lint_finds_support_control_in_another_package(self):
        # WHY: PersonaEgressConnectorTest witnesses the rig's lookup recorder.
        # catches: looking only in the selected files or in the requesting test's package
        base = "src/test/kotlin/example"
        self.write(f"{base}/support/Rig.kt", """
            package example.support
            class Rig { val lookups = mutableListOf<String>() }
        """)
        negative = self.write(f"{base}/road/RoadTest.kt", """
            package example.road
            import example.support.Rig
            class RoadTest {
                @Test fun offline() {
                    val rig = Rig()
                    assertTrue(rig.lookups.isEmpty())
                }
            }
        """)
        self.write(f"{base}/dns/ConnectorTest.kt", """
            package example.dns
            import example.support.Rig
            class ConnectorTest {
                @Test fun online() {
                    val differentName = Rig()
                    connect(differentName)
                    assertEquals(listOf("target.invalid"), differentName.lookups)
                }
            }
        """)
        self.assertEqual(self.locations(negative.relative_to(self.repo)), [])

    def test_literal_false_precondition_requires_wiring(self):
        # WHY: PoisonEngineFailClosedTest.kt:118 passes a profile with two flags off,
        # but a true isEnabled override makes those collaborators eligible for dispatch.
        # catches: treating the false flag as decisive even when the tested mock ignores it
        path = self.write("DispatchTest.kt", """
            class DispatchTest {
                private val profile = Profile(cookieEnabled = false, signalEnabled = false)
                @Test fun actionsStop() {
                    val cookie = mockk<CookieModule> {
                        every { isEnabled() } returns profile.cookieEnabled
                    }
                    val signal = mockk<SignalModule> {
                        every { isEnabled() } returns true
                    }
                    dispatch(cookie, signal)
                    coVerify(exactly = 0) { cookie.onAction() }
                    coVerify(exactly = 0) { signal.onAction() }
                }
            }
        """)
        rows = self.findings(path.name)
        self.assertEqual([(row["line"], row["rule"]) for row in rows],
                         [(11, "absence-no-control"), (12, "absence-no-control")])
        self.assertIn("fixture disables the collaborator", rows[0]["message"])
        self.assertIn("can report a result", rows[1]["message"])

    def test_try_fail_only_catches_the_expected_exception(self):
        # WHY: AndroidImportJournalTest.kt:57 rejects every malformed input; a catch
        # that also catches the assertion's failure would make acceptance pass.
        # catches: counting a swallowed AssertionError as a successful expected-failure check
        path = self.write("JournalTest.kt", """
            class JournalTest {
                @Test fun wrongType() {
                    for (record in listOf("duplicate", "truncated")) {
                        try { read(record); fail("accepted") }
                        catch (_: JournalUnreadableException) {}
                    }
                }
                @Test fun catchesAssertion() {
                    try { read("truncated"); fail("accepted") }
                    catch (_: Throwable) {}
                }
            }
        """)
        self.assertEqual(self.locations(path.name), [(8, "guarded-assert"), (9, "swallowed-assertion")])

    def test_sibling_size_contract_and_fixed_kotlin_inputs(self):
        # WHY: FakeRouteGeneratorTest.kt:55 checks a range derived from a sized result;
        # QueryBlocklistAnyLocaleTest.kt:47 iterates an enum and a fixed map's values.
        # catches: ignoring witnessed cardinality, or granting it to an unrelated filtered result
        path = self.write("RouteTest.kt", """
            class RouteTest {
                @Test fun length() {
                    val route = generator.generateRoute(city, count = 10)
                    assertEquals(10, route.size)
                }
                @Test fun order() {
                    val route = generator.generateRoute(city, count = 10)
                    for (index in 1 until route.size) assertTrue(route[index] > route[index - 1])
                }
                @Test fun fixedRange() {
                    val fixture = Fixture()
                    (0..23).forEach { assertTrue(valid(fixture, it)) }
                }
                @Test fun fixedCollections() {
                    repeat(2) { assertTrue(valid(it)) }
                    val samples = mapOf(Locale.EN to "en", Locale.RU to "ru")
                    for (locale in Locale.entries) {
                        samples.values.forEach { assertTrue(valid(locale, it)) }
                    }
                }
                @Test fun possiblyEmpty() {
                    val route = generator.generateRoute(city, count = 10)
                    route.mapNotNull { runCatching { parse(it) }.getOrNull() }
                        .forEach { assertTrue(valid(it)) }
                }
            }
            enum class Locale { EN, RU }
        """)
        rows = self.findings(path.name)
        self.assertEqual([(row["line"], row["rule"]) for row in rows], [(21, "guarded-assert")])
        self.assertIn("filter", rows[0]["message"])

    def test_literal_java_fixtures_reach_the_check_past_continue(self):
        # WHY: two tests in a private Java store suite each have a literal
        # fixture item that reaches the assertion regardless of product behavior.
        # catches: accepting a product-controlled filter or requiring all fixtures to reach the assertion
        path = self.write("StoreTest.java", """
            class StoreTest {
                enum Encoding { PCM, OPUS }
                record Item(Encoding encoding) {}

                static List<Item> mix() {
                    List<Item> items = new ArrayList<>();
                    items.add(new Item(Encoding.OPUS));
                    items.add(new Item(Encoding.PCM));
                    return items;
                }
                @Test void raw() {
                    for (Item item : mix()) {
                        boolean clean = item.encoding() == Encoding.OPUS && isFramed(item);
                        if (clean) continue;
                        assertTrue(matches(item));
                    }
                }
                @Test void opus() {
                    for (Item item : mix()) {
                        if (item.encoding() != Encoding.OPUS) continue;
                        assertTrue(matches(item));
                    }
                }
                @Test void productFiltered() {
                    for (Item item : mix()) {
                        if (!isFramed(item)) continue;
                        assertTrue(matches(item));
                    }
                }
            }
        """)
        self.assertEqual(self.locations(path.name), [(24, "guarded-assert")])

    def test_callback_control_follows_the_constructor_argument(self):
        # WHY: ModuleSilentFailureTest.kt:150 observes the same outcome sink in
        # sibling tests. A collector wired to another argument has a separate path.
        # catches: keying callback evidence by local variable name or by constructor alone
        path = self.write("SinkTest.kt", """
            class SinkTest {
                @Test fun online() {
                    val observed = mutableListOf<String>()
                    Service(onEvent = { event -> observed += event }, onError = {}).run()
                    assertEquals(listOf("event"), observed)
                }
                @Test fun offline() {
                    val renamed = mutableListOf<String>()
                    val errors = mutableListOf<String>()
                    Service(onEvent = { renamed += it }, onError = { errors += it }).run()
                    assertTrue(renamed.isEmpty())
                    assertTrue(errors.isEmpty())
                }
            }
        """)
        self.assertEqual(self.locations(path.name), [(12, "absence-no-control")])

    def test_checked_capture_slot_witnesses_invocation(self):
        # WHY: FacebookDyiImporterTest.kt:134 is backed by a sibling test that
        # reads the DAO's captured row. Installing an unused stub supplies no control.
        # catches: requiring a collection size check, or accepting an unread capture
        path = self.write("ImporterTest.kt", """
            class ImporterTest {
                private val dao = mockk<Dao>()
                private val unrelated = mockk<Dao>()
                @Test fun validImport() {
                    val saved = slot<Row>()
                    val unused = slot<Row>()
                    coEvery { dao.save(capture(saved)) } returns Unit
                    coEvery { unrelated.save(capture(unused)) } returns Unit
                    importRows()
                    assertEquals("campaign", saved.captured.name)
                }
                @Test fun invalidImport() {
                    importRows()
                    coVerify(exactly = 0) { dao.save(any()) }
                    coVerify(exactly = 0) { unrelated.save(any()) }
                }
            }
        """)
        self.assertEqual(self.locations(path.name), [(15, "absence-no-control")])

    def test_java_mocks_keep_factory_and_type_controls(self):
        # WHY: TrackMediatorTest.java:240 shares the provider factory and
        # PlaybackManagerMediaSessionTrimTest.java:82 has a sibling MediaSession mock.
        # catches: requiring one Java mock binding in cases that deliberately build several
        path = self.write("SessionsTest.java", """
            class SessionsTest {
                private Session session(boolean armed) {
                    Session session = mock(Session.class);
                    when(session.isArmed()).thenReturn(armed);
                    return session;
                }

                @Test void activeOnly() {
                    Session active = session(true);
                    Session inactive = session(true);
                    Session different = session(false);
                    dispatch(active, inactive, different);
                    verify(active, times(1)).release();
                    verify(inactive, never()).release();
                    verify(different, never()).release();
                }

                @Test void playback() {
                    Player player = mock(Player.class);
                    play(player);
                    verify(player).start();
                }

                @Test void idle() {
                    Player player = mock(Player.class);
                    Session session = mock(Session.class);
                    idle(player, session);
                    verifyNoInteractions(player);
                    verifyNoInteractions(session);
                }
            }
        """)
        self.assertEqual(self.locations(path.name), [(15, "absence-no-control"), (29, "absence-no-control")])

    def test_empty_kotest_completion_bodies_do_not_crash(self):
        # why: empty trailing lambdas have no statements node.
        # catches: dereferencing a missing body while checking completion claims
        for style, registration in (
                ("FunSpec", 'test("does not throw") { }'),
                ("StringSpec", '"should not throw" { }')):
            with self.subTest(style=style):
                self.write("Empty.kt", f"import io.kotest.core.spec.style.{style}\n"
                           f"class A : {style}({{ {registration} }})\n")
                data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
                self.assertEqual([row["rule"] for row in data["findings"]], ["parse-error"])

    def test_unreadable_test_source_sets_never_become_production_advisories(self):
        # why: checkout ancestors and outer source sets do not classify nested tests.
        # catches: silently passing unreadable tests below src/domain or src/main
        self.git("init", "-q")
        bad = "class A { @org.junit.Test fun b( { } }\n"
        for source_set in ("main", "commonMain"):
            self.write(f"src/{source_set}/nested/build.gradle.kts", "")
            production = self.write(f"src/{source_set}/nested/Production.kt", "fun broken( { }\n")
            for target in (production, production.parent):
                data = json.loads(self.tq("lint", target, "--json", code=(0,)))
                self.assertEqual(data["findings"][0]["level"], "advisory")
        for relative in ("src/domain/kotlin/T.kt", "src/Main/kotlin/T.kt",
                         "src/domain/src/test/kotlin/T.kt",
                         "src/main/app/src/androidTest/T.kt",
                         "src/domain/app/src/androidTest/T.kt",
                         "app/src/testDomain/kotlin/T.kt"):
            with self.subTest(path=relative):
                path = self.write(relative, bad)
                data = json.loads(self.tq("lint", path, "--json", code=(1,)))
                self.assertEqual([(r["rule"], r.get("level", "error"))
                                  for r in data["findings"]], [("parse-error", "error")])
                path.unlink()
        self.repo = self.scratch / "src/main/repo"
        self.repo.mkdir(parents=True)
        path = self.write("app/src/test/kotlin/T.kt", bad)
        for target in (path, "."):
            with self.subTest(target=target):
                data = json.loads(self.tq("lint", target, "--json", code=(1,)))
                self.assertEqual(data["findings"][0].get("level", "error"), "error")

    def test_catches_keeps_noted_unreadable_production_source(self):
        # why: an advisory file can still carry a replay dependency.
        # catches: dropping catches notes from malformed production source
        self.git("init", "-q")
        self.write("src/main/kotlin/T.kt",
                   "// catches: lost behavior\nfun broken( { }\n")
        self.commit("broken source")
        rows = json.loads(self.tq("catches", "--json", code=(3,)))
        self.assertEqual([(r["status"], r["test"]) for r in rows],
                         [("inconclusive", "<unknown>")])

    def test_computed_kotest_registrations_are_inconclusive(self):
        # why: a supported sibling cannot account for dynamically named test bodies.
        # catches: silently accepting calls through values, properties and call results
        sibling = '// why: z\n// catches: y\n"noted" { f() shouldBe 37 }\n'
        cases = [
            ("StringSpec", 'listOf("a","b").forEach { n -> n { } }'),
            ("StringSpec", 'for (c in cases) { c.name { } }'),
            ("StringSpec", 'for (c in cases) { c.name.config(invocations = 2) { } }'),
            ("StringSpec", 'for (c in cases) { c.test { } }'),
            ("StringSpec", 'factory().name.config(invocations = 2) { }'),
            ("StringSpec", 'mapOf("a" to 1).forEach { (k, v) -> k { } }'),
            ("FreeSpec", 'cases.forEach { c -> c.name - { "x" { } } }'),
            ("FreeSpec", 'cases.forEach { c -> c.name { } }'),
            ("FreeSpec", 'listOf("a").forEach { n -> n - { "x" { } } }'),
            ("WordSpec", '"s" should { listOf("a").forEach { n -> n { } } }'),
            ("StringSpec", 'val t = make(); t { }'),
            ("StringSpec", 'title().config(invocations = 2) { }'),
            ("StringSpec", 'listOf("a").forEach { n -> n.config(invocations = 2) { } }'),
            ("StringSpec", 'title() { }'),
            ("StringSpec", '("x %d".format(3)) { }'),
        ]
        for style, expression in cases:
            with self.subTest(style=style, expression=expression):
                self.write("Computed.kt", f"import io.kotest.core.spec.style.{style}\n"
                           "import io.kotest.matchers.shouldBe\n"
                           f"class A : {style}({{\n{sibling}{expression}\n}})\n")
                data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
                self.assertEqual([r["rule"] for r in data["findings"]], ["parse-error"])

    def test_typealiased_test_annotations_keep_test_verdicts(self):
        # why: typealiases name the same annotation as an imported test annotation.
        # catches: silently omitting tests annotated with chained aliases
        for target in ("org.junit.Test", "Test"):
            with self.subTest(target=target):
                self.write("Alias.kt", "import org.junit.Test\n"
                           f"typealias T = {target}\ntypealias U = T\n"
                           "class B { @U fun b() { } }\n")
                data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
                self.assertEqual([r["rule"] for r in data["findings"]], ["no-assert"])

    def test_kotest_specifications_are_named_inconclusive(self):
        # why: specification imports and repository ancestry identify unsupported files.
        # catches: quietly accepting indirect specs or rejecting reusable registration helpers
        cases = json.loads((FIXTURES / "kotlin" / "specification_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for case in cases:
            with self.subTest(case=case["name"]):
                for path in self.repo.rglob("*.kt"):
                    path.unlink()
                for index, files in enumerate(case["commits"]):
                    for path, source in files.items():
                        if source is not None:
                            self.write(path, source)
                        elif (self.repo / path).exists():
                            (self.repo / path).unlink()
                    named = case["gating_files"][index]
                    generic = case.get("generic_gating_files", [[] for _ in case["commits"]])[index]
                    expected = sorted(named + generic)
                    data = json.loads(self.tq("lint", ".", "--json", code=(1,) if expected else (0,)))
                    rows = data["findings"]
                    self.assertEqual(sorted(row["path"] for row in rows), expected)
                    for row in rows:
                        self.assertEqual(row["rule"], "parse-error")
                        if row["path"] in generic:
                            self.assertIn("test declaration 'test' could not be inventoried", row["message"])
                        else:
                            self.assertIn("Kotest specification styles are not supported yet:", row["message"])

    def test_kotest_file_gates_history_and_catches(self):
        # why: a noted unsupported file still needs a named replay row and a closed history gate.
        # catches: losing inconclusive files when no tests were inventoried
        self.git("init", "-q")
        self.write("README", "Test project\n")
        self.commit("Before adding a specification")
        self.write("Spec.kt", "import io.kotest.core.spec.style.FunSpec\n"
                   "class A : FunSpec({\n// why: completion\n// catches: dropped output\n"
                   "test(\"works\") { }\n})\n")
        self.commit("Add a specification\n\nTest-Phase: red")
        data = json.loads(self.tq("lint", "--since", "HEAD^", "--json", code=(1,)))
        self.assertEqual(len(data["findings"]), 1)
        self.assertIn("Kotest specification styles are not supported yet: Spec.kt",
                      data["findings"][0]["message"])
        rows = json.loads(self.tq("catches", "--json", code=(3,)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "inconclusive")
        self.assertIn("Kotest specification styles are not supported yet: Spec.kt", rows[0]["detail"])

    def test_kotest_matchers_keep_annotated_tests_supported(self):
        # why: matcher assertions work independently of specification registration.
        # catches: rejecting JUnit and kotlin.test files just because they use Kotest assertions
        cases = [("org.junit.Test", "", ""), ("kotlin.test.Test", "", ""),
                 ("org.junit.Test", " : Runnable", ""),
                 ("org.junit.Test", "", "val r = object : ExternalBase() {}; ")]
        for annotation, inheritance, setup in cases:
            with self.subTest(annotation=annotation, inheritance=inheritance, setup=setup):
                self.write("Matchers.kt", f"import {annotation}\n"
                           "import io.kotest.matchers.shouldBe\n"
                           f"class A{inheritance} {{ @Test fun value() {{ {setup}f() shouldBe 37 }}\n"
                           "@Test fun empty() { } }\n")
                data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
                self.assertEqual([row["rule"] for row in data["findings"]], ["no-assert"])

    def test_kotest_support_files_follow_the_file_boundary(self):
        # why: specification helpers gate while configuration-only files keep their verdicts.
        # catches: rejecting files just because they mention a Kotest type
        self.git("init", "-q")
        self.write("README", "Test project\n")
        self.commit("Before support files")
        cases = json.loads((FIXTURES / "kotlin" / "specification_support_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for case in cases:
            with self.subTest(case=case["name"]):
                for path in self.repo.rglob("*.kt"):
                    path.unlink()
                self.write(case["path"], case["source"])
                base = self.git("rev-parse", "HEAD").strip()
                self.commit("Add support without test declarations\n\nTest-Phase: red")
                expected = ["parse-error"] if "io.kotest.core.spec." in case["source"] else []
                direct = json.loads(self.tq("lint", case["path"], "--json", code=(0, 1)))
                self.assertEqual([r["rule"] for r in direct["findings"]], expected)
                changed = json.loads(self.tq("lint", "--since", base, "--json", code=(0, 1)))
                self.assertEqual([r["rule"] for r in changed["findings"]], expected)

    def test_kotest_base_and_subclass_files_are_inconclusive(self):
        # why: excluding a reusable base must not hide a concrete subclass in another package.
        # catches: assuming an inherited registration has no runnable owner
        self.git("init", "-q")
        self.write("README", "Test project\n")
        self.commit("Before specifications")
        for modifier in ("abstract", "open"):
            with self.subTest(modifier=modifier):
                self.write("src/test/kotlin/p/Base.kt", "package p\n"
                           "import io.kotest.core.spec.style.FunSpec\n"
                           f"{modifier} class Base : FunSpec()\n")
                self.commit("Reusable specification base")
                self.assertEqual(json.loads(self.tq(
                    "lint", "src/test/kotlin/p/Base.kt", "--json", code=(1,)))["findings"][0]["rule"], "parse-error")
                self.write("src/test/kotlin/q/Concrete.kt",
                           "package q\nimport p.Base\nclass Concrete : Base()\n")
                rows = self.findings("src/test/kotlin/q/Concrete.kt")
                self.assertEqual([row["rule"] for row in rows], ["parse-error"])
                self.assertIn("Kotest specification styles are not supported yet:", rows[0]["message"])
                self.write("src/test/kotlin/q/Concrete.kt",
                           "package q\nimport p.Base\nobject Concrete : Base()\n")
                rows = self.findings("src/test/kotlin/q/Concrete.kt")
                self.assertEqual([row["rule"] for row in rows], ["parse-error"])
                self.assertIn("Kotest specification styles are not supported yet:", rows[0]["message"])
                (self.repo / "src/test/kotlin/q/Concrete.kt").unlink()

    def test_matcher_imports_do_not_classify_unresolved_bases_as_specs(self):
        # why: named and anonymous objects can be concrete specification owners.
        # catches: excluding an anonymous object while rejecting an equivalent named object
        for declaration in ("object Concrete : IntegrationBase()",
                            "val concrete = object : IntegrationBase() { }"):
            with self.subTest(declaration=declaration):
                self.write("Object.kt", "import io.kotest.matchers.shouldBe\n" + declaration + "\n")
                rows = self.findings("Object.kt")
                self.assertEqual(rows, [])

    def test_kotest_configuration_import_forms_stay_quiet(self):
        # why: configuration types are not specifications, including renamed and wildcard imports.
        # catches: treating an unresolved configuration base as a specification base
        for imported, base in (
                ("import io.kotest.core.config.AbstractProjectConfig", "AbstractProjectConfig"),
                ("import io.kotest.core.config.AbstractProjectConfig as ProjectBase", "ProjectBase"),
                ("import io.kotest.core.config.*", "AbstractProjectConfig")):
            with self.subTest(imported=imported):
                self.write("Config.kt", imported + "\nobject Config : " + base + "() { }\n")
                self.assertEqual(json.loads(self.tq("lint", "Config.kt", "--json"))["findings"], [])

    def test_kotest_registration_helper_histories_gate(self):
        # why: registration-bearing extensions declare tests even when no caller changes with them.
        # catches: silently accepting uncalled, noted or rewritten registration helpers
        cases = json.loads((FIXTURES / "kotlin" / "registration_helper_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for index, case in enumerate(cases):
            with self.subTest(case=case["name"]):
                self.repo = self.scratch / f"registration-{index}"
                self.repo.mkdir()
                self.git("init", "-q")
                base = None
                for commit in case["commits"]:
                    for path, source in commit["tree"].items():
                        self.write(path, source)
                    message = commit["subject"]
                    if commit["trailer"]:
                        message += "\n\nTest-Phase: " + commit["trailer"]
                    self.commit(message)
                    if base is None:
                        base = self.git("rev-parse", "HEAD").strip()
                result = json.loads(self.tq("lint", "--since", base, "--json", code=(1,)))
                matching = [row for row in result["findings"] if row["path"] == case["gating_file"]]
                self.assertEqual(len(matching), 1)
                self.assertEqual(matching[0]["rule"], "parse-error")
                self.assertIn("Kotest specification styles are not supported yet:", matching[0]["message"])
                if case["noted"]:
                    rows = json.loads(self.tq("catches", "--json", code=(3,)))
                    matching = [row for row in rows if row["path"] == case["gating_file"]]
                    self.assertEqual(len(matching), 1)
                    self.assertEqual(matching[0]["status"], "inconclusive")
                    self.assertIn("Kotest specification styles are not supported yet:", matching[0]["detail"])

    def test_kotest_typed_registration_helpers_are_inconclusive(self):
        # why: receiver imports, aliases and wildcard scopes identify registration helpers.
        # catches: requiring a concrete class or an exact named import to notice a test declaration
        cases = [
            ("import io.kotest.core.spec.style.FunSpec", 'fun FunSpec.register() { test("x") { } }'),
            ("import io.kotest.core.spec.style.*", 'fun FunSpec.register() { xtest("x") { } }'),
            ("import io.kotest.core.spec.style.FunSpec as Base", 'fun Base.register() { context("x") { } }'),
            ("import io.kotest.core.spec.style.scopes.FunSpecContainerScope",
             'suspend fun FunSpecContainerScope.register() { test("x") { } }'),
            ("import io.kotest.core.spec.style.scopes.*",
             'suspend fun FunSpecContainerScope.register() { test("x") { } }'),
            ("import io.kotest.core.spec.style.StringSpec", 'fun StringSpec.register() { "x" { } }'),
            ("import io.kotest.core.spec.style.WordSpec",
             'fun WordSpec.register() { val title = currentTitle(); "group" should { title { } } }'),
            ("import io.kotest.core.spec.style.FunSpec", 'fun register(spec: FunSpec) { spec.test("x") { } }'),
            ("import io.kotest.core.spec.style.FunSpec", 'fun register(spec: FunSpec?) { spec?.test("x") { } }'),
        ]
        for imported, declaration in cases:
            with self.subTest(imported=imported, declaration=declaration):
                self.write("Register.kt", imported + "\n" + declaration + "\n")
                rows = self.findings("Register.kt")
                self.assertEqual([row["rule"] for row in rows], ["parse-error"])
                self.assertIn("Kotest specification styles are not supported yet:", rows[0]["message"])

    def test_kotest_lifecycle_helpers_are_unsupported_files(self):
        # why: hooks prepare tests without registering new test declarations.
        # catches: treating a Test suffix or a framework receiver as a registration by itself
        for hook in ("beforeTest", "afterTest", "beforeSpec", "afterSpec", "beforeEach", "afterEach",
                     "beforeContainer", "afterContainer", "beforeAny", "afterAny",
                     "beforeInvocation", "afterInvocation", "prepareSpec", "finalizeSpec", "aroundTest",
                     "extension", "extensions", "listener", "listeners", "register"):
            with self.subTest(hook=hook):
                self.write("Hooks.kt", "import io.kotest.core.spec.style.*\n"
                           f"fun FunSpec.install() {{ {hook} {{ reset() }} }}\n")
                self.assertEqual([r["rule"] for r in json.loads(self.tq("lint", "Hooks.kt", "--json", code=(1,)))["findings"]], ["parse-error"])

    def test_kotest_files_are_unsupported_regardless_of_callback_shape(self):
        # why: custom registration names need no catalogue, while hooks are opaque support code.
        # catches: ignoring nested custom tests or inventing declarations inside lifecycle callbacks
        cases = [
            ('listOf(1).forEach { scenarioCase(it.toString()) { } }', True),
            ('run { listOf(1).forEach { futureCustomName("x") { } } }', True),
            ('val body = { }; futureCustomName("x", body)', True),
            ('futureCustomName("x", ::someBody)', True),
            ('futureCustomName("x", makeBody())', True),
            ('listOf(1).forEach { }', True),
            ('beforeTest { listOf(1).forEach { } }', True),
            ('beforeTest { listOf(1).forEach { test("fixture") { } } }', True),
            ('beforeTest { listOf(1).forEach { futureCustomName("fixture") { } } }', True),
            ('beforeTest { fun ScenarioSpec.nested() { futureCustomName("fixture") { } } }', True),
            ('beforeTest { class Local : ScenarioSpec({ futureCustomName("fixture") { } }) }', True),
        ]
        for body, gates in cases:
            with self.subTest(body=body):
                self.write("Callbacks.kt", "import io.kotest.core.spec.style.ScenarioSpec\n"
                           "fun someBody() { }\n"
                           "fun makeBody(): () -> Unit = { }\n"
                           "fun ScenarioSpec.install() { " + body + " }\n")
                result = json.loads(self.tq("lint", "Callbacks.kt", "--json", code=(1,) if gates else (0,)))
                self.assertEqual([row["rule"] for row in result["findings"]], ["parse-error"] if gates else [])
                if gates:
                    self.assertIn("Kotest specification styles are not supported yet:",
                                  result["findings"][0]["message"])

    def test_java_kotest_specification_is_named_inconclusive(self):
        # why: an unsupported specification remains unsupported when declared in Java.
        # catches: narrowing only Kotlin syntax while silently accepting a Java subclass
        self.write("Spec.java", "import io.kotest.core.spec.style.FunSpec;\n"
                   "class Spec extends FunSpec { }\n")
        rows = self.findings("Spec.java")
        self.assertEqual([row["rule"] for row in rows], ["parse-error"])
        self.assertIn("Kotest specification styles are not supported yet: Spec.java", rows[0]["message"])

    def test_typealiased_test_annotations_follow_wildcard_imports(self):
        # why: wildcard imports expose annotation aliases from an unchanged support file.
        # catches: silently omitting a newly added test annotated with a public alias
        self.git("init", "-q")
        self.write("src/test/kotlin/p/Aliases.kt",
                   "package p\ntypealias Trial = org.junit.Test\ntypealias Again = Trial\n")
        self.commit("Annotation aliases")
        self.write("src/test/kotlin/q/Tests.kt",
                   "package q\nimport p.*\nclass A { @Again fun empty() { } }\n")
        data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in data["findings"]], ["no-assert"])
        self.commit("Add a test\n\nTest-Phase: red")
        data = json.loads(self.tq("lint", "--since", "HEAD^", "--json", code=(1,)))
        self.assertIn("missing-why", [row["rule"] for row in data["findings"]])

    def test_unresolved_constructed_assertion_receiver_is_opaque(self):
        # why: an unavailable external assertion type is unknown evidence, not a known no-op.
        # catches: treating capitalization as proof that an assertion belongs to foreign code
        self.write("Observer.kt", "import org.junit.Test\n"
                   "import io.reactivex.observers.TestObserver\n"
                   "class A { @Test fun value() { val o = TestObserver<Int>(); "
                   "src.subscribe(o); o.assertValue(37) } }\n")
        data = json.loads(self.tq("lint", ".", "--json"))
        self.assertEqual(data["findings"], [])

    def test_string_spec_helpers_need_registration_receiver_provenance(self):
        # why: a string receiver alone does not make an ordinary helper a test declaration.
        # catches: gating a non-config helper while hiding a real finding in a specification
        self.write("Helpers.kt", "import io.kotest.core.spec.style.StringSpec\n"
                   "fun String.transform(body: () -> Unit) { body() }\n"
                   "class A : StringSpec({ \"x\".transform { }; \"empty\" { } })\n")
        data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
        self.assertEqual([row["rule"] for row in data["findings"]], ["parse-error"])

    def test_ordinary_helpers_do_not_hide_junit_findings(self):
        # why: receiver methods outside test bodies are not specification registrations.
        # catches: replacing a real no-assert verdict with an inventory gap
        helpers = [
            'val n = "a".let { it }',
            'fun h() { "ab".forEach { println(it) } }',
            'suspend fun h() { vm.state.test { awaitItem() } }',
            'fun h() { whenever(repo.x()).then { 3 } }',
            'fun h() { given { repo.x() }.willReturn(3) }',
            'val p = q.and { true }',
            'fun h() { dir.include("*.kt") }',
        ]
        for helper in helpers:
            with self.subTest(helper=helper):
                self.write("Helper.kt", "import org.junit.Test\n"
                           "import org.junit.Assert.assertEquals\n"
                           "class A { @Test fun good() { assertEquals(37, f()) }\n"
                           "@Test fun empty() { }\n" + helper + "\n}\n")
                data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
                self.assertEqual([r["rule"] for r in data["findings"]], ["no-assert"])
        self.write("Helper.kt", "")
        self.write("Helper.java", "import org.junit.Test;\n"
                   "class A { @Test public void empty() { }\n"
                   "void helper() { fut.then(() -> x()); } }\n")
        data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
        self.assertEqual([r["rule"] for r in data["findings"]], ["no-assert"])

    def test_assertions_follow_compose_receivers_and_helper_results(self):
        # why: assertion extensions survive receiver-preserving navigation and local helpers.
        # catches: classifying unresolved or transformed assertion receivers as foreign
        header = ("import org.junit.Test\n"
                  "import androidx.compose.ui.test.*\n"
                  "import androidx.compose.ui.test.junit4.createComposeRule\n"
                  "class N { val rule = createComposeRule()\n"
                  "private fun button() = rule.onNodeWithTag(\"x\")\n")
        expressions = [
            'button().assertIsDisplayed()',
            'rule.onRoot().assertIsDisplayed()',
            'rule.onNodeWithTag("x").onChild().assertIsDisplayed()',
            'rule.onNodeWithTag("x").performScrollToNode(hasText("x")).assertIsDisplayed()',
            'rule.onNodeWithTag("x").performSemanticsAction(Action) { }.assertIsDisplayed()',
            'val node = rule.onNodeWithTag("x"); node.let { it.assertIsDisplayed() }',
            'unknown().assertIsDisplayed()',
            'val node = unknown(); node.assertIsDisplayed()',
        ]
        for expression in expressions:
            with self.subTest(expression=expression):
                self.write("N.kt", header + "@Test fun t() { " + expression + " } }\n")
                data = json.loads(self.tq("lint", ".", "--json", code=(0,)))
                self.assertEqual(data["findings"], [])

    def test_receiver_assertion_helpers_are_followed(self):
        # why: helper-return receivers can own local assertion methods.
        # catches: rejecting assertOk before visiting its actual assertions
        self.write("N.kt", "import org.junit.Test\n"
                   "import org.junit.Assert.assertEquals\n"
                   "class R(val c: Int) { fun assertOk() { assertEquals(200, c) } }\n"
                   "class N { @Test fun t() { exec(\"/\").assertOk() }\n"
                   "private fun exec(p: String): R { return R(call(p)) } }\n")
        data = json.loads(self.tq("lint", ".", "--json", code=(0,)))
        self.assertEqual(data["findings"], [])
        self.write("N.kt", "import org.junit.Test\n"
                   "class R { fun assertOk() { } }\n"
                   "class N { @Test fun t() { exec().assertOk() }\n"
                   "private fun exec(): R = R() }\n")
        data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
        self.assertEqual([r["rule"] for r in data["findings"]], ["no-assert"])

    def test_local_receiver_assertion_body_wins_over_extension_import(self):
        # why: a known local method can assert even when an extension shares its name.
        # catches: rejecting a receiver helper solely because a Compose name is imported
        self.write("N.kt", "import org.junit.Test\n"
                   "import org.junit.Assert.assertEquals\n"
                   "import androidx.compose.ui.test.assertIsDisplayed\n"
                   "class Badge { fun assertIsDisplayed() { assertEquals(37, actual()) } }\n"
                   "class N { @Test fun t() { Badge().assertIsDisplayed() } }\n")
        data = json.loads(self.tq("lint", ".", "--json", code=(0,)))
        self.assertEqual(data["findings"], [])

    def test_unreadable_jvm_without_replay_note_prints_advisory(self):
        # why: skipped unreadable dependencies need an explanation even without replay notes.
        # catches: dropping the unreadable JVM no-note advisory from stderr
        import subprocess
        from test_tq import ROOT
        self.git("init", "-q")
        self.write("src/test/kotlin/Unreadable.kt",
                   "class A { @org.junit.Test fun broken( { } }\n")
        self.commit("unreadable test")
        result = subprocess.run([sys.executable, "-I", str(ROOT / "tq"), "catches", "--json"],
                                cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [])
        self.assertIn("advisory:", result.stderr)
        self.assertIn("It has no \u0060catches:\u0060 note", result.stderr)

    def test_annotated_compose_function_types_keep_test_verdicts(self):
        # why: a Compose callback type cannot make every test in its class unreadable.
        # catches: treating the arrow of an annotated function type as invalid Kotlin
        callbacks = [
            "private fun show(tag: String, content: @Composable () -> Unit) { rule.setContent(content) }",
            "private fun show(content: @Composable () -> Unit) { rule.setContent(content) }",
            "private fun show(content: @Composable () -> Unit,) { rule.setContent(content) }",
            "private fun show(content: @Composable () -> Unit = { }) { rule.setContent(content) }",
            "private fun show(content: @Composable RowScope.() -> Unit) { rule.setContent(content) }",
            "private val content: @Composable () -> Unit = { }",
        ]
        for callback in callbacks:
            with self.subTest(callback=callback):
                self.write("src/androidTest/kotlin/N.kt",
                           "import org.junit.Test\nimport org.junit.Assert.assertEquals\n"
                           "class N { @Test fun good() { assertEquals(37, f()) }\n"
                           "@Test fun empty() { }\n" + callback + "\n}\n")
                data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
                self.assertEqual([r["rule"] for r in data["findings"]], ["no-assert"])

    def test_missing_configured_kotlin_grammar_reports_parse_error(self):
        # why: an invalid optional grammar path must produce a recoverable diagnostic.
        # catches: invoking an unregistered language and crashing inside ast-grep
        import os
        self.write("N.kt", "class N { @org.junit.Test fun empty() { } }\n")
        env = dict(os.environ, TQ_KOTLIN_GRAMMAR=str(self.repo / "missing-parser"))
        data = json.loads(self.tq("lint", ".", "--json", env=env, code=(1,)))
        self.assertEqual([row["rule"] for row in data["findings"]], ["parse-error"])
        self.assertIn("TQ_KOTLIN_GRAMMAR", data["findings"][0]["message"])

    def test_kotest_files_follow_imports_and_repo_ancestry(self):
        # why: unsupported specification files are classified without interpreting calls.
        # catches: silent helpers and gates on unrelated production or assertion files
        spec = "import io.kotest.core.spec.style.FunSpec\n"
        cases = [
            ("open spec", {"src/test/kotlin/T.kt": spec + 'open class T : FunSpec({ test("x") { } })'}, ["src/test/kotlin/T.kt"]),
            ("repo ancestry", {"src/test/kotlin/p/B.kt": "package p\n" + spec + "abstract class B : AcmeSpec()", "src/test/kotlin/p/M.kt": "package p\nopen class M : B()", "src/test/kotlin/p/T.kt": "package p\nclass T : M()"}, ["src/test/kotlin/p/B.kt", "src/test/kotlin/p/M.kt", "src/test/kotlin/p/T.kt"]),
            ("function type", {"src/test/kotlin/T.kt": spec + 'fun contract(): FunSpec.() -> Unit = { test("x") { } }'}, ["src/test/kotlin/T.kt"]),
            ("assertion exception", {"src/test/kotlin/T.kt": 'import org.junit.Test\nimport io.kotest.assertions.throwables.shouldThrow\nclass ParseError : RuntimeException("x")\nclass T { @Test fun empty() { } }'}, []),
            ("view model", {"src/test/kotlin/T.kt": 'import org.junit.Test\nclass FakeVm : ViewModel() { init { viewModelScope.launch { load() } } }\nclass T { @Test fun empty() { } }'}, []),
            ("dialog", {"src/main/kotlin/T.kt": 'class D(c: Context) : BaseDialog(c, { view -> view.setOnClickListener { close() } })'}, []),
            ("config", {"src/test/kotlin/T.kt": 'import io.kotest.core.config.AbstractProjectConfig\nobject ProjectConfig : AbstractProjectConfig() { init { configureLogging { level = 3 } } }'}, []),
            ("unknown receiver", {"src/test/kotlin/T.kt": spec + 'fun reg() { current().test("x") { } }'}, ["src/test/kotlin/T.kt"]),
            ("hook title", {"src/test/kotlin/T.kt": spec + 'fun FunSpec.reg() { register("x") { check(1) } }'}, ["src/test/kotlin/T.kt"]),
            ("hook only", {"src/test/kotlin/T.kt": spec + 'fun FunSpec.reg() { beforeTest { } }'}, ["src/test/kotlin/T.kt"]),
            ("wildcard", {"src/test/kotlin/T.kt": 'import io.kotest.core.spec.style.*\nval shared = 1'}, ["src/test/kotlin/T.kt"]),
            ("alias", {"src/test/kotlin/T.kt": 'import io.kotest.core.spec.style.FunSpec as F\nval shared = 1'}, ["src/test/kotlin/T.kt"]),
            ("main spec", {"src/main/kotlin/T.kt": spec + 'class T : FunSpec({ test("x") { } })'}, []),
            ("qualified alias", {"src/test/kotlin/T.kt": 'typealias S = io.kotest.core.spec.style.FunSpec\nclass T { @org.junit.Test fun empty() { } }'}, []),
            ("clean assertion", {"src/test/kotlin/T.kt": 'import org.junit.Test\nimport io.kotest.assertions.throwables.shouldThrow\nclass ParseError : RuntimeException("x")\nclass T { @Test fun clean() { shouldThrow<ParseError> { fail() } } }'}, []),
        ]
        for label, files, expected in cases:
            with self.subTest(label=label):
                for path in self.repo.rglob("*.kt"):
                    path.unlink()
                for path, source in files.items():
                    self.write(path, source + "\n")
                rows = self.findings(".")
                named = [row for row in rows if "Kotest specification styles are not supported yet" in row["message"]]
                self.assertEqual(sorted(row["path"] for row in named), expected)
                self.assertEqual(len(named), len(rows) if expected else 0)
                if label in {"assertion exception", "view model", "qualified alias", "main spec"}:
                    self.assertEqual([row["rule"] for row in rows], ["no-assert"])
                elif not expected:
                    self.assertEqual(rows, [])

    def test_external_spec_ancestor_keeps_generic_inconclusive(self):
        # why: a missing external ancestor keeps its pre-existing unsupported-declaration verdict.
        # catches: silently passing a test when neither file imports a Kotest specification
        self.write("src/test/kotlin/p/B.kt", "package p\nimport com.acme.AcmeSpec\n"
                   "abstract class B : AcmeSpec()\n")
        self.write("src/test/kotlin/p/T.kt", "package p\nimport io.kotest.matchers.shouldBe\n"
                   'class A : B() { init { test("x") { } } }\n')
        rows = self.findings(".")
        self.assertEqual([(row["path"], row["line"], row["rule"]) for row in rows],
                         [("src/test/kotlin/p/T.kt", 3, "parse-error")])
        self.assertIn("test declaration 'test' could not be inventoried", rows[0]["message"])
        self.assertNotIn("Kotest specification styles are not supported yet", rows[0]["message"])

    def test_checkout_parent_does_not_define_specification_source_set(self):
        # why: source sets are relative to the repository, not its parent checkout directories.
        # catches: suppressing a specification when an outer directory is named src/main
        self.repo = self.scratch / "src/main/nested"
        self.repo.mkdir(parents=True)
        self.git("init", "-q")
        self.write("Spec.kt", "import io.kotest.core.spec.style.FunSpec\n"
                   "abstract class Base : FunSpec()\n")
        rows = self.findings("Spec.kt")
        self.assertEqual([row["rule"] for row in rows], ["parse-error"])
        self.assertIn("Kotest specification styles are not supported yet", rows[0]["message"])

    def test_repository_specification_probe_files(self):
        # why: file ancestry must resolve independently of module layout and declaration ambiguity.
        # catches: losing a subclass or promoting an implemented interface to a superclass
        import shutil
        cases = json.loads((FIXTURES / "kotlin/repository_specification_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for index, case in enumerate(cases):
            with self.subTest(case=case["name"]):
                self.repo = self.scratch / f"repository-{index}"
                self.repo.mkdir()
                self.git("init", "-q")
                for path, source in case["files"].items():
                    self.write(path, source)
                rows = self.findings(".")
                named = [row for row in rows if "Kotest specification styles are not supported yet" in row["message"]]
                self.assertEqual(sorted(row["path"] for row in named), sorted(case["named"]))
                self.assertTrue(all(row["line"] == 1 for row in named))
                if "rules" in case:
                    self.assertEqual(sorted(row["rule"] for row in rows), case["rules"])
                if case["name"].startswith("ancestry main set") and "empty test" in case["name"]:
                    self.assertIn("no-assert", [row["rule"] for row in rows])
                shutil.rmtree(self.repo)

    def test_kotest_to_junit_history_is_a_new_supported_test(self):
        # why: an intentionally unsupported old inventory does not taint a supported replacement.
        # catches: skipping catches-note requirements after a framework rewrite
        for noted in (False, True):
            with self.subTest(noted=noted):
                self.repo = self.scratch / str(noted)
                self.repo.mkdir()
                self.git("init", "-q")
                self.write("src/test/kotlin/T.kt", "import io.kotest.core.spec.style.FunSpec\n"
                           'class T : FunSpec({ test("x") { check(f()) } })\n')
                self.commit("Specification")
                notes = "// why: output\n// catches: dropped output\n" if noted else ""
                self.write("src/test/kotlin/T.kt", "import org.junit.Test\nimport org.junit.Assert.assertEquals\n"
                           "class T {\n" + notes + "@Test fun x() { assertEquals(37, f()) }\n}\n")
                self.commit("Supported test\n\nTest-Phase: red")
                result = json.loads(self.tq("lint", "--since", "HEAD^", "--json", code=(0,) if noted else (1,)))
                self.assertEqual(result.get("skipped", []), [])
                self.assertEqual(sorted(row["rule"] for row in result["findings"]), [] if noted else ["missing-catches", "missing-why"])

    def test_specification_transition_probe_histories(self):
        # why: framework replacements, deletions and ancestry edits have defined history verdicts.
        # catches: carrying unsupported inventory uncertainty into newly supported tests
        cases = json.loads((FIXTURES / "kotlin/specification_transition_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for index, case in enumerate(cases):
            with self.subTest(case=case["name"]):
                self.repo = self.scratch / f"transition-{index}"
                self.repo.mkdir()
                self.git("init", "-q")
                for number, tree in enumerate(case["commits"]):
                    for path, source in tree.items():
                        if source is None:
                            (self.repo / path).unlink()
                        else:
                            self.write(path, source)
                    self.commit("Fixture" + ("\n\nTest-Phase: red" if number else ""))
                result = json.loads(self.tq("lint", "--since", "HEAD^", "--json", code=(0, 1)))
                self.assertEqual(result.get("skipped", []), [])
                if case["name"] == "kotest -> junit, no notes":
                    self.assertIn("missing-catches", [row["rule"] for row in result["findings"]])
                if case["name"] in {"kotest -> junit, noted", "delete kotest file", "delete kotest file, add clean junit", "kotest legacy untouched, junit edited", "subclass becomes junit, base untouched kotest"}:
                    self.assertEqual(result["findings"], [])

    def test_language_resolution_and_supertype_forms(self):
        # why: source-level name binding, constructors and source sets determine Kotest membership.
        # catches: accidental global-name matches and missing implicit/anonymous subclasses
        cases = json.loads((FIXTURES / "kotlin/language_resolution_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for index, case in enumerate(cases):
            with self.subTest(case=case["name"]):
                self.repo = self.scratch / f"language-{index}"
                self.repo.mkdir()
                self.git("init", "-q")
                for path, source in case["files"].items():
                    target = self.repo / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(source.encode("utf-8", errors="surrogateescape"))
                rows = self.findings(".")
                named = [row for row in rows if "Kotest specification styles are not supported yet" in row["message"]]
                self.assertEqual(sorted(row["path"] for row in named), sorted(case["named"]))

    def test_chain_history_and_catches_snapshots(self):
        # why: snapshot ancestry and supported replacements share live-scan boundaries.
        # catches: dropping old-reference ancestry or replacement status on a rename
        cases = json.loads((FIXTURES / "kotlin/chain_history_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for index, case in enumerate(cases):
            with self.subTest(case=case["name"]):
                self.repo = self.scratch / f"chain-{index}"
                self.repo.mkdir()
                self.git("init", "-q")
                base = None
                for tree, committed in case["steps"]:
                    for path, source in tree.items():
                        if source is None:
                            (self.repo / path).unlink()
                        else:
                            self.write(path, source)
                    if committed:
                        self.commit("Fixture\n\nTest-Phase: red")
                    if base is None:
                        base = self.git("rev-parse", "HEAD").strip()
                result = json.loads(self.tq("lint", "--since", base, "--json", code=(0, 1)))
                self.assertEqual(result.get("skipped", []), [])
                if "->junit" in case["name"] or case["name"].startswith("rename+replace"):
                    self.assertIn("missing-catches", [row["rule"] for row in result["findings"]])
                if "untouched empty b" in case["name"]:
                    self.assertIn("no-assert", [row["rule"] for row in result["findings"]])
                if case["name"].startswith("log record:"):
                    ledger = self.scratch / f"chain-ledger-{index}.jsonl"
                    self.tq("log", "record", "--since", base, "--ledger", ledger,
                            "--global-ledger", self.scratch / f"global-{index}.jsonl", code=(0, 1, 3))
                    records = [json.loads(line) for line in ledger.read_text().splitlines()]
                    identities = {row.get("test") for row in records if "/T.kt::" in str(row.get("test", ""))}
                    self.assertEqual(len(identities), 2)
                if case["name"].startswith("catches:"):
                    main = "main spec" in case["name"]
                    rows = json.loads(self.tq("catches", "--json", code=(0,) if main else (3,)))
                    self.assertEqual(any("Kotest specification styles are not supported yet" in row.get("detail", "") for row in rows), not main)

    def test_revision_resolution_forms(self):
        # why: source-level name binding, constructors and source sets determine Kotest membership.
        # catches: accidental global-name matches and missing implicit/anonymous subclasses
        cases = json.loads((FIXTURES / "kotlin/revision_resolution_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for index, case in enumerate(cases):
            with self.subTest(case=case["name"]):
                self.repo = self.scratch / f"revision-{index}"
                self.repo.mkdir()
                self.git("init", "-q")
                for path, source in case["files"].items():
                    target = self.repo / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(source.encode("utf-8", errors="surrogateescape"))
                rows = self.findings(".")
                named = [row for row in rows if "Kotest specification styles are not supported yet" in row["message"]]
                self.assertEqual(sorted(row["path"] for row in named), sorted(case["named"]))


    def test_revision_history_layouts_and_catches_lookup(self):
        # why: revision markers must preserve main sources and ordinary catches lookup.
        # catches: treating an old main spec as unsupported or widening annotation lookup
        cases = json.loads((FIXTURES / "kotlin/revision_history_cases.json").read_text())
        self.assertTrue(cases, "the fixture must exercise at least one case")
        for index, case in enumerate(cases):
            with self.subTest(case=case["name"]):
                self.repo = self.scratch / f"revision-history-{index}"
                self.repo.mkdir()
                self.git("init", "-q")
                base = None
                for tree, committed in case["steps"]:
                    for path, source in tree.items():
                        self.write(path, source)
                    if committed:
                        self.commit("Fixture\n\nTest-Phase: red")
                    if base is None:
                        base = self.git("rev-parse", "HEAD").strip()
                if case["name"].startswith("history main"):
                    data = json.loads(self.tq("lint", "--since", base, "--json", code=(1,)))
                    self.assertEqual([r["rule"] for r in data["findings"]], ["no-assert"])
                    self.assertEqual(data.get("skipped", []), [])
                elif "stale" in case["name"] or "old Kotest" in case["name"] or "control:" in case["name"]:
                    data = json.loads(self.tq("lint", ".", "--json", code=(1,)))
                    self.assertEqual([r["rule"] for r in data["findings"]], ["no-assert"])
                elif case["name"].startswith("none:") and "helper and plain" not in case["name"]:
                    rows = json.loads(self.tq("catches", "--json", code=(0,)))
                    self.assertEqual(rows, [])
                else:
                    rows = json.loads(self.tq("catches", "--json", code=(0, 3)))
                    self.assertFalse(any("Kotest specification styles" in r.get("detail", "") for r in rows))

    def test_revision_index_is_shared_and_absent_without_kotest(self):
        # why: each revision needs at most one classification across its changed files.
        # catches: copying and rebuilding repository context per changed file
        from unittest.mock import patch
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tq_rules import history, ast_grep_jvm
        self.git("init", "-q")
        self.write("src/test/kotlin/Base.kt", "import io.kotest.core.spec.style.FunSpec\nabstract class Base : FunSpec()\n")
        self.commit("Base")
        revision = self.git("rev-parse", "HEAD").strip()
        with patch.object(ast_grep_jvm, "kotest_files", wraps=ast_grep_jvm.kotest_files) as build:
            for _ in range(4):
                history.jvm_specification_files(self.repo, revision)
            self.assertEqual(build.call_count, 1)
        self.write("src/test/kotlin/Base.kt", "class Base\n")
        self.commit("Plain")
        revision = self.git("rev-parse", "HEAD").strip()
        with patch.object(history, "read_blobs", wraps=history.read_blobs) as copy:
            self.assertEqual(history.jvm_specification_files(self.repo, revision), frozenset())
            self.assertEqual(copy.call_count, 0)

    def test_symlink_directory_uses_its_own_index_root(self):
        # why: a symlinked argument may resolve beyond the selected scan boundary.
        # catches: replacing a plain JUnit verdict with a relative_to parse failure
        import os
        real = self.scratch / "real/p"
        real.mkdir(parents=True)
        (real / "T.kt").write_text("import org.junit.Test\nclass T { @Test fun e() {} }\n")
        os.symlink(real.parent, self.repo / "link")
        for argument in ("link", "link/p/T.kt"):
            with self.subTest(argument=argument):
                rows = self.findings(argument)
                self.assertEqual([r["rule"] for r in rows], ["no-assert"])

    def test_index_scope_excludes_outputs_and_nested_checkouts(self):
        # why: stale declarations outside the scan's file set cannot classify live tests.
        # catches: ignored outputs or another checkout making a plain JUnit file Kotest
        for git_repo in (False, True):
            with self.subTest(git_repo=git_repo):
                self.repo = self.scratch / f"scope-{git_repo}"
                self.repo.mkdir()
                if git_repo:
                    self.git("init", "-q")
                    self.write(".gitignore", "build/\n.worktrees/\nnode_modules/\n")
                self.write("src/test/kotlin/p/Base.kt", "package p\nopen class Base\n")
                self.write("src/test/kotlin/p/T.kt", "package p\nimport org.junit.Test\nclass T : Base() { @Test fun e() {} }\n")
                for prefix in ("build/old", ".worktrees/old", "node_modules/old", "nested"):
                    self.write(prefix + "/Base.kt", "package p\nimport io.kotest.core.spec.style.FunSpec\nopen class Base : FunSpec()\n")
                self.git("init", "-q", "nested")
                rows = self.findings(".")
                self.assertEqual([row["rule"] for row in rows if row["path"].endswith("/T.kt")], ["no-assert"])

    def test_property_import_does_not_hide_a_superclass_type(self):
        # why: a value-only import cannot bind a supertype name.
        # catches: an imported property hiding the package's Kotest base
        self.git("init", "-q")
        self.write("src/test/kotlin/p/Base.kt", "package p\nimport io.kotest.core.spec.style.FunSpec\nopen class Base : FunSpec()\n")
        self.write("src/test/kotlin/r/Value.kt", "package r\nval Base = 37\n")
        self.write("src/test/kotlin/p/T.kt", "package p\nimport r.Base\nclass T : Base()\n")
        rows = self.findings(".")
        named = [row["path"] for row in rows if "Kotest specification styles are not supported yet" in row["message"]]
        self.assertEqual(sorted(named), ["src/test/kotlin/p/Base.kt", "src/test/kotlin/p/T.kt"])

    def test_matcher_only_snapshot_never_parses_declarations(self):
        # why: only specification imports can seed the ancestry graph.
        # catches: parsing a repository merely because a test imports a matcher
        from pathlib import Path
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tq_rules import ast_grep_jvm as jvm
        source = b"import io.kotest.matchers.shouldBe\nclass MatcherOnly {}\n"
        with patch.object(jvm, "parse_syntax", wraps=jvm.parse_syntax) as parse:
            self.assertEqual(jvm.kotest_files(((Path("MatcherOnly.kt"), source),)), frozenset())
            self.assertEqual(parse.call_count, 0)

    def test_live_seed_check_precedes_jvm_listing(self):
        # why: listing a monorepo is unnecessary without a specification import.
        # catches: inspecting every tracked path before ruling out Kotest ancestry
        from pathlib import Path
        from unittest.mock import patch
        import subprocess
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tq_rules import ast_grep_jvm as jvm
        from tq_rules.source import JVM_SCAN_CONTEXT
        self.git("init", "-q")
        path = self.write("T.kt", "import org.junit.Test\nclass T { @Test fun a() {} }\n")
        file = jvm.File(jvm.parse_syntax(path.read_text(), "kotlin"), path, self.repo)
        file.kotest_root = self.repo
        token = JVM_SCAN_CONTEXT.set({})
        try:
            with patch.object(subprocess, "run", wraps=subprocess.run) as run:
                file.kotest_specification()
                self.assertFalse(any("ls-files" in call.args[0] for call in run.call_args_list))
        finally:
            JVM_SCAN_CONTEXT.reset(token)
        self.write("Seed.kt", "import io.kotest.core.spec.style.FunSpec\nclass Seed : FunSpec()\n")
        token = JVM_SCAN_CONTEXT.set({})
        try:
            with patch.object(subprocess, "run", wraps=subprocess.run) as run:
                file.kotest_specification()
                listings = [call.args[0] for call in run.call_args_list if "ls-files" in call.args[0]]
                self.assertEqual(len(listings), 1)
                self.assertEqual(listings[0][-4:], ["--", "*.kt", "*.kts", "*.java"])
        finally:
            JVM_SCAN_CONTEXT.reset(token)

    def test_history_marker_context_is_limited_to_ancestors(self):
        # why: only ancestor markers determine a changed file's source set.
        # catches: copying every module marker for each file's old hunks
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tq_rules import history
        self.git("init", "-q")
        self.write("settings.gradle.kts", "")
        self.write("foo/build.gradle.kts", "")
        self.write("other/module.yaml", "")
        path = self.write("foo/src/test/kotlin/T.kt", "class T {\nfun a() { f(1) }\n\n\n\n\n\n\n\nfun b() {}\n}\n")
        self.commit("Old tests")
        revision = self.git("rev-parse", "HEAD").strip()
        path.write_text(path.read_text().replace("f(1)", "f(2)"))
        tests = [SimpleNamespace(start=1, line=1, end=4, qualified="T.a"), SimpleNamespace(start=10, line=10, end=11, qualified="T.b")]
        with patch.object(history, "scan_blobs", return_value=iter(())) as scan:
            history.ChangedTests(self.repo, revision)(path, tests)
            self.assertEqual(set(scan.call_args.kwargs["jvm_context"]), {Path("settings.gradle.kts"), Path("foo/build.gradle.kts")})

    def test_chain_history_with_a_symlinked_temporary_directory(self):
        # why: snapshot membership and file paths must share a resolved root.
        # catches: losing old chain-only classification when TMPDIR is a symlink
        import os
        self.git("init", "-q")
        self.write("src/test/kotlin/p/Base.kt", "package p\nimport io.kotest.core.spec.style.FunSpec\nabstract class Base : FunSpec()\n")
        source = "package p\nimport org.junit.Test\nimport org.junit.Assert.assertEquals\nclass T : Base() {\n@Test fun a() { assertEquals(37, f()) }\n\n\n@Test fun b() { assertEquals(41, g()) }\n}\n"
        path = self.write("src/test/kotlin/p/T.kt", source)
        self.commit("Old specification")
        revision = self.git("rev-parse", "HEAD").strip()
        path.write_text(source.replace(" : Base()", ""))
        target = self.scratch / "temporary"
        target.mkdir()
        link = self.scratch / "temporary-link"
        os.symlink(target, link)
        data = json.loads(self.tq("lint", "--since", revision, "--json", code=(1,), env={**os.environ, "TMPDIR": str(link)}))
        self.assertEqual(sorted(row["rule"] for row in data["findings"]), ["missing-catches", "missing-catches", "missing-why", "missing-why"])
        self.assertEqual(data.get("skipped", []), [])

    def test_main_kotest_styles_and_immutable_fixture_sizes(self):
        # WHY: disabled DSL registrations and mutable fixture lengths require distinct handling.
        # catches: applying a mutable list initializer's size after the list has been cleared
        path = self.write("src/main/kotlin/Styles.kt", (FIXTURES / "kotlin/Styles.kt").read_text())
        self.assertEqual(self.locations(path), [
            (9, "no-assert"), (15, "no-assert"), (20, "no-assert"), (26, "no-assert"),
            (35, "guarded-assert"),
        ])

    def test_project_marker_answers_are_shared_per_scan(self):
        # why: files in the same package share the same ancestor search.
        # catches: repeating filesystem probes for every JVM file on deep paths
        from pathlib import Path
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tq_rules import source
        self.write("build.gradle.kts", "")
        token = source.JVM_SCAN_CONTEXT.set({})
        try:
            with patch.object(source, "has_project_marker", wraps=source.has_project_marker) as marker:
                first = source.project_root(self.repo / "a/b/c/One.kt", self.repo, {"build.gradle.kts"})
                count = marker.call_count
                second = source.project_root(self.repo / "a/b/c/Two.kt", self.repo, {"build.gradle.kts"})
                self.assertEqual((first, second), (self.repo, self.repo))
                self.assertEqual(marker.call_count, count)
        finally:
            source.JVM_SCAN_CONTEXT.reset(token)
