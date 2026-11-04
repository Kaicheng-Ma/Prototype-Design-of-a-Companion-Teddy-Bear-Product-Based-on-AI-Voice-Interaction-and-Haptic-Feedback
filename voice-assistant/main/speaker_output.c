/*
 * Keep I2S0 continuously fed for the wired external I2S amplifier.
 *
 * Audio from the PC is PCM16 mono at 16 kHz. The microphone owns I2S1; this
 * module owns I2S0 and sends duplicate samples into both output slots. Silence
 * is transmitted between replies so a DMA underrun cannot repeat the last
 * speech samples, a behavior found in the standalone speaker smoke test.
 */

#include <string.h>

#include "driver/i2s_std.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "speaker_output.h"

#define SPEAKER_DIN_GPIO GPIO_NUM_7
#define SPEAKER_BCLK_GPIO GPIO_NUM_15
#define SPEAKER_LRC_GPIO GPIO_NUM_16
#define SPEAKER_QUEUE_FRAMES 12

typedef struct {
    int16_t samples[SPEAKER_PCM_SAMPLES];
} speaker_frame_t;

static i2s_chan_handle_t s_tx = NULL;
static QueueHandle_t s_audio_queue = NULL;
static volatile uint32_t s_stop_generation = 0;

static void speaker_task(void *argument)
{
    (void)argument;
    speaker_frame_t frame;
    int16_t stereo[SPEAKER_PCM_SAMPLES * 2];
    while (true) {
        /* Never leave the I2S DMA unfilled: an empty TX stream repeats sound. */
        if (xQueueReceive(s_audio_queue, &frame, 0) != pdTRUE) {
            memset(&frame, 0, sizeof(frame));
        }
        uint32_t generation = s_stop_generation;
        for (size_t i = 0; i < SPEAKER_PCM_SAMPLES; ++i) {
            stereo[i * 2] = frame.samples[i];
            stereo[i * 2 + 1] = frame.samples[i];
        }
        if (generation != s_stop_generation) {
            memset(stereo, 0, sizeof(stereo));
        }
        size_t written = 0;
        i2s_channel_write(s_tx, stereo, sizeof(stereo), &written, pdMS_TO_TICKS(1000));
    }
}

esp_err_t speaker_output_init(void)
{
    /* Tested speaker wiring: GPIO7 data, GPIO15 clock, GPIO16 LRCK. */
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    channel.dma_desc_num = 6;
    channel.dma_frame_num = SPEAKER_PCM_SAMPLES;
    esp_err_t status = i2s_new_channel(&channel, &s_tx, NULL);
    if (status != ESP_OK) {
        return status;
    }
    i2s_std_config_t standard = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(16000),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                                                        I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = SPEAKER_BCLK_GPIO,
            .ws = SPEAKER_LRC_GPIO,
            .dout = SPEAKER_DIN_GPIO,
            .din = I2S_GPIO_UNUSED,
        },
    };
    standard.slot_cfg.slot_mask = I2S_STD_SLOT_BOTH;
    status = i2s_channel_init_std_mode(s_tx, &standard);
    if (status == ESP_OK) {
        status = i2s_channel_enable(s_tx);
    }
    if (status != ESP_OK) {
        return status;
    }
    s_audio_queue = xQueueCreate(SPEAKER_QUEUE_FRAMES, sizeof(speaker_frame_t));
    if (s_audio_queue == NULL) {
        return ESP_ERR_NO_MEM;
    }
    return xTaskCreate(speaker_task, "speaker_i2s", 3072, NULL, 5, NULL) == pdPASS
               ? ESP_OK : ESP_ERR_NO_MEM;
}

void speaker_output_submit(const uint8_t *pcm_bytes)
{
    /* A bounded queue absorbs USB jitter while I2S plays each 20 ms frame. */
    speaker_frame_t frame;
    memcpy(frame.samples, pcm_bytes, sizeof(frame.samples));
    xQueueSend(s_audio_queue, &frame, pdMS_TO_TICKS(100));
}

void speaker_output_stop(void)
{
    /* Interrupt pending speech promptly; the I2S task continues with zeroes. */
    ++s_stop_generation;
    xQueueReset(s_audio_queue);
}
