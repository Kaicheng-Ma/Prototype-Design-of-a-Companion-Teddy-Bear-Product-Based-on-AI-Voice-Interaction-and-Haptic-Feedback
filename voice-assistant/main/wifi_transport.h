#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* Optional Wi-Fi STA transport; USB remains the default command/audio path. */
void wifi_transport_init(void);
esp_err_t wifi_transport_start(const char *ssid, const char *password);
/* One explicit provisioning command stores credentials for autonomous boots. */
esp_err_t wifi_transport_save_and_start(const char *ssid, const char *password);
esp_err_t wifi_transport_forget(void);
void wifi_transport_stop(void);
bool wifi_transport_has_ip(void);
bool wifi_transport_client_connected(void);
/* Incremented for each accepted TCP client, including rapid reconnects. */
uint32_t wifi_transport_client_generation(void);
int wifi_transport_read(uint8_t *buffer, size_t capacity);
int wifi_transport_write(const uint8_t *buffer, size_t length);
void wifi_transport_status(char *buffer, size_t capacity);
