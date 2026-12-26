/* Accepted: one call a number, each with 16 KiB on the stack, so 1,000 numbers need about 16 MiB of it. */
#include <stdio.h>

static long long rest(int n) {
    volatile char frame[16384];
    long long x;
    if (n == 0 || scanf("%lld", &x) != 1) return 0;
    frame[0] = (char)n;
    frame[sizeof frame - 1] = (char)n;
    long long sum = x + rest(n - 1);
    return frame[0] == frame[sizeof frame - 1] ? sum : 0;
}

int main(void) {
    int n;
    if (scanf("%d", &n) != 1) return 1;
    printf("%lld\n", rest(n));
    return 0;
}
