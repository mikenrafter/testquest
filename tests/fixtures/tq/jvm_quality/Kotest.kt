import io.kotest.core.spec.style.FunSpec
import io.kotest.matchers.shouldBe
class Kotest : FunSpec({
    // why: pins output
    // catches: wrong constant
    test("good") { actual() shouldBe 37 }
    test("weak") { actual() shouldBe 37 }
})
