import kotlin.test.Test
import kotlin.test.assertEquals
class KotlinTest {
    // why: pins output
    // catches: wrong constant
    @Test
    fun good() { assertEquals(37, actual()) }
    @Test
    fun weak() { assertEquals(37, actual()) }
}
