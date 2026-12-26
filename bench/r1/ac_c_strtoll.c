/* Accepted: takes the whole input at once and reads the numbers out of it. */
#include <stdio.h>
#include <stdlib.h>

static char text[1 << 20];

int main(void) {
    size_t size = fread(text, 1, sizeof text - 1, stdin);
    text[size] = '\0';
    char *at = text;
    long n = strtol(at, &at, 10);
    long long sum = 0;
    while (n-- > 0) sum += strtoll(at, &at, 10);
    printf("%lld\n", sum);
    return 0;
}
