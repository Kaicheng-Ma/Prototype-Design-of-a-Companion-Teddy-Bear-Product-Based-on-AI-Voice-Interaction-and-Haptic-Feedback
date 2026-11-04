/* ESP32-S3 I2S output for the wired speaker amplifier. */
#pragma once

#include <stdint.h>

#include "esp_err.h"

#define SPEAKER_PCM_SAMPLES 320

esp_err_t speaker_output_init(void);
void speaker_output_submit(const uint8_t *pcm_bytes);
void speaker_output_stop(void);
