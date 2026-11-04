/*
 * Merged assistant hardware controller, adapted from the verified Stage 1 code.
 *
 * The voice firmware delivers validated JSON requests here and carries the
 * JSON response in a framed USB message alongside microphone audio.
 *
 * RGB and secondary LEDs retain their tested paths. LEDC controls the L9110S
 * input and MOSFET vibration module; neither GPIO sources motor current.
 */

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "driver/gpio.h"
#include "driver/ledc.h"
#include "driver/rmt_encoder.h"
#include "driver/rmt_tx.h"
#include "esp_err.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "board_config.h"
#include "hardware_control.h"

static char *s_response_buffer = NULL;
static size_t s_response_capacity = 0;

typedef struct {
    bool main_power;
    uint8_t rgb[3];
    uint8_t brightness;
    bool secondary_power;
    bool fan_power;
    uint8_t fan_speed;
    bool vibration_power;
    uint8_t vibration_intensity;
    uint16_t vibration_duration_ms;
} device_state_t;

static device_state_t s_state = {
    .main_power = false,
    .rgb = {255, 255, 255},
    .brightness = 30,
    .secondary_power = false,
    .fan_power = false,
    .fan_speed = 40,
    .vibration_power = false,
    .vibration_intensity = 50,
    .vibration_duration_ms = 0,
};
static rmt_channel_handle_t s_rgb_channel = NULL;
static rmt_encoder_handle_t s_rgb_encoder = NULL;
/* Zero deadline means continuous vibration until an explicit OFF command. */
static int64_t s_vibration_deadline_us = 0;
/* The eccentric motor may not start at a gentle PWM duty from rest. */
#define VIBRATION_START_KICK_US 1000000
#define VIBRATION_SHORT_KICK_US 300000
static int64_t s_vibration_kick_deadline_us = 0;
/* A one-shot pulse diagnoses the wired fan without enabling normal AI use. */
#define FAN_PROBE_DURATION_US 700000
static int64_t s_fan_probe_deadline_us = 0;
/* The low-duty probe drops to 50% after a bounded 400 ms start kick. */
static int64_t s_fan_probe_kick_deadline_us = 0;
static bool s_fan_probe_used = false;
/* A normal fan request is capped on the board even if the host disconnects. */
#define FAN_MAX_RUN_US 30000000
#define FAN_START_KICK_US 400000
/* Wi-Fi plus speaker playback still brownouted at a steady 50% duty.
 * Start and run at the same lower duty to reduce the shared-supply load;
 * retain the board-side 30-second limit and verify real rotation separately. */
#define FAN_START_DUTY_PERCENT 40
static int64_t s_fan_deadline_us = 0;
static int64_t s_fan_kick_deadline_us = 0;

static void add_state(cJSON *response)
{
    /* Report the state actually accepted by the device after each command. */
    cJSON *state = cJSON_AddObjectToObject(response, "state");
    /* Persist the boot cause in every receipt so a motor-induced reset is
     * distinguishable from a legitimate timed shutdown or an OFF command. */
    cJSON_AddNumberToObject(state, "reset_reason", esp_reset_reason());
    cJSON *main = cJSON_AddObjectToObject(state, "main_light");
    cJSON_AddBoolToObject(main, "power", s_state.main_power);
    cJSON_AddNumberToObject(main, "brightness", s_state.brightness);
    int colors[3] = {s_state.rgb[0], s_state.rgb[1], s_state.rgb[2]};
    cJSON_AddItemToObject(main, "rgb", cJSON_CreateIntArray(colors, 3));
    cJSON *secondary = cJSON_AddObjectToObject(state, "secondary_light");
    cJSON_AddBoolToObject(secondary, "power", s_state.secondary_power);
    cJSON *fan = cJSON_AddObjectToObject(state, "fan");
    cJSON_AddBoolToObject(fan, "power", s_state.fan_power);
    cJSON_AddNumberToObject(fan, "speed", s_state.fan_speed);
    cJSON_AddBoolToObject(fan, "hardware_enabled", FAN_MOTOR_CONTROL_ENABLED != 0);
    cJSON *vibration = cJSON_AddObjectToObject(state, "vibration");
    cJSON_AddBoolToObject(vibration, "power", s_state.vibration_power);
    cJSON_AddNumberToObject(vibration, "intensity", s_state.vibration_intensity);
    cJSON_AddNumberToObject(vibration, "duration_ms", s_state.vibration_duration_ms);
    cJSON_AddBoolToObject(vibration, "hardware_enabled", VIBRATION_WIRING_VERIFIED != 0);
}

static esp_err_t set_pwm(ledc_channel_t channel, bool power, uint8_t percent)
{
    /* Both motor inputs use a 10-bit, 1 kHz PWM timer and boot at zero duty. */
    uint32_t duty = power ? (uint32_t)percent * 1023 / 100 : 0;
    esp_err_t result = ledc_set_duty(LEDC_LOW_SPEED_MODE, channel, duty);
    return result == ESP_OK ? ledc_update_duty(LEDC_LOW_SPEED_MODE, channel) : result;
}

static void send_response(int request_id, bool ok, const char *message)
{
    /* Return the accepted state to the USB transport without writing to stdout. */
    cJSON *response = cJSON_CreateObject();
    if (response == NULL) {
        return;
    }
    cJSON_AddNumberToObject(response, "id", request_id);
    cJSON_AddBoolToObject(response, "ok", ok);
    cJSON_AddStringToObject(response, ok ? "message" : "error", message);
    add_state(response);
    char *encoded = cJSON_PrintUnformatted(response);
    if (encoded != NULL) {
        size_t length = strlen(encoded);
        if (s_response_buffer != NULL && length < s_response_capacity) {
            memcpy(s_response_buffer, encoded, length + 1);
        }
        cJSON_free(encoded);
    }
    cJSON_Delete(response);
}

static esp_err_t write_main_led(const device_state_t *next)
{
    /* Keep the Stage 1 GRB byte encoder: direct optical tests showed correct
     * colors when a frame latched, while a one-off frame sometimes left D3
     * unchanged. Resend the same frame with a low idle interval so a missed
     * first latch does not make an on/off command appear to be ignored.
     */
    uint8_t grb[3] = {0, 0, 0};
    if (next->main_power) {
        grb[0] = (uint16_t)next->rgb[1] * next->brightness / 100;
        grb[1] = (uint16_t)next->rgb[0] * next->brightness / 100;
        grb[2] = (uint16_t)next->rgb[2] * next->brightness / 100;
    }
    const rmt_transmit_config_t tx_config = {.loop_count = 0};
    esp_err_t result = ESP_OK;
    for (int frame = 0; frame < 3; ++frame) {
        result = rmt_transmit(s_rgb_channel, s_rgb_encoder,
                              grb, sizeof(grb), &tx_config);
        if (result != ESP_OK) {
            break;
        }
        result = rmt_tx_wait_all_done(s_rgb_channel, pdMS_TO_TICKS(100));
        if (result != ESP_OK) {
            break;
        }
        if (frame < 2) {
            /* At least one RTOS tick exceeds the pixel's reset/latch time. */
            vTaskDelay(pdMS_TO_TICKS(2) + 1);
        }
    }
    return result;
}

static void initialize_hardware(void)
{
    /* Restore the original Stage 1 RMT encoder and timing for comparison. */
    const rmt_tx_channel_config_t channel_config = {
        .gpio_num = STAGE1_MAIN_RGB_GPIO,
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = 10000000,
        .mem_block_symbols = 64,
        .trans_queue_depth = 1,
    };
    const rmt_bytes_encoder_config_t encoder_config = {
        .bit0 = {.level0 = 1, .duration0 = 3, .level1 = 0, .duration1 = 9},
        .bit1 = {.level0 = 1, .duration0 = 9, .level1 = 0, .duration1 = 3},
        .flags.msb_first = 1,
    };
    ESP_ERROR_CHECK(rmt_new_tx_channel(&channel_config, &s_rgb_channel));
    ESP_ERROR_CHECK(rmt_new_bytes_encoder(&encoder_config, &s_rgb_encoder));
    ESP_ERROR_CHECK(rmt_enable(s_rgb_channel));
    ESP_ERROR_CHECK(write_main_led(&s_state));

    /* The secondary LED requires a series resistor in its external circuit. */
    const gpio_config_t secondary_config = {
        .pin_bit_mask = 1ULL << STAGE1_SECONDARY_LED_GPIO,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&secondary_config));
    ESP_ERROR_CHECK(gpio_set_level(STAGE1_SECONDARY_LED_GPIO, 0));

    /* Hold L9110S INB low before configuring INA. Normal fan requests now use
     * the bounded start and run profile rather than the earlier unsafe duty. */
    const gpio_config_t motor_direction_config = {
        .pin_bit_mask = 1ULL << FAN_INB_GPIO,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&motor_direction_config));
    ESP_ERROR_CHECK(gpio_set_level(FAN_INB_GPIO, 0));
    const ledc_timer_config_t pwm_timer = {
        .speed_mode = LEDC_LOW_SPEED_MODE,
        .duty_resolution = LEDC_TIMER_10_BIT,
        .timer_num = LEDC_TIMER_0,
        .freq_hz = 1000,
        .clk_cfg = LEDC_AUTO_CLK,
    };
    ESP_ERROR_CHECK(ledc_timer_config(&pwm_timer));
    const ledc_channel_config_t fan_channel = {
        .speed_mode = LEDC_LOW_SPEED_MODE, .channel = LEDC_CHANNEL_0,
        .timer_sel = LEDC_TIMER_0, .intr_type = LEDC_INTR_DISABLE,
        .gpio_num = STAGE1_FAN_CONTROL_GPIO, .duty = 0, .hpoint = 0,
    };
    const ledc_channel_config_t vibration_channel = {
        .speed_mode = LEDC_LOW_SPEED_MODE, .channel = LEDC_CHANNEL_1,
        .timer_sel = LEDC_TIMER_0, .intr_type = LEDC_INTR_DISABLE,
        .gpio_num = VIBRATION_CONTROL_GPIO, .duty = 0, .hpoint = 0,
    };
    ESP_ERROR_CHECK(ledc_channel_config(&fan_channel));
    ESP_ERROR_CHECK(ledc_channel_config(&vibration_channel));
}

static bool get_percent(const cJSON *request, const char *key, uint8_t *value)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(request, key);
    if (item == NULL) return true;
    if (!cJSON_IsNumber(item) || item->valuedouble != item->valueint ||
        item->valueint < 1 || item->valueint > 100) return false;
    *value = (uint8_t)item->valueint;
    return true;
}

static bool get_optional_bool(const cJSON *request, const char *key, bool *value)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(request, key);
    if (item == NULL) {
        return true;
    }
    if (!cJSON_IsBool(item)) {
        return false;
    }
    *value = cJSON_IsTrue(item);
    return true;
}

static bool parse_rgb(const cJSON *request, uint8_t rgb[3])
{
    const cJSON *array = cJSON_GetObjectItemCaseSensitive(request, "rgb");
    if (array == NULL) {
        return true;
    }
    if (!cJSON_IsArray(array) || cJSON_GetArraySize(array) != 3) {
        return false;
    }
    for (int i = 0; i < 3; ++i) {
        const cJSON *item = cJSON_GetArrayItem(array, i);
        if (!cJSON_IsNumber(item) || item->valuedouble != item->valueint ||
            item->valueint < 0 || item->valueint > 255) {
            return false;
        }
        rgb[i] = item->valueint;
    }
    return true;
}

static void process_command(const char *line)
{
    /* Validate all arguments before touching GPIOs or committing state. */
    cJSON *request = cJSON_Parse(line);
    if (request == NULL || !cJSON_IsObject(request)) {
        send_response(0, false, "Invalid JSON object");
        cJSON_Delete(request);
        return;
    }
    const cJSON *id = cJSON_GetObjectItemCaseSensitive(request, "id");
    const cJSON *cmd = cJSON_GetObjectItemCaseSensitive(request, "cmd");
    if (!cJSON_IsNumber(id) || id->valuedouble != id->valueint ||
        id->valueint < 1 || !cJSON_IsString(cmd)) {
        send_response(0, false, "Expected a positive integer id and string cmd");
        cJSON_Delete(request);
        return;
    }
    int request_id = id->valueint;
    const char *name = cmd->valuestring;

    if (strcmp(name, "hello") == 0 || strcmp(name, "state") == 0 || strcmp(name, "ping") == 0) {
        send_response(request_id, true, "Stage 1 device ready");
    } else if (strcmp(name, "main") == 0) {
        device_state_t next = s_state;
        const cJSON *brightness = cJSON_GetObjectItemCaseSensitive(request, "brightness");
        if (!get_optional_bool(request, "power", &next.main_power) ||
            !parse_rgb(request, next.rgb) ||
            (brightness != NULL && (!cJSON_IsNumber(brightness) ||
             brightness->valuedouble != brightness->valueint ||
             brightness->valueint < 0 || brightness->valueint > 100))) {
            send_response(request_id, false, "Invalid main-light arguments");
        } else {
            if (brightness != NULL) {
                if (brightness->valueint == 0) {
                    next.main_power = false;
                } else {
                    next.brightness = brightness->valueint;
                }
            }
            esp_err_t status = write_main_led(&next);
            if (status == ESP_OK) {
                s_state = next;
                send_response(request_id, true, "Main light updated");
            } else {
                send_response(request_id, false, esp_err_to_name(status));
            }
        }
    } else if (strcmp(name, "secondary") == 0) {
        const cJSON *power = cJSON_GetObjectItemCaseSensitive(request, "power");
        if (!cJSON_IsBool(power)) {
            send_response(request_id, false, "Expected boolean power");
        } else {
            bool next_power = cJSON_IsTrue(power);
            esp_err_t status = gpio_set_level(STAGE1_SECONDARY_LED_GPIO, next_power ? 1 : 0);
            if (status == ESP_OK) {
                s_state.secondary_power = next_power;
                send_response(request_id, true, "Secondary light updated");
            } else {
                send_response(request_id, false, esp_err_to_name(status));
            }
        }
    } else if (strcmp(name, "fan") == 0) {
        const cJSON *power = cJSON_GetObjectItemCaseSensitive(request, "power");
        uint8_t speed = s_state.fan_speed;
        if (!cJSON_IsBool(power) || !get_percent(request, "speed", &speed)) {
            send_response(request_id, false, "Expected boolean power and speed 1-100");
        } else if (cJSON_IsTrue(power) && !FAN_MOTOR_CONTROL_ENABLED) {
            send_response(request_id, false, "Fan control is disabled");
        } else {
            bool next_power = cJSON_IsTrue(power);
            bool start_from_rest = next_power && !s_state.fan_power;
            /* Ignore requested speeds; a second bounded hardware trial uses
             * 40% after Wi-Fi plus speaker playback brownouted at 50%. */
            speed = 40;
            esp_err_t status = set_pwm(LEDC_CHANNEL_0, next_power,
                                       start_from_rest ? FAN_START_DUTY_PERCENT : speed);
            if (status == ESP_OK) {
                int64_t now_us = esp_timer_get_time();
                s_state.fan_power = next_power;
                s_state.fan_speed = speed;
                /* An explicit OFF must also cancel any diagnostic kick so a
                 * delayed probe callback cannot restart the motor. */
                if (!next_power) {
                    s_fan_probe_deadline_us = 0;
                    s_fan_probe_kick_deadline_us = 0;
                }
                s_fan_deadline_us = next_power ? now_us + FAN_MAX_RUN_US : 0;
                s_fan_kick_deadline_us = start_from_rest &&
                    FAN_START_DUTY_PERCENT != speed ?
                    now_us + FAN_START_KICK_US : 0;
                send_response(request_id, true,
                              next_power ? "Fan on at fixed 40% (30-second maximum)" :
                                           "Fan off");
            } else {
                send_response(request_id, false, esp_err_to_name(status));
            }
        }
    } else if (strcmp(name, "fan_probe") == 0) {
        /* The limited probe is available only through a direct serial command.
         * It cannot be selected by the AI component pool, cannot be repeated
         * in the same boot, and shuts off on the ESP even if the PC disappears. */
        const cJSON *duration = cJSON_GetObjectItemCaseSensitive(request, "duration_ms");
        if (duration != NULL && (!cJSON_IsNumber(duration) ||
                duration->valuedouble != duration->valueint ||
                duration->valueint < 700 || duration->valueint > 1500)) {
            send_response(request_id, false, "fan_probe duration_ms must be 700-1500");
        } else if (FAN_MOTOR_CONTROL_ENABLED || s_fan_probe_used) {
            send_response(request_id, false, "Fan probe unavailable or already used");
        } else {
            s_fan_probe_used = true;
            esp_err_t status = set_pwm(LEDC_CHANNEL_0, true, 100);
            if (status == ESP_OK) {
                s_state.fan_power = true;
                s_fan_probe_deadline_us = esp_timer_get_time() +
                    (duration != NULL ? (int64_t)duration->valueint * 1000 :
                     FAN_PROBE_DURATION_US);
                send_response(request_id, true, "One-time fan diagnostic pulse started");
            } else {
                send_response(request_id, false, esp_err_to_name(status));
            }
        }
    } else if (strcmp(name, "fan_probe_low") == 0 ||
               strcmp(name, "fan_probe_batch") == 0) {
        /* Diagnose the shared-supply load with both I2S peripherals active.
         * The batch variant is capped at 30 seconds and remains separate
         * from AI fan ON; only one probe can run per board boot. */
        bool batch = strcmp(name, "fan_probe_batch") == 0;
        if (FAN_MOTOR_CONTROL_ENABLED || s_fan_probe_used) {
            send_response(request_id, false, "Fan probe unavailable or already used");
        } else {
            s_fan_probe_used = true;
            esp_err_t status = set_pwm(LEDC_CHANNEL_0, true, 100);
            if (status == ESP_OK) {
                int64_t now_us = esp_timer_get_time();
                s_state.fan_power = true;
                s_state.fan_speed = 50;
                s_fan_probe_kick_deadline_us = now_us + 400000;
                s_fan_probe_deadline_us = now_us +
                    (batch ? 30000000 : 5400000);
                send_response(request_id, true, batch ?
                              "One-time fan batch probe: 400 ms start, 30 s total" :
                              "One-time fan low-duty probe: 400 ms start, 5 s at 50%");
            } else {
                send_response(request_id, false, esp_err_to_name(status));
            }
        }
    } else if (strcmp(name, "vibration") == 0) {
        const cJSON *power = cJSON_GetObjectItemCaseSensitive(request, "power");
        const cJSON *duration = cJSON_GetObjectItemCaseSensitive(request, "duration_ms");
        uint8_t intensity = s_state.vibration_intensity;
        if (!cJSON_IsBool(power) || !get_percent(request, "intensity", &intensity)) {
            send_response(request_id, false, "Expected boolean power and intensity 1-100");
        } else if (duration != NULL && (!cJSON_IsTrue(power) ||
                   !cJSON_IsNumber(duration) ||
                   duration->valuedouble != duration->valueint ||
                   duration->valueint < 100 || duration->valueint > 30000)) {
            send_response(request_id, false, "duration_ms requires power=true and 100-30000 ms");
        } else if (cJSON_IsTrue(power) && !VIBRATION_WIRING_VERIFIED) {
            send_response(request_id, false, "Vibration module wiring is not verified");
        } else {
            bool next_power = cJSON_IsTrue(power);
            bool start_from_rest = next_power && !s_state.vibration_power;
            /* A one-second full-duty kick reliably starts a continuous or
             * long gentle vibration before applying the requested duty.
             * Short pulses keep the former brief kick within their timer. */
            esp_err_t status = set_pwm(LEDC_CHANNEL_1, next_power,
                                       start_from_rest ? 100 : intensity);
            if (status == ESP_OK) {
                int64_t now_us = esp_timer_get_time();
                s_state.vibration_power = next_power;
                s_state.vibration_intensity = intensity;
                /* A specified duration is device timed; omitted duration
                 * intentionally means latched ON until a later OFF request. */
                s_state.vibration_duration_ms = duration != NULL ? duration->valueint : 0;
                s_vibration_deadline_us = duration != NULL ?
                    now_us + (int64_t)duration->valueint * 1000 : 0;
                int64_t kick_us = duration != NULL && duration->valueint <= 1000 ?
                    VIBRATION_SHORT_KICK_US : VIBRATION_START_KICK_US;
                s_vibration_kick_deadline_us = start_from_rest && intensity < 100 ?
                    now_us + kick_us : 0;
                send_response(request_id, true,
                              next_power ? "Vibration started" : "Vibration stopped");
            } else {
                send_response(request_id, false, esp_err_to_name(status));
            }
        }
    } else {
        send_response(request_id, false, "Unknown command");
    }
    cJSON_Delete(request);
}

void hardware_control_init(void)
{
    /* Put every available output in a known off state before audio starts. */
    initialize_hardware();
}

void hardware_control_all_off(void)
{
    /* The button must stop latched vibration and bounded fan runs without
     * waiting for a host reply. Keep user-selected color and speed settings. */
    s_fan_probe_deadline_us = 0;
    s_fan_probe_kick_deadline_us = 0;
    s_fan_deadline_us = 0;
    s_fan_kick_deadline_us = 0;
    s_vibration_deadline_us = 0;
    s_vibration_kick_deadline_us = 0;
    s_state.main_power = false;
    s_state.secondary_power = false;
    s_state.fan_power = false;
    s_state.vibration_power = false;
    s_state.vibration_duration_ms = 0;
    ESP_ERROR_CHECK(set_pwm(LEDC_CHANNEL_0, false, 0));
    ESP_ERROR_CHECK(set_pwm(LEDC_CHANNEL_1, false, 0));
    ESP_ERROR_CHECK(gpio_set_level(STAGE1_SECONDARY_LED_GPIO, 0));
    ESP_ERROR_CHECK(write_main_led(&s_state));
}

void hardware_control_poll(void)
{
    /* Fan runs stop after at most 30 seconds. Timed vibration stops on the
     * board; continuous vibration stops through power=false or reset. */
    int64_t now_us = esp_timer_get_time();
    if (s_fan_probe_deadline_us != 0 && now_us >= s_fan_probe_deadline_us) {
        ESP_ERROR_CHECK(set_pwm(LEDC_CHANNEL_0, false, 0));
        s_state.fan_power = false;
        s_fan_probe_deadline_us = 0;
        s_fan_probe_kick_deadline_us = 0;
    } else if (s_fan_probe_kick_deadline_us != 0 &&
               now_us >= s_fan_probe_kick_deadline_us) {
        ESP_ERROR_CHECK(set_pwm(LEDC_CHANNEL_0, true, 50));
        s_fan_probe_kick_deadline_us = 0;
    }
    if (s_fan_deadline_us != 0 && now_us >= s_fan_deadline_us) {
        ESP_ERROR_CHECK(set_pwm(LEDC_CHANNEL_0, false, 0));
        s_state.fan_power = false;
        s_fan_deadline_us = 0;
        s_fan_kick_deadline_us = 0;
    } else if (s_fan_kick_deadline_us != 0 &&
               now_us >= s_fan_kick_deadline_us) {
        ESP_ERROR_CHECK(set_pwm(LEDC_CHANNEL_0, true, s_state.fan_speed));
        s_fan_kick_deadline_us = 0;
    }
    if (s_vibration_deadline_us != 0 && now_us >= s_vibration_deadline_us) {
        ESP_ERROR_CHECK(set_pwm(LEDC_CHANNEL_1, false, 0));
        s_state.vibration_power = false;
        s_state.vibration_duration_ms = 0;
        s_vibration_deadline_us = 0;
        s_vibration_kick_deadline_us = 0;
    } else if (s_vibration_kick_deadline_us != 0 &&
               now_us >= s_vibration_kick_deadline_us) {
        /* Restore the validated requested duty after the startup kick. */
        ESP_ERROR_CHECK(set_pwm(LEDC_CHANNEL_1, true, s_state.vibration_intensity));
        s_vibration_kick_deadline_us = 0;
    }
}

bool hardware_control_handle(const char *request, char *response, size_t capacity)
{
    /* Main task is the sole caller, so this small response buffer is not shared. */
    if (request == NULL || response == NULL || capacity == 0) {
        return false;
    }
    response[0] = '\0';
    s_response_buffer = response;
    s_response_capacity = capacity;
    process_command(request);
    s_response_buffer = NULL;
    s_response_capacity = 0;
    return response[0] != '\0';
}
