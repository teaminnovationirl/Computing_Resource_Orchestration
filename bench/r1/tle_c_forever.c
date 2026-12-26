/* Time Limit Exceeded 0/10: prints the right sum and then never ends. */
#include <stdio.h>

int main(void) {
    int n;
    long long x, sum = 0;
    if (scanf("%d", &n) != 1) return 1;
    while (n-- > 0 && scanf("%lld", &x) == 1) sum += x;
    printf("%lld\n", sum);
    fflush(stdout);
    for (volatile int i = 0;; i = 1 - i) {}
}
