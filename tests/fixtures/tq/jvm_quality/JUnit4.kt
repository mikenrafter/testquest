import org.junit.Test
import org.junit.Assert.assertEquals
class JUnit4 {
    // why: pins output
    // catches: wrong constant
    @Test
    fun good() { assertEquals(37, actual()) }
    @Test
    fun weak() { assertEquals(37, actual()) }
}
