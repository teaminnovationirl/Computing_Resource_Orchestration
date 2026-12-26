/* Runtime Error 0/10: writes through a null pointer. Both are volatile, or -O2 leaves the write out. */
#include <stddef.h>

int main(void) {
    volatile int *volatile nowhere = NULL;
    *nowhere = 1;
    return 0;
}
