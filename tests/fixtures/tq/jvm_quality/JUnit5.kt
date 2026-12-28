import org.junit.jupiter.api.Test
import org.junit.jupiter.api.Assertions.assertEquals
class JUnit5 {
    // why: pins output
    // catches: wrong constant
    @Test
    fun good() { assertEquals(37, actual()) }
    @Test
    fun weak() { assertEquals(37, actual()) }
}
