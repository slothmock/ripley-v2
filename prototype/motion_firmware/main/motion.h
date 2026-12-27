#pragma once
#include <stdbool.h>
#include <stdint.h>

#define MOTION_MAX_MM_S 80
#define MOTION_MAX_DUTY 250 /* permille */
#define MOTION_TIMEOUT_MS 250
#define MOTION_MAX_STEP_MS 50
#define MOTION_STALL_MS 500
#define MOTION_PITCH_MM 144.0f

enum {
    FAULT_INTERLOCK = 1u<<0, FAULT_BUMPER = 1u<<1,
    FAULT_TIMEOUT = 1u<<2, FAULT_ENCODER = 1u<<3,
    FAULT_STALL = 1u<<4, FAULT_OVERSPEED = 1u<<5,
    FAULT_TIMING = 1u<<6, FAULT_DRIVER = 1u<<7,
    FAULT_WRONG_DIR = 1u<<8, FAULT_SERIAL = 1u<<9
};
typedef struct {
    bool permit, arm_switch, bumpers_clear, encoders_ok;
    int32_t delta[2];
} motion_inputs_t;
typedef struct {
    float ramp, integral, speed;
    uint32_t stalled_ms, wrong_ms;
    int target, output;
} wheel_state_t;
typedef struct {
    bool armed, enabled, seq_seen, arm_released;
    uint32_t faults, last_command_ms, seq;
    unsigned counts_per_rev;
    wheel_state_t wheel[2];
} motion_t;

void motion_init(motion_t *m, bool enabled, unsigned counts_per_rev);
void motion_disarm(motion_t *m);
void motion_fault(motion_t *m, uint32_t faults);
bool motion_reset(motion_t *m, motion_inputs_t in);
bool motion_arm(motion_t *m, motion_inputs_t in, uint32_t now);
bool motion_drive(motion_t *m, uint32_t seq, int left, int right, uint32_t now);
void motion_step(motion_t *m, motion_inputs_t in, uint32_t now, uint32_t dt);
