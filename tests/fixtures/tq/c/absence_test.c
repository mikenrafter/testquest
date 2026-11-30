#include <assert.h>
#include <stddef.h>

int recorded(int channel);
void *lookup(int key);

static void test_wrong_control(void) {
    assert(recorded(2) > 0);
    assert(0 == recorded(7));  // tq: allow absence-no-control deliberately uses the wrong channel
}

static void test_optional_control(int enabled) {
    if (enabled) assert(recorded(7) > 0);
    assert(!recorded(7));  // tq: allow absence-no-control deliberately skips the positive control
}

static void test_same_detector(void) {
    extern void clear_recorded(int channel);
    extern void remove_key(int key);
    assert(0 < recorded(7));
    clear_recorded(7);
    assert(recorded(7) == 0);
    assert(lookup(3) != NULL);
    remove_key(3);
    assert(NULL == lookup(3));
}
