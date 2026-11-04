/*
 * Optional SSD1306 pixel eyes for the experimental voice assistant.
 *
 * The connected board was electrically scanned: the OLED ACKs at 0x3C only
 * with SCL=GPIO42 and SDA=GPIO41, opposite the expansion-board drawing.
 * Probe before sending commands so
 * a disconnected or differently addressed display is reported in HELLO.
 * A missing display never blocks the existing audio and actuator paths.
 */
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "driver/i2c_master.h"
#include "esp_err.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_timer.h"
#include "face_display.h"

#define OLED_SCL_GPIO 42
#define OLED_SDA_GPIO 41
#define OLED_WIDTH 128
#define OLED_HEIGHT 32
#define OLED_PAGES 4
#define I2C_TIMEOUT_MS 150

static const char *TAG = "face_display";
static uint8_t s_pixels[OLED_WIDTH * OLED_PAGES];
static i2c_master_dev_handle_t s_display;

static esp_err_t oled_write(bool data_mode, const uint8_t *bytes, size_t count)
{
    uint8_t packet[1 + OLED_WIDTH];
    if (count > OLED_WIDTH) {
        return ESP_ERR_INVALID_SIZE;
    }
    packet[0] = data_mode ? 0x40 : 0x00;
    memcpy(packet + 1, bytes, count);
    return i2c_master_transmit(s_display, packet, count + 1, I2C_TIMEOUT_MS);
}

static esp_err_t oled_commands(const uint8_t *commands, size_t count)
{
    return oled_write(false, commands, count);
}

static esp_err_t oled_init(void)
{
    /* The 128x32 seller example uses four page rows and internal charge pump. */
    static const uint8_t commands[] = {
        0xAE, 0xD5, 0x80, 0xA8, 0x1F, 0xD3, 0x00, 0x40,
        0x8D, 0x14, 0x20, 0x02, 0xA1, 0xC8, 0xDA, 0x02,
        0x81, 0x7F, 0xD9, 0xF1, 0xDB, 0x40, 0xA4, 0xA6, 0xAF,
    };
    return oled_commands(commands, sizeof(commands));
}

static void pixel(int x, int y, bool on)
{
    if (x < 0 || x >= OLED_WIDTH || y < 0 || y >= OLED_HEIGHT) {
        return;
    }
    uint8_t *column = &s_pixels[(y / 8) * OLED_WIDTH + x];
    if (on) {
        *column |= (uint8_t)(1u << (y % 8));
    } else {
        *column &= (uint8_t)~(1u << (y % 8));
    }
}

static void line(int x0, int y0, int x1, int y1)
{
    int dx = x1 > x0 ? x1 - x0 : x0 - x1;
    int sx = x0 < x1 ? 1 : -1;
    int dy = y1 > y0 ? y0 - y1 : y1 - y0;
    int sy = y0 < y1 ? 1 : -1;
    int error = dx + dy;
    while (true) {
        pixel(x0, y0, true);
        if (x0 == x1 && y0 == y1) {
            return;
        }
        int twice = 2 * error;
        if (twice >= dy) {
            error += dy;
            x0 += sx;
        }
        if (twice <= dx) {
            error += dx;
            y0 += sy;
        }
    }
}

static void filled_rect(int x, int y, int width, int height)
{
    for (int row = y; row < y + height; ++row) {
        for (int column = x; column < x + width; ++column) {
            pixel(column, row, true);
        }
    }
}

static void eye(int center_x, int pupil_x, int pupil_y, bool listening)
{
    /* Thick pixel-art eyelids and a movable pupil are readable at 128x32. */
    line(center_x - 18, 8, center_x - 12, 4);
    line(center_x - 12, 4, center_x + 12, 4);
    line(center_x + 12, 4, center_x + 18, 8);
    line(center_x - 18, 8, center_x - 18, 23);
    line(center_x + 18, 8, center_x + 18, 23);
    line(center_x - 18, 23, center_x - 12, 27);
    line(center_x - 12, 27, center_x + 12, 27);
    line(center_x + 12, 27, center_x + 18, 23);
    filled_rect(center_x + pupil_x - 3, pupil_y, 7, listening ? 13 : 10);
    if (listening) {
        pixel(center_x + pupil_x - 1, pupil_y + 2, false);
        line(center_x - 21, 4, center_x - 17, 1);
        line(center_x + 17, 1, center_x + 21, 4);
    }
}

static void draw_face(int state)
{
    memset(s_pixels, 0, sizeof(s_pixels));
    if (state == 1) {
        /* Closed horizontal eyelids are the brief idle blink frame. */
        line(18, 17, 51, 17);
        line(77, 17, 110, 17);
        pixel(64, 24, true);
    } else if (state == 2) {
        eye(35, 0, 9, true);
        eye(93, 0, 9, true);
        line(61, 27, 67, 27);
    } else if (state == 3) {
        eye(35, 4, 8, false);
        eye(93, 4, 8, false);
        pixel(58, 28, true);
        pixel(64, 28, true);
        pixel(70, 28, true);
    } else {
        eye(35, 0, 11, false);
        eye(93, 0, 11, false);
        line(61, 26, 64, 28);
        line(64, 28, 67, 26);
    }
}

static void draw_disconnected(void)
{
    /* A compact 5x7 bitmap keeps a readable fault message on 128x32 OLED.
     * Only the eight letters in DISCONNECTED are needed in this status view. */
    static const struct {
        char letter;
        uint8_t rows[7];
    } glyphs[] = {
        {'D', {30, 17, 17, 17, 17, 17, 30}},
        {'I', {31, 4, 4, 4, 4, 4, 31}},
        {'S', {15, 16, 16, 14, 1, 1, 30}},
        {'C', {14, 17, 16, 16, 16, 17, 14}},
        {'O', {14, 17, 17, 17, 17, 17, 14}},
        {'N', {17, 25, 21, 19, 17, 17, 17}},
        {'E', {31, 16, 16, 30, 16, 16, 31}},
        {'T', {31, 4, 4, 4, 4, 4, 4}},
    };
    static const char word[] = "DISCONNECTED";
    memset(s_pixels, 0, sizeof(s_pixels));
    for (unsigned index = 0; index < sizeof(word) - 1; ++index) {
        for (unsigned glyph = 0; glyph < sizeof(glyphs) / sizeof(glyphs[0]); ++glyph) {
            if (glyphs[glyph].letter != word[index]) {
                continue;
            }
            for (unsigned row = 0; row < 7; ++row) {
                for (unsigned column = 0; column < 5; ++column) {
                    if (glyphs[glyph].rows[row] & (1U << (4U - column))) {
                        pixel(28 + (int)index * 6 + (int)column, 12 + (int)row, true);
                    }
                }
            }
            break;
        }
    }
}

static esp_err_t oled_flush(void)
{
    for (uint8_t page = 0; page < OLED_PAGES; ++page) {
        uint8_t address[] = {(uint8_t)(0xB0 + page), 0x00, 0x10};
        esp_err_t result = oled_commands(address, sizeof(address));
        if (result != ESP_OK) {
            return result;
        }
        result = oled_write(true, s_pixels + page * OLED_WIDTH, OLED_WIDTH);
        if (result != ESP_OK) {
            return result;
        }
    }
    return ESP_OK;
}

static i2c_master_bus_handle_t s_bus;
static bool s_ready;
static face_state_t s_state = FACE_IDLE;
static face_state_t s_last_drawn = FACE_STATE_COUNT;
static bool s_disconnected = true;
static bool s_last_disconnected;
static int64_t s_last_probe_us;
static int64_t s_last_blink_us;
static int64_t s_blink_until_us;

bool face_display_ready(void)
{
    return s_ready;
}

void face_display_init(void)
{
    /* Start the first address probe immediately; subsequent failures retry
     * every three seconds without delaying microphone or button control. */
    s_last_probe_us = esp_timer_get_time() - 3000000;
    i2c_master_bus_config_t config = {
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .i2c_port = I2C_NUM_0,
        .scl_io_num = OLED_SCL_GPIO,
        .sda_io_num = OLED_SDA_GPIO,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    esp_err_t result = i2c_new_master_bus(&config, &s_bus);
    if (result != ESP_OK) {
        ESP_LOGW(TAG, "OLED I2C bus unavailable: %s", esp_err_to_name(result));
    }
}

void face_display_set(face_state_t state)
{
    /* The command queue owns the state; display work stays in the main loop. */
    if (state < FACE_STATE_COUNT) {
        s_state = state;
    }
}

void face_display_set_disconnected(bool disconnected)
{
    if (s_disconnected != disconnected) {
        s_disconnected = disconnected;
        s_last_drawn = FACE_STATE_COUNT;
    }
}

void face_display_poll(void)
{
    if (s_bus == NULL) {
        return;
    }
    int64_t now = esp_timer_get_time();
    if (!s_ready) {
        if (now - s_last_probe_us < 3000000) {
            return;
        }
        s_last_probe_us = now;
        int address = 0;
        if (i2c_master_probe(s_bus, 0x3C, 20) == ESP_OK) {
            address = 0x3C;
        } else if (i2c_master_probe(s_bus, 0x3D, 20) == ESP_OK) {
            address = 0x3D;
        }
        if (!address) {
            ESP_LOGW(TAG, "OLED_NOT_FOUND SCL42/SDA41; assistant continues");
            return;
        }
        i2c_device_config_t config = {
            .dev_addr_length = I2C_ADDR_BIT_LEN_7,
            .device_address = address,
            .scl_speed_hz = 100000,
        };
        if (i2c_master_bus_add_device(s_bus, &config, &s_display) != ESP_OK ||
                oled_init() != ESP_OK) {
            ESP_LOGW(TAG, "OLED init failed at 0x%02X", address);
            return;
        }
        s_ready = true;
        s_last_drawn = FACE_STATE_COUNT;
        ESP_LOGI(TAG, "OLED_READY address=0x%02X", address);
    }
    if (!s_disconnected && s_state == FACE_IDLE && now - s_last_blink_us > 4000000) {
        s_last_blink_us = now;
        s_blink_until_us = now + 170000;
    }
    face_state_t visible = (s_state == FACE_IDLE && now < s_blink_until_us)
        ? FACE_BLINK : s_state;
    if (visible == s_last_drawn && s_last_disconnected == s_disconnected) {
        return;
    }
    if (s_disconnected) {
        draw_disconnected();
    } else {
        /* Speaking currently uses open eyes; only verified emotion frames are sent. */
        draw_face(visible == FACE_SPEAKING ? FACE_IDLE : (int)visible);
    }
    esp_err_t result = oled_flush();
    if (result != ESP_OK) {
        ESP_LOGW(TAG, "OLED write failed: %s", esp_err_to_name(result));
        s_ready = false;
        s_last_probe_us = now;
        i2c_master_bus_rm_device(s_display);
        s_display = NULL;
    } else {
        s_last_drawn = visible;
        s_last_disconnected = s_disconnected;
    }
}
