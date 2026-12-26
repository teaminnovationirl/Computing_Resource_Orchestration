/* Over the memory limit: touches 512 MiB where the problem allows 256, so the job fails with memory_limit. */
#include <stdlib.h>

int main(void) {
    size_t size = (size_t)512 << 20;
    volatile char *block = malloc(size);
    if (block == NULL) return 1;
    for (size_t i = 0; i < size; i += 4096) block[i] = 1;
    return 0;
}
