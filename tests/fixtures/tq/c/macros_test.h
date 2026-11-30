#include <assert.h>

#define REQUIRE(expr) assert(expr)
#define CHECK(expr) assert(expr)
#define ASSERT_SCORE(expr) assert(expr)
#define VERIFY_SCORE(expr) assert(expr)
#define CHECKSUM(expr) ((void)(expr))

int score(void);

// tq: allow no-assert checksum is not an assertion macro
static inline void test_not_a_macro(void) {
    CHECKSUM(score() == 9);
}

// tq: allow no-assert custom macro requires explicit configuration
static inline void test_custom(void) {
    VERIFY_SCORE(score() == 7);
}

static inline void test_defaults(void) {
    REQUIRE(1);  // tq: allow const-truth literal truth through require
    CHECK(1);  // tq: allow const-truth literal truth through check
    ASSERT_SCORE(1);  // tq: allow const-truth literal truth through assert macro
    ASSERT_SCORE(score() == 7);
}
