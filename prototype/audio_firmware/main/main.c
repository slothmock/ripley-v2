#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include "sdkconfig.h"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "esp_err.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "usb_device_uac.h"
#include "pcm.h"

#define BCLK_PIN GPIO_NUM_4
#define WS_PIN GPIO_NUM_5
#define MIC_DATA_PIN GPIO_NUM_6
#define SPEAKER_DATA_PIN GPIO_NUM_7
#define MUTE_PIN GPIO_NUM_9
#define SAMPLE_RATE 48000
#define BLOCK_FRAMES 240 /* 5 ms */
#define GATE_TAIL_MS 250
#define MAX_VOLUME 75u

_Static_assert(CONFIG_UAC_SAMPLE_RATE == SAMPLE_RATE, "USB and I2S rate must agree");
_Static_assert(CONFIG_UAC_MIC_CHANNEL_NUM == 1, "Mono microphone required");
_Static_assert(CONFIG_UAC_SPEAKER_CHANNEL_NUM == 1, "Mono speaker required");
_Static_assert(CONFIG_UAC_BYTES_PER_SAMPLE == 2, "USB PCM must be 16 bit");

static const char *TAG = "ripley_audio";
static i2s_chan_handle_t tx;
static i2s_chan_handle_t rx;
static portMUX_TYPE lock = portMUX_INITIALIZER_UNLOCKED;
static pcm_ring_t mic;
static pcm_ring_t speaker;
static bool speaker_muted;
static unsigned volume = 30;
static bool gate_active;
static TickType_t last_audible;

/* Call with lock held. Active-low switch is a firmware mute, not an
 * electrical disconnect; open/unwired means normal capture. */
static bool capture_muted(TickType_t now)
{
    if (gate_active &&
        (TickType_t)(now - last_audible) >= pdMS_TO_TICKS(GATE_TAIL_MS)) {
        gate_active = false;
    }
    return gate_active || gpio_get_level(MUTE_PIN) == 0;
}

/* USB callbacks run in task context. No I2S calls, allocation or waits here. */
static esp_err_t usb_play(uint8_t *buf, size_t len, void *ctx)
{
    (void)ctx;
    if (len % 2) {
        return ESP_ERR_INVALID_SIZE;
    }
    portENTER_CRITICAL(&lock);
    if (!speaker_muted) {
        /* Keep the last bounded window even if a host delivers a large burst. */
        if (len > PCM_CAPACITY * 2) {
            buf += len - PCM_CAPACITY * 2;
            len = PCM_CAPACITY * 2;
        }
        for (size_t i = 0; i < len; i += 2) {
            pcm_push(&speaker, pcm_from_le(buf + i));
        }
    }
    portEXIT_CRITICAL(&lock);
    return ESP_OK;
}

static esp_err_t usb_record(uint8_t *buf, size_t len, size_t *bytes_read, void *ctx)
{
    (void)ctx;
    *bytes_read = 0;
    if (len % 2) {
        memset(buf, 0, len);
        return ESP_ERR_INVALID_SIZE;
    }
    memset(buf, 0, len);
    portENTER_CRITICAL(&lock);
    if (capture_muted(xTaskGetTickCount())) {
        pcm_clear(&mic);
    } else {
        size_t available = len / 2;
        if (available > mic.count) {
            available = mic.count;
        }
        for (size_t i = 0; i < available; ++i) {
            pcm_to_le(buf + 2 * i, pcm_pop(&mic));
        }
    }
    portEXIT_CRITICAL(&lock);
    *bytes_read = len; /* USB cadence stays constant; underruns are silence. */
    return ESP_OK;
}

static void usb_mute(uint32_t mute, void *ctx)
{
    (void)ctx;
    portENTER_CRITICAL(&lock);
    speaker_muted = mute != 0;
    if (speaker_muted) {
        pcm_clear(&speaker);
    }
    portEXIT_CRITICAL(&lock);
}

static void usb_volume(uint32_t percent, void *ctx)
{
    (void)ctx;
    portENTER_CRITICAL(&lock);
    volume = percent > MAX_VOLUME ? MAX_VOLUME : percent;
    portEXIT_CRITICAL(&lock);
}

static void capture_task(void *arg)
{
    (void)arg;
    int32_t slots[BLOCK_FRAMES * 2];
    for (;;) {
        size_t received = 0;
        esp_err_t result = i2s_channel_read(rx, slots, sizeof(slots), &received, 30);
        portENTER_CRITICAL(&lock);
        if (capture_muted(xTaskGetTickCount()) || result != ESP_OK) {
            pcm_clear(&mic);
        } else {
            /* L/R on INMP441 is grounded: only the left slot is valid. */
            for (size_t i = 0; i < received / (2 * sizeof(int32_t)); ++i) {
                pcm_push(&mic, pcm_from_i2s(slots[2 * i]));
            }
        }
        portEXIT_CRITICAL(&lock);
        if (result != ESP_OK) {
            vTaskDelay(1);
        }
    }
}

static void playback_task(void *arg)
{
    (void)arg;
    int32_t slots[BLOCK_FRAMES * 2];
    for (;;) {
        bool audible = false;
        portENTER_CRITICAL(&lock);
        for (size_t i = 0; i < BLOCK_FRAMES; ++i) {
            int16_t sample = pcm_pop(&speaker);
            int32_t slot = pcm_to_i2s(sample, speaker_muted ? 0 : volume);
            /* Dual mono: MAX98357A stereo-average mode retains full level. */
            slots[2 * i] = slot;
            slots[2 * i + 1] = slot;
            audible |= slot != 0;
        }
        if (audible) {
            gate_active = true;
            last_audible = xTaskGetTickCount();
            pcm_clear(&mic);
        }
        portEXIT_CRITICAL(&lock);
        size_t written = 0;
        esp_err_t result = i2s_channel_write(tx, slots, sizeof(slots), &written, 30);
        if (result != ESP_OK || written != sizeof(slots)) {
            /* Do not replay late data after a stalled transport. */
            portENTER_CRITICAL(&lock);
            pcm_clear(&speaker);
            portEXIT_CRITICAL(&lock);
            vTaskDelay(1);
        }
    }
}

static void init_i2s(void)
{
    i2s_chan_config_t channels = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    channels.dma_desc_num = 4;
    channels.dma_frame_num = BLOCK_FRAMES;
    channels.auto_clear = true; /* Silence on TX DMA underrun. */
    ESP_ERROR_CHECK(i2s_new_channel(&channels, &tx, &rx));
    i2s_std_config_t config = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT,
                                                     I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = BCLK_PIN,
            .ws = WS_PIN,
            .dout = SPEAKER_DATA_PIN,
            .din = MIC_DATA_PIN,
            .invert_flags = {0},
        },
    };
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(tx, &config));
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(rx, &config));
    ESP_ERROR_CHECK(i2s_channel_enable(rx));
    ESP_ERROR_CHECK(i2s_channel_enable(tx));
}

void app_main(void)
{
    gpio_config_t mute_switch = {
        .pin_bit_mask = 1ULL << MUTE_PIN,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&mute_switch));
    init_i2s();
    ESP_ERROR_CHECK(xTaskCreate(capture_task, "capture", 4096, NULL, 6, NULL) == pdPASS
                    ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(xTaskCreate(playback_task, "playback", 4096, NULL, 6, NULL) == pdPASS
                    ? ESP_OK : ESP_ERR_NO_MEM);

    uac_device_config_t usb = {
        .skip_tinyusb_init = false,
        .output_cb = usb_play,
        .input_cb = usb_record,
        .set_mute_cb = usb_mute,
        .set_volume_cb = usb_volume,
        .cb_ctx = NULL,
    };
    ESP_ERROR_CHECK(uac_device_init(&usb));
    ESP_LOGI(TAG, "USB audio ready: 48 kHz mono PCM, half-duplex capture gate");
}
