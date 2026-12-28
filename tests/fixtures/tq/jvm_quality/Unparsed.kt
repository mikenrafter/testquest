import org.junit.Test
import org.junit.Assert.assertEquals

class Unparsed {
    @Test fun value() {
        val error = failure<Exception> { open(] }
        assertEquals("not open", error.message)
    }
    private fun <T : Exception> failure(block: () -> Unit): Exception =
        try { block(); Exception("unexpected success") } catch (error: Exception) { error }
    private fun open(): Unit = throw Exception("not open")
}
