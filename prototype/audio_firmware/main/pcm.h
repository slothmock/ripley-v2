#pragma once
#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>

/* Fixed-capacity mono PCM ring. Caller must serialize all accesses. */
#define PCM_CAPACITY 1920u
typedef struct {
    int16_t samples[PCM_CAPACITY];
    size_t head;
    size_t count;
} pcm_ring_t;

void pcm_clear(pcm_ring_t *ring);
void pcm_push(pcm_ring_t *ring, int16_t sample);
int16_t pcm_pop(pcm_ring_t *ring);
int16_t pcm_from_i2s(int32_t slot);
int32_t pcm_to_i2s(int16_t sample, unsigned volume_percent);
int16_t pcm_from_le(const uint8_t *src);
void pcm_to_le(uint8_t *dst, int16_t sample);
