#include <assert.h>

int calibrate(void);
int self_check(void);
#ifndef SELECTED
#define SELECTED test_live
#endif

// catches: wrong calibration [patch: wrong-value.patch]
// catches: compiler rejects the mutant [patch: broken-build.patch]
static int test_live(void) {
    assert(calibrate() == 7);
    return 0;
}

static int test_hollow(void) {
    /* catches: hollow calibration [patch: wrong-value.patch] */
    assert(1);  // tq: allow const-truth deliberately hollow replay control
    return 0;
}

// catches: hardware check fails [patch: exit-seven.patch]
static int test_status(void) {  // tq: allow no-assert runner checks the returned status
    return self_check();  // completion status is interpreted by the runner
}

// tq: allow no-assert runner dispatches the selected test
int main(void) {
    return SELECTED();
}
