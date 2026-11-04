/*
 * Voice and hardware assistant ESP32-S3 firmware.
 *
 * The INMP441 is sampled continuously after the host sends 'S'. The PC uses
 * voice activity detection to separate English utterances without a button.
 * COBS-delimited USB or optional local TCP frames carry a version, type,
 * sequence, length and CRC32
 * so the PC can reject damaged audio. 'P' pauses streaming and 'H' requests
 * a fresh HELLO. The microphone remains live during cloud calls and replies.
 *
 * Control JSON travels back over the active connection while audio streams.
 * The PC can detect "Hi ESP" offline from the same PCM before cloud requests.
 * Cloud calls remain on the PC; the motor uses its tested driver and board-side
 * runtime limit. OLED eyes are optional and do not enter the AI action pool.
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "hardware_control.h"
#include "speaker_output.h"
#include "face_display.h"
#include "wifi_transport.h"

#define MIC_RATE_HZ 16000U
#define MIC_SAMPLES_PER_FRAME 320U
#define MAX_PCM_BYTES (MIC_SAMPLES_PER_FRAME * 2U)
#define FRAME_HEADER_BYTES 6U
#define FRAME_CRC_BYTES 4U
#define FRAME_RAW_CAPACITY (FRAME_HEADER_BYTES + MAX_PCM_BYTES + FRAME_CRC_BYTES)
#define FRAME_ENCODED_CAPACITY (FRAME_RAW_CAPACITY + FRAME_RAW_CAPACITY / 254U + 3U)
#define HELLO_INTERVAL_MS 2000U

#define MIC_WS_GPIO GPIO_NUM_4
#define MIC_BCLK_GPIO GPIO_NUM_5
#define MIC_DATA_GPIO GPIO_NUM_6
#define D1_BLUE_GPIO GPIO_NUM_35
#define ASSISTANT_BUTTON_GPIO GPIO_NUM_13
#define BUTTON_DEBOUNCE_US 50000
enum frame_type {
    FRAME_HELLO = 1,
    FRAME_AUDIO_START = 2,
    FRAME_AUDIO_DATA = 3,
    FRAME_AUDIO_END = 4,
    FRAME_ERROR = 5,
    FRAME_CONTROL_RESULT = 6,
    FRAME_TRANSPORT_RESULT = 8,
    FRAME_ASSISTANT_MODE = 9,
};

typedef struct {
    char kind;
    char json[HARDWARE_CONTROL_REQUEST_MAX];
} host_command_t;

static uint8_t s_frame_raw[FRAME_RAW_CAPACITY];
static uint8_t s_frame_encoded[FRAME_ENCODED_CAPACITY];
static int32_t s_i2s_samples[MIC_SAMPLES_PER_FRAME];
static uint8_t s_pcm_bytes[MAX_PCM_BYTES];
static i2s_chan_handle_t s_mic_channel = NULL;
static QueueHandle_t s_host_commands = NULL;
static bool s_assistant_enabled = false;
static bool s_stream_requested = false;
/* Host heartbeats distinguish an open assistant session from USB power alone. */
static volatile TickType_t s_last_usb_host_tick;
static volatile TickType_t s_last_wifi_host_tick;
static bool s_button_raw_high = true;
static bool s_button_stable_high = true;
static int64_t s_button_changed_us = 0;

static const char *TAG = "voice_hardware";

static void put_u16(uint8_t *target, uint16_t value)
{
    target[0] = (uint8_t)value;
    target[1] = (uint8_t)(value >> 8);
}

static void put_u32(uint8_t *target, uint32_t value)
{
    target[0] = (uint8_t)value;
    target[1] = (uint8_t)(value >> 8);
    target[2] = (uint8_t)(value >> 16);
    target[3] = (uint8_t)(value >> 24);
}

static uint32_t crc32_feed(uint32_t state, const uint8_t *data, size_t length)
{
    /* Bitwise IEEE CRC32 matches Python zlib.crc32 without a lookup table. */
    for (size_t i = 0; i < length; ++i) {
        state ^= data[i];
        for (unsigned bit = 0; bit < 8; ++bit) {
            state = (state >> 1) ^ ((state & 1U) ? 0xEDB88320U : 0U);
        }
    }
    return state;
}

static size_t cobs_encode(const uint8_t *input, size_t length, uint8_t *output)
{
    /* Zero never appears in the encoded body; one zero byte ends the frame. */
    size_t read_index = 0;
    size_t write_index = 1;
    size_t code_index = 0;
    uint8_t code = 1;
    while (read_index < length) {
        uint8_t value = input[read_index++];
        if (value == 0) {
            output[code_index] = code;
            code_index = write_index++;
            code = 1;
        } else {
            output[write_index++] = value;
            ++code;
            if (code == 0xFF) {
                output[code_index] = code;
                code_index = write_index++;
                code = 1;
            }
        }
    }
    output[code_index] = code;
    return write_index;
}

static bool send_frame(uint8_t type, uint16_t sequence, const uint8_t *payload, uint16_t length)
{
    /* Keep the exact COBS/CRC frame format across USB and local TCP. */
    if (length > MAX_PCM_BYTES) {
        return false;
    }
    s_frame_raw[0] = 2; /* Continuous-stream protocol version. */
    s_frame_raw[1] = type;
    put_u16(s_frame_raw + 2, sequence);
    put_u16(s_frame_raw + 4, length);
    if (length > 0) {
        memcpy(s_frame_raw + FRAME_HEADER_BYTES, payload, length);
    }
    size_t covered = FRAME_HEADER_BYTES + length;
    put_u32(s_frame_raw + covered, ~crc32_feed(0xFFFFFFFFU, s_frame_raw, covered));
    size_t encoded_length = cobs_encode(s_frame_raw, covered + FRAME_CRC_BYTES, s_frame_encoded);
    if (encoded_length + 1 > sizeof(s_frame_encoded)) {
        return false;
    }
    s_frame_encoded[encoded_length] = 0;
    if (wifi_transport_client_connected()) {
        return wifi_transport_write(s_frame_encoded, encoded_length + 1)
               == encoded_length + 1;
    }
    return usb_serial_jtag_write_bytes(s_frame_encoded, encoded_length + 1,
                                       pdMS_TO_TICKS(1000)) == encoded_length + 1;
}

static void send_error(const char *message)
{
    send_frame(FRAME_ERROR, 0, (const uint8_t *)message, (uint16_t)strlen(message));
}

static void initialize_pins(void)
{
    /* D1 blue indicates active listening; Stage 1 control initializes the lights. */
    const gpio_config_t outputs = {
        .pin_bit_mask = 1ULL << D1_BLUE_GPIO,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&outputs));
    ESP_ERROR_CHECK(gpio_set_level(D1_BLUE_GPIO, 1));
    hardware_control_init();
    /* The four-leg momentary switch bridges GPIO13 to GND when pressed. */
    const gpio_config_t button = {
        .pin_bit_mask = 1ULL << ASSISTANT_BUTTON_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&button));
}

static void send_assistant_mode(const char *source)
{
    char response[96];
    int length = snprintf(response, sizeof(response),
        "{\"enabled\":%s,\"source\":\"%s\"}",
        s_assistant_enabled ? "true" : "false", source);
    if (length > 0 && (size_t)length < sizeof(response)) {
        send_frame(FRAME_ASSISTANT_MODE, 0, (const uint8_t *)response, (uint16_t)length);
    }
}

static void set_assistant_mode(bool enabled, const char *source)
{
    /* A board-side switch is effective even during a cloud request or when
     * the PC is disconnected. The host receives the state as a framed event. */
    if (s_assistant_enabled != enabled) {
        s_assistant_enabled = enabled;
        if (!enabled) {
            speaker_output_stop();
            hardware_control_all_off();
            face_display_set(FACE_BLINK);
            ESP_ERROR_CHECK(gpio_set_level(D1_BLUE_GPIO, 1));
        } else {
            face_display_set(FACE_IDLE);
        }
    }
    send_assistant_mode(source);
}

static void poll_assistant_button(void)
{
    /* Edge debounce prevents one press from flipping ON and OFF repeatedly. */
    bool raw_high = gpio_get_level(ASSISTANT_BUTTON_GPIO) != 0;
    int64_t now_us = esp_timer_get_time();
    if (raw_high != s_button_raw_high) {
        s_button_raw_high = raw_high;
        s_button_changed_us = now_us;
    }
    if (raw_high != s_button_stable_high &&
        now_us - s_button_changed_us >= BUTTON_DEBOUNCE_US) {
        s_button_stable_high = raw_high;
        if (!raw_high) {
            set_assistant_mode(!s_assistant_enabled, "button");
        }
    }
}

static esp_err_t initialize_microphone(void)
{
    /* Reuse the verified INMP441 left-slot wiring from hardware diagnostics. */
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    channel.dma_desc_num = 6;
    channel.dma_frame_num = MIC_SAMPLES_PER_FRAME;
    i2s_std_config_t standard = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(MIC_RATE_HZ),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = MIC_BCLK_GPIO,
            .ws = MIC_WS_GPIO,
            .dout = I2S_GPIO_UNUSED,
            .din = MIC_DATA_GPIO,
        },
    };
    standard.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;
    esp_err_t status = i2s_new_channel(&channel, NULL, &s_mic_channel);
    if (status == ESP_OK) {
        status = i2s_channel_init_std_mode(s_mic_channel, &standard);
    }
    if (status == ESP_OK) {
        status = i2s_channel_enable(s_mic_channel);
    }
    return status;
}

static void host_command_task(void *argument)
{
    /* Parse control lines and fixed PCM packets without blocking mic capture. */
    (void)argument;
    host_command_t command = {0};
    uint8_t speaker_pcm[SPEAKER_PCM_SAMPLES * 2];
    size_t speaker_used = 0;
    bool collecting_speaker = false;
    size_t used = 0;
    bool collecting = false;
    bool discarding = false;
    bool collecting_face = false;
    bool wifi_source = false;
    uint32_t wifi_source_generation = 0;
    char collect_kind = 'C';
    while (true) {
        /* One client owns the stream; USB resumes immediately after TCP closes. */
        bool use_wifi = wifi_transport_client_connected();
        uint32_t connection_generation = wifi_transport_client_generation();
        if (use_wifi != wifi_source ||
                (use_wifi && connection_generation != wifi_source_generation)) {
            /* A replacement TCP client needs a fresh parser even when no poll
             * observed the brief gap between the old and new connections. */
            wifi_source = use_wifi;
            wifi_source_generation = connection_generation;
            collecting = false;
            collecting_face = false;
            collecting_speaker = false;
            discarding = false;
            used = 0;
            speaker_output_stop();
        }
        uint8_t values[256];
        int count = use_wifi ? wifi_transport_read(values, sizeof(values)) :
            usb_serial_jtag_read_bytes(values, sizeof(values), pdMS_TO_TICKS(20));
        if (count <= 0) {
            if (use_wifi) {
                vTaskDelay(pdMS_TO_TICKS(2));
            }
            continue;
        }
        for (int index = 0; index < count; ++index) {
            uint8_t value = values[index];
            if (collecting_face) {
                /* E plus one state byte updates only the optional OLED face. */
                command.kind = 'E';
                command.json[0] = (char)value;
                xQueueSend(s_host_commands, &command, pdMS_TO_TICKS(100));
                if (use_wifi) s_last_wifi_host_tick = xTaskGetTickCount();
                else s_last_usb_host_tick = xTaskGetTickCount();
                collecting_face = false;
                continue;
            }
            if (collecting_speaker) {
                speaker_pcm[speaker_used++] = value;
                if (speaker_used == sizeof(speaker_pcm)) {
                    /* Drain stale host PCM while paused without replaying it. */
                    if (s_assistant_enabled) {
                        speaker_output_submit(speaker_pcm);
                    }
                    speaker_used = 0;
                    collecting_speaker = false;
                }
                continue;
            }
            if (discarding) {
                if (value == '\n') {
                    discarding = false;
                }
                continue;
            }
            if (collecting) {
                if (value == '\n') {
                    if (used > 0) {
                        command.json[used] = '\0';
                        command.kind = collect_kind;
                        xQueueSend(s_host_commands, &command, pdMS_TO_TICKS(100));
                        if (use_wifi) s_last_wifi_host_tick = xTaskGetTickCount();
                        else s_last_usb_host_tick = xTaskGetTickCount();
                    }
                    used = 0;
                    collecting = false;
                } else if (value != '\r' && used + 1 < sizeof(command.json)) {
                    command.json[used++] = (char)value;
                } else if (used + 1 >= sizeof(command.json)) {
                    /* Discard through newline so JSON bytes cannot become mode commands. */
                    used = 0;
                    collecting = false;
                    discarding = true;
                }
            } else if (value == 'C' || value == 'W' || value == 'B') {
                collecting = true;
                collect_kind = (char)value;
                used = 0;
            } else if (value == 'A') {
                /* Exactly one 20 ms PCM16 mono frame follows, including zero bytes. */
                collecting_speaker = true;
                speaker_used = 0;
            } else if (value == 'X') {
                speaker_output_stop();
            } else if (value == 'E') {
                collecting_face = true;
            } else if (value == 'S' || value == 'P' || value == 'H' || value == 'K') {
                command.kind = (char)value;
                xQueueSend(s_host_commands, &command, pdMS_TO_TICKS(100));
                if (use_wifi) s_last_wifi_host_tick = xTaskGetTickCount();
                else s_last_usb_host_tick = xTaskGetTickCount();
            }
        }
        /* The microphone publisher runs at the same task priority. */
        taskYIELD();
    }
}

static void send_hello(void)
{
    /* Expose OLED presence in a protocol frame, not a USB console log. */
    char message[160];
    int length = snprintf(message, sizeof(message),
        "VOICE_HARDWARE_READY automatic speech PCM16 16000Hz control-v2 speaker-i2s wifi-optional oled=%s assistant=%s",
        face_display_ready() ? "ready" : "missing",
        s_assistant_enabled ? "on" : "off");
    if (length > 0 && (size_t)length < sizeof(message)) {
        send_frame(FRAME_HELLO, 0, (const uint8_t *)message, (uint16_t)length);
    }
}

void app_main(void)
{
    /* Initialize before sending HELLO; keep microphone failures explicit. */
    setvbuf(stdin, NULL, _IONBF, 0);
    setvbuf(stdout, NULL, _IONBF, 0);
    initialize_pins();
    ESP_LOGI(TAG, "GPIO and main RGB initialized");
    esp_err_t mic_status = initialize_microphone();
    ESP_LOGI(TAG, "Microphone initialization: %s", esp_err_to_name(mic_status));
    /* This separate I2S0 channel drives the now-tested wired amplifier. */
    ESP_ERROR_CHECK(speaker_output_init());
    face_display_init();
    face_display_set(FACE_BLINK);
    /* A buffered USB driver flushes binary frames without newline bytes. */
    usb_serial_jtag_driver_config_t usb_config = {
        .tx_buffer_size = 4096,
            .rx_buffer_size = 4096,
    };
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb_config));
    usb_serial_jtag_vfs_use_driver();
    wifi_transport_init();
    s_host_commands = xQueueCreate(8, sizeof(host_command_t));
    ESP_ERROR_CHECK(s_host_commands != NULL ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(xTaskCreate(host_command_task, "host_input", 4096, NULL, 1, NULL) == pdPASS
                        ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_LOGI(TAG, "USB command task ready; sending HELLO");
    /* Report the first real OLED result in HELLO rather than a temporary
     * missing state caused by the old three-second probe delay. */
    face_display_poll();
    /* Runtime logs share native USB bytes with COBS audio. Suppress them once
     * binary framing begins; OLED/Wi-Fi status uses explicit control frames. */
    esp_log_level_set("*", ESP_LOG_NONE);
    send_hello();
    if (mic_status != ESP_OK) {
        send_error(esp_err_to_name(mic_status));
    }

    bool streaming = false;
    uint16_t sequence = 0;
    TickType_t last_hello = xTaskGetTickCount();
    bool last_wifi_client = false;
    uint32_t last_wifi_generation = 0;

    while (true) {
        /* Expire vibration pulses on the board, independently of the PC. */
        poll_assistant_button();
        hardware_control_poll();
        face_display_poll();
        bool wifi_client = wifi_transport_client_connected();
        uint32_t wifi_generation = wifi_transport_client_generation();
        TickType_t now_tick = xTaskGetTickCount();
        TickType_t last_host = wifi_client ? s_last_wifi_host_tick : s_last_usb_host_tick;
        bool host_alive = last_host != 0 &&
            now_tick - last_host < pdMS_TO_TICKS(6000);
        /* A recent command is stronger evidence of a live USB host than the
         * USB Serial/JTAG cable-status bit, which can remain false on an open
         * COM port with the buffered VFS driver. Do not mask a valid heartbeat. */
        bool active_link = host_alive;
        face_display_set_disconnected(!active_link);
        if (wifi_client != last_wifi_client ||
                (wifi_client && wifi_generation != last_wifi_generation)) {
            /* Every accepted client starts a new HELLO and audio sequence,
             * including a reconnect faster than this loop's polling period. */
            last_wifi_client = wifi_client;
            last_wifi_generation = wifi_generation;
            streaming = false;
            s_stream_requested = false;
            sequence = 0;
            send_hello();
            last_hello = xTaskGetTickCount();
        }
        /* Replay HELLO only while idle: a PC can open USB after the boot frame. */
        host_command_t command;
        while (xQueueReceive(s_host_commands, &command, 0) == pdTRUE) {
            if (command.kind == 'C') {
                char response[HARDWARE_CONTROL_RESPONSE_MAX];
                if (hardware_control_handle(command.json, response, sizeof(response))) {
                    send_frame(FRAME_CONTROL_RESULT, 0, (const uint8_t *)response,
                               (uint16_t)strlen(response));
                } else {
                    send_error("Hardware response unavailable");
                }
            } else if (command.kind == 'B') {
                if (strcmp(command.json, "1") == 0) {
                    set_assistant_mode(true, "command");
                } else if (strcmp(command.json, "0") == 0) {
                    set_assistant_mode(false, "command");
                } else if (strcmp(command.json, "?") == 0) {
                    send_assistant_mode("query");
                } else {
                    send_error("Invalid assistant mode command");
                }
            } else if (command.kind == 'E') {
                if (!s_assistant_enabled) {
                    continue;
                }
                switch (command.json[0]) {
                    case 'I': face_display_set(FACE_IDLE); break;
                    case 'L': face_display_set(FACE_LISTENING); break;
                    case 'P': face_display_set(FACE_PROCESSING); break;
                    case 'S': face_display_set(FACE_SPEAKING); break;
                    default: break;
                }
            } else if (command.kind == 'W') {
                bool ok = false;
                bool stop_after_reply = command.json[0] == '0';
                bool forget_after_reply = command.json[0] == '!';
                if (stop_after_reply || command.json[0] == '?') {
                    ok = true;
                } else if (forget_after_reply) {
                    ok = wifi_transport_forget() == ESP_OK;
                } else {
                    cJSON *request = cJSON_Parse(command.json);
                    const cJSON *ssid = request ? cJSON_GetObjectItemCaseSensitive(request, "ssid") : NULL;
                    const cJSON *password = request ? cJSON_GetObjectItemCaseSensitive(request, "password") : NULL;
                    if (cJSON_IsString(ssid) && cJSON_IsString(password)) {
                        ok = wifi_transport_save_and_start(ssid->valuestring,
                                                           password->valuestring) == ESP_OK;
                    }
                    cJSON_Delete(request);
                }
                if (stop_after_reply) {
                    wifi_transport_stop();
                }
                char status[192];
                wifi_transport_status(status, sizeof(status));
                char response[224];
                snprintf(response, sizeof(response), "{\"ok\":%s,\"status\":%s}",
                         ok ? "true" : "false", status);
                send_frame(FRAME_TRANSPORT_RESULT, 0, (const uint8_t *)response,
                           (uint16_t)strlen(response));
            } else if (command.kind == 'H') {
                send_hello();
                last_hello = xTaskGetTickCount();
            } else if (command.kind == 'K') {
                /* Host heartbeat only updates connection state in the reader. */
            } else if (command.kind == 'P') {
                s_stream_requested = false;
                streaming = false;
                ESP_ERROR_CHECK(gpio_set_level(D1_BLUE_GPIO, 1));
            } else if (command.kind == 'S') {
                s_stream_requested = true;
            }
        }
        if (!s_assistant_enabled && streaming) {
            streaming = false;
            send_frame(FRAME_AUDIO_END, 0, NULL, 0);
        }
        if (s_assistant_enabled && s_stream_requested && !streaming && mic_status == ESP_OK) {
                uint8_t start[8];
                put_u32(start, MIC_RATE_HZ);
                put_u16(start + 4, 1);
                put_u16(start + 6, 16);
                if (send_frame(FRAME_AUDIO_START, 0, start, sizeof(start))) {
                    sequence = 0;
                    streaming = true;
                    ESP_ERROR_CHECK(gpio_set_level(D1_BLUE_GPIO, 0));
                }
        }
        if (!streaming && xTaskGetTickCount() - last_hello >= pdMS_TO_TICKS(HELLO_INTERVAL_MS)) {
            send_hello();
            last_hello = xTaskGetTickCount();
        }
        if (!streaming) {
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }
        size_t bytes_read = 0;
        esp_err_t status = i2s_channel_read(s_mic_channel, s_i2s_samples,
                                           sizeof(s_i2s_samples), &bytes_read,
                                           pdMS_TO_TICKS(1000));
        if (status != ESP_OK || bytes_read == 0 || bytes_read % sizeof(int32_t) != 0) {
            send_error("Microphone read failed");
            streaming = false;
        } else {
            /* INMP441's signed 24-bit result is left aligned in a 32-bit slot. */
            size_t count = bytes_read / sizeof(int32_t);
            for (size_t i = 0; i < count; ++i) {
                int16_t sample = (int16_t)(s_i2s_samples[i] >> 16);
                put_u16(s_pcm_bytes + i * 2, (uint16_t)sample);
            }
            size_t pcm_length = count * 2;
            if (!send_frame(FRAME_AUDIO_DATA, sequence++, s_pcm_bytes, (uint16_t)pcm_length)) {
                streaming = false;
            }
        }
        if (!streaming) {
            ESP_ERROR_CHECK(gpio_set_level(D1_BLUE_GPIO, 1));
        }
    }
}
