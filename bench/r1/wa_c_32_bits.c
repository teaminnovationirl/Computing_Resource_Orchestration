/* Wrong Answer 7/10: the sum is kept in 32 bits, so cases 7, 8 and 10 wrap around. The addition is unsigned, so that
   the wrap is defined. */
#include <stdint.h>
#include <stdio.h>

int main(void) {
    int n;
    long long x;
    uint32_t sum = 0;
    if (scanf("%d", &n) != 1) return 1;
    for (int i = 0; i < n; i++) {
        if (scanf("%lld", &x) != 1) return 1;
        sum += (uint32_t)x;
    }
    printf("%d\n", (int32_t)sum);
    return 0;
}
