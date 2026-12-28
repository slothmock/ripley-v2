#include <assert.h>
#include <limits.h>
#include <stdio.h>
#include "pcm.h"

int main(void)
{
    pcm_ring_t ring = {0};
    assert(pcm_pop(&ring) == 0);
    pcm_push(&ring, -123);
    pcm_push(&ring, 456);
    assert(pcm_pop(&ring) == -123);
    assert(pcm_pop(&ring) == 456);
    assert(pcm_pop(&ring) == 0);

    for (size_t i = 0; i < PCM_CAPACITY + 17; ++i) {
        pcm_push(&ring, (int16_t)i);
    }
    assert(ring.count == PCM_CAPACITY);
    for (size_t i = 17; i < PCM_CAPACITY + 17; ++i) {
        assert(pcm_pop(&ring) == (int16_t)i);
    }
    pcm_push(&ring, 123);
    pcm_clear(&ring);
    assert(pcm_pop(&ring) == 0);

    assert(pcm_from_i2s(INT32_MIN) == INT16_MIN);
    assert(pcm_from_i2s(INT32_MAX) == INT16_MAX);
    assert(pcm_from_i2s(-1) == -1);
    assert(pcm_from_i2s(0x12345678) == 0x1234);
    assert(pcm_to_i2s(INT16_MIN, 100) == INT32_MIN);
    assert(pcm_to_i2s(INT16_MAX, 100) == 2147418112);
    assert(pcm_to_i2s(-100, 50) == -3276800);
    assert(pcm_to_i2s(100, 0) == 0);
    assert(pcm_to_i2s(100, 200) == 6553600);
    for (int n = INT16_MIN; n <= INT16_MAX; ++n) {
        uint8_t bytes[2];
        pcm_to_le(bytes, (int16_t)n);
        assert(pcm_from_le(bytes) == n);
        assert(pcm_from_i2s(pcm_to_i2s((int16_t)n, 100)) == n);
    }
    puts("PCM tests passed");
    return 0;
}
