import org.junit.Test;
import static org.junit.Assert.assertEquals;
class JavaTest {
    // why: pins output
    // catches: wrong constant
    @Test
    public void good() { assertEquals(37, actual()); }
    @Test
    public void weak() { assertEquals(37, actual()); }
}
