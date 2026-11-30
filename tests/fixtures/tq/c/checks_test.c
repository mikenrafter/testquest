#include <assert.h>
#include <stdbool.h>

int sample(void);

/* This is not a test, nor is the following prototype a definition. */
static void helper(void) { assert(1); }
static void test_prototype(void);

static void test_constants(void) {
    int x = sample();
    assert(1);  // tq: allow const-truth deliberate literal truth example
    assert(true);  // tq: allow const-truth deliberate Boolean truth example
    assert((x) == x);  // tq: allow const-truth deliberate repeated operand example
    assert(x > 4 || 07 > 3);  // tq: allow const-truth deliberate forced truth example
    assert(sample() == sample());
    assert(x == 4);
    assert(x > 4 || 010 == 9);
}
