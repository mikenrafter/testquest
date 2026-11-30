#include <assert.h>

int ready(void);
int score(void);

// tq: allow guarded-assert deliberate single optional branch
static void test_optional(void) {
    if (ready()) { assert(score() == 7); }
}

static void test_both_branches(void) {
    if (ready()) assert(score() == 7);
    else assert(score() == 9);
}

// tq: allow guarded-assert deliberate early return bypass
static void test_early_return(void) {
    if (ready()) return;
    assert(score() == 7);
}

// tq: allow guarded-assert deliberate unreachable assertion example
static void test_dead(void) {
    return;
    assert(score() == 7);
}

static void test_guaranteed(void) {
    if (1) assert(score() == 7);
}

// tq: allow guarded-assert deliberately hides assertion behind short circuit
static void test_short_circuit(void) {
    ready() && (assert(score() == 7), 1);
}

// tq: allow guarded-assert loop need not execute
static void test_empty_loop(void) {
    while (ready()) assert(score() == 7);
}

static void test_do_loop(void) {
    do { assert(score() == 7); } while (ready());
}
