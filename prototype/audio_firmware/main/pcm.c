#include "pcm.h"

void pcm_clear(pcm_ring_t *ring)
{
    ring->head = 0;
    ring->count = 0;
}

void pcm_push(pcm_ring_t *ring, int16_t sample)
{
    if (ring->count == PCM_CAPACITY) {
        /* Prefer recent audio over increasing latency. */
        ring->head = (ring->head + 1) % PCM_CAPACITY;
        --ring->count;
    }
    ring->samples[(ring->head + ring->count) % PCM_CAPACITY] = sample;
    ++ring->count;
}

int16_t pcm_pop(pcm_ring_t *ring)
{
    if (!ring->count) {
        return 0;
    }
    int16_t sample = ring->samples[ring->head];
    ring->head = (ring->head + 1) % PCM_CAPACITY;
    --ring->count;
    return sample;
}

static int16_t signed16(uint16_t bits)
{
    return (int16_t)((int32_t)bits - (bits >= 0x8000u ? 65536 : 0));
}

int16_t pcm_from_i2s(int32_t slot)
{
    /* INMP441 24-bit signed data is MSB aligned in a 32-bit I2S slot.
     * Keep the upper 16 bits; do not apply an unbounded microphone gain. */
    return signed16((uint16_t)((uint32_t)slot >> 16));
}

int32_t pcm_to_i2s(int16_t sample, unsigned volume_percent)
{
    if (volume_percent > 100) {
        volume_percent = 100;
    }
    int32_t scaled = (int32_t)sample * (int32_t)volume_percent / 100;
    return scaled * INT32_C(65536);
}

int16_t pcm_from_le(const uint8_t *src)
{
    return signed16((uint16_t)(src[0] | ((uint16_t)src[1] << 8)));
}

void pcm_to_le(uint8_t *dst, int16_t sample)
{
    uint16_t bits = (uint16_t)sample;
    dst[0] = (uint8_t)bits;
    dst[1] = (uint8_t)(bits >> 8);
}
