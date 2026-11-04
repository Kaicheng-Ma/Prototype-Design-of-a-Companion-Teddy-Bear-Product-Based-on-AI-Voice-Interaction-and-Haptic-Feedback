/*
 * Experimental local TCP transport for the same framed voice protocol.
 *
 * A one-time USB provisioning command stores network credentials in NVS.
 * The board retries that network on subsequent boots; a local UDP discovery
 * reply lets the PC locate the board without knowing its current DHCP IP.
 * One TCP client at a time can use port 3333. USB remains the fallback.
 */
#include "wifi_transport.h"

#include <errno.h>
#include <stdio.h>
#include <string.h>

#include "esp_event.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"
#include "nvs_flash.h"
#include "nvs.h"

#define VOICE_TCP_PORT 3333
#define DISCOVERY_PORT 3334
#define DISCOVERY_REQUEST "VOICE_ASSISTANT_DISCOVER_V1"
#define DISCOVERY_REPLY "VOICE_ASSISTANT_HERE_V1"
#define WIFI_NVS_NAMESPACE "voice_wifi"

static const char *TAG = "wifi_voice";
static SemaphoreHandle_t s_socket_lock;
static int s_client = -1;
static int s_listener = -1;
static uint32_t s_client_generation;
static bool s_enabled;
static bool s_has_ip;
static bool s_saved_credentials;
static char s_ip[16] = "0.0.0.0";

static void close_client_locked(void)
{
    if (s_client >= 0) {
        shutdown(s_client, SHUT_RDWR);
        close(s_client);
        s_client = -1;
    }
}

static void wifi_event(void *argument, esp_event_base_t base, int32_t id,
                       void *data)
{
    (void)argument;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        s_has_ip = false;
        snprintf(s_ip, sizeof(s_ip), "0.0.0.0");
        xSemaphoreTake(s_socket_lock, portMAX_DELAY);
        close_client_locked();
        xSemaphoreGive(s_socket_lock);
        if (s_enabled) {
            esp_wifi_connect();
        }
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        const ip_event_got_ip_t *event = data;
        snprintf(s_ip, sizeof(s_ip), IPSTR, IP2STR(&event->ip_info.ip));
        s_has_ip = true;
        ESP_LOGI(TAG, "Wi-Fi ready at %s:%d", s_ip, VOICE_TCP_PORT);
    }
}

static void listener_task(void *argument)
{
    (void)argument;
    while (true) {
        if (!s_enabled || !s_has_ip) {
            vTaskDelay(pdMS_TO_TICKS(200));
            continue;
        }
        int server = socket(AF_INET, SOCK_STREAM, IPPROTO_IP);
        if (server < 0) {
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        int reuse = 1;
        setsockopt(server, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
        struct sockaddr_in address = {
            .sin_family = AF_INET,
            .sin_port = htons(VOICE_TCP_PORT),
            .sin_addr.s_addr = htonl(INADDR_ANY),
        };
        if (bind(server, (struct sockaddr *)&address, sizeof(address)) != 0 ||
                listen(server, 1) != 0) {
            close(server);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        xSemaphoreTake(s_socket_lock, portMAX_DELAY);
        s_listener = server;
        xSemaphoreGive(s_socket_lock);
        while (s_enabled && s_has_ip) {
            fd_set sockets;
            FD_ZERO(&sockets);
            FD_SET(server, &sockets);
            struct timeval timeout = {.tv_sec = 0, .tv_usec = 200000};
            int ready = select(server + 1, &sockets, NULL, NULL, &timeout);
            if (ready <= 0) {
                continue;
            }
            int client = accept(server, NULL, NULL);
            if (client < 0) {
                continue;
            }
            struct timeval send_timeout = {.tv_sec = 1, .tv_usec = 0};
            setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &send_timeout,
                       sizeof(send_timeout));
            xSemaphoreTake(s_socket_lock, portMAX_DELAY);
            if (s_client >= 0) {
                close(client);
            } else {
                s_client = client;
                /* A quick close/reconnect can keep the connected boolean true
                 * across firmware polls. This counter still marks the new
                 * protocol session so audio framing can restart correctly. */
                ++s_client_generation;
                ESP_LOGI(TAG, "One local voice client connected");
            }
            xSemaphoreGive(s_socket_lock);
        }
        xSemaphoreTake(s_socket_lock, portMAX_DELAY);
        if (s_listener == server) {
            s_listener = -1;
        }
        xSemaphoreGive(s_socket_lock);
        close(server);
    }
}

static void discovery_task(void *argument)
{
    /* Reply to a short same-LAN broadcast. Never include credentials or
     * hardware state in discovery packets. A firewall may block discovery;
     * explicit --wifi-host and USB remain available in that case. */
    (void)argument;
    while (true) {
        int server = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        if (server < 0) {
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        struct sockaddr_in address = {
            .sin_family = AF_INET,
            .sin_port = htons(DISCOVERY_PORT),
            .sin_addr.s_addr = htonl(INADDR_ANY),
        };
        struct timeval timeout = {.tv_sec = 1, .tv_usec = 0};
        setsockopt(server, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        if (bind(server, (struct sockaddr *)&address, sizeof(address)) != 0) {
            close(server);
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        while (true) {
            char packet[64];
            struct sockaddr_in peer;
            socklen_t peer_length = sizeof(peer);
            int count = recvfrom(server, packet, sizeof(packet), 0,
                                 (struct sockaddr *)&peer, &peer_length);
            if (s_has_ip && count == sizeof(DISCOVERY_REQUEST) - 1 &&
                    memcmp(packet, DISCOVERY_REQUEST, count) == 0) {
                sendto(server, DISCOVERY_REPLY, sizeof(DISCOVERY_REPLY) - 1, 0,
                       (struct sockaddr *)&peer, peer_length);
            }
        }
    }
}

static void auto_start_saved_network(void)
{
    /* NVS is read only at boot. The saved password is not printed and its
     * stack copy is cleared after configuring the Wi-Fi driver. */
    nvs_handle_t handle;
    if (nvs_open(WIFI_NVS_NAMESPACE, NVS_READONLY, &handle) != ESP_OK) {
        return;
    }
    char ssid[33] = {0};
    char password[64] = {0};
    size_t ssid_size = sizeof(ssid);
    size_t password_size = sizeof(password);
    esp_err_t ssid_result = nvs_get_str(handle, "ssid", ssid, &ssid_size);
    esp_err_t password_result = nvs_get_str(handle, "password", password,
                                            &password_size);
    nvs_close(handle);
    if (ssid_result == ESP_OK && password_result == ESP_OK) {
        s_saved_credentials = true;
        esp_err_t result = wifi_transport_start(ssid, password);
        if (result != ESP_OK) {
            ESP_LOGW(TAG, "Saved Wi-Fi configuration could not start: %s",
                     esp_err_to_name(result));
        }
    }
    memset(ssid, 0, sizeof(ssid));
    memset(password, 0, sizeof(password));
}

void wifi_transport_init(void)
{
    s_socket_lock = xSemaphoreCreateMutex();
    ESP_ERROR_CHECK(s_socket_lock ? ESP_OK : ESP_ERR_NO_MEM);
    esp_err_t result = nvs_flash_init();
    if (result == ESP_ERR_NVS_NO_FREE_PAGES || result == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        result = nvs_flash_init();
    }
    ESP_ERROR_CHECK(result);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    ESP_ERROR_CHECK(esp_netif_create_default_wifi_sta() ? ESP_OK : ESP_ERR_NO_MEM);
    wifi_init_config_t config = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&config));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                               wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                               wifi_event, NULL));
    ESP_ERROR_CHECK(xTaskCreate(listener_task, "voice_tcp", 4096, NULL, 2, NULL)
                    == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(xTaskCreate(discovery_task, "voice_discover", 3072, NULL, 2, NULL)
                    == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
    auto_start_saved_network();
}

esp_err_t wifi_transport_start(const char *ssid, const char *password)
{
    /* This low-level start call never persists or prints credentials. */
    if (ssid == NULL || password == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    size_t ssid_length = strlen(ssid);
    size_t password_length = strlen(password);
    if (ssid_length == 0 || ssid_length > 32 || password_length < 8 ||
            password_length > 63) {
        return ESP_ERR_INVALID_ARG;
    }
    wifi_config_t config = {0};
    memcpy(config.sta.ssid, ssid, ssid_length);
    memcpy(config.sta.password, password, password_length);
    config.sta.threshold.authmode = WIFI_AUTH_WPA2_PSK;
    if (s_enabled) {
        wifi_transport_stop();
    }
    ESP_RETURN_ON_ERROR(esp_wifi_set_config(WIFI_IF_STA, &config), TAG,
                        "Wi-Fi configuration failed");
    esp_err_t result = esp_wifi_start();
    if (result == ESP_OK) {
        s_enabled = true;
        result = esp_wifi_connect();
    }
    if (result != ESP_OK) {
        s_enabled = false;
    }
    return result;
}

esp_err_t wifi_transport_save_and_start(const char *ssid, const char *password)
{
    /* Provisioning is explicit. Custom NVS is separate from Wi-Fi driver's
     * RAM-only configuration, so a successful reboot can reconnect itself. */
    if (ssid == NULL || password == NULL || strlen(ssid) == 0 ||
            strlen(ssid) > 32 || strlen(password) < 8 || strlen(password) > 63) {
        return ESP_ERR_INVALID_ARG;
    }
    nvs_handle_t handle;
    esp_err_t result = nvs_open(WIFI_NVS_NAMESPACE, NVS_READWRITE, &handle);
    if (result != ESP_OK) {
        return result;
    }
    result = nvs_set_str(handle, "ssid", ssid);
    if (result == ESP_OK) {
        result = nvs_set_str(handle, "password", password);
    }
    if (result == ESP_OK) {
        result = nvs_commit(handle);
    }
    nvs_close(handle);
    if (result != ESP_OK) {
        return result;
    }
    s_saved_credentials = true;
    return wifi_transport_start(ssid, password);
}

esp_err_t wifi_transport_forget(void)
{
    wifi_transport_stop();
    nvs_handle_t handle;
    esp_err_t result = nvs_open(WIFI_NVS_NAMESPACE, NVS_READWRITE, &handle);
    if (result != ESP_OK) {
        return result;
    }
    result = nvs_erase_all(handle);
    if (result == ESP_OK) {
        result = nvs_commit(handle);
    }
    nvs_close(handle);
    if (result == ESP_OK) {
        s_saved_credentials = false;
    }
    return result;
}

void wifi_transport_stop(void)
{
    s_enabled = false;
    s_has_ip = false;
    snprintf(s_ip, sizeof(s_ip), "0.0.0.0");
    xSemaphoreTake(s_socket_lock, portMAX_DELAY);
    close_client_locked();
    xSemaphoreGive(s_socket_lock);
    esp_wifi_stop();
}

bool wifi_transport_client_connected(void)
{
    xSemaphoreTake(s_socket_lock, portMAX_DELAY);
    bool connected = s_client >= 0;
    xSemaphoreGive(s_socket_lock);
    return connected;
}

uint32_t wifi_transport_client_generation(void)
{
    xSemaphoreTake(s_socket_lock, portMAX_DELAY);
    uint32_t generation = s_client_generation;
    xSemaphoreGive(s_socket_lock);
    return generation;
}

bool wifi_transport_has_ip(void)
{
    return s_has_ip;
}

int wifi_transport_read(uint8_t *buffer, size_t capacity)
{
    xSemaphoreTake(s_socket_lock, portMAX_DELAY);
    int result = s_client < 0 ? 0 : recv(s_client, buffer, capacity, MSG_DONTWAIT);
    if (s_client >= 0 && (result == 0 || (result < 0 && errno != EWOULDBLOCK &&
                                         errno != EAGAIN))) {
        close_client_locked();
    }
    xSemaphoreGive(s_socket_lock);
    return result > 0 ? result : 0;
}

int wifi_transport_write(const uint8_t *buffer, size_t length)
{
    xSemaphoreTake(s_socket_lock, portMAX_DELAY);
    int result = 0;
    if (s_client < 0) {
        result = -1;
    } else {
        while ((size_t)result < length) {
            int count = send(s_client, buffer + result, length - result, 0);
            if (count <= 0) {
                close_client_locked();
                result = -1;
                break;
            }
            result += count;
        }
    }
    xSemaphoreGive(s_socket_lock);
    return result;
}

void wifi_transport_status(char *buffer, size_t capacity)
{
    /* The status deliberately excludes SSID and password. */
    snprintf(buffer, capacity, "{\"enabled\":%s,\"connected\":%s,\"client\":%s,\"saved\":%s,\"ip\":\"%s\",\"port\":%d}",
             s_enabled ? "true" : "false", s_has_ip ? "true" : "false",
             wifi_transport_client_connected() ? "true" : "false",
             s_saved_credentials ? "true" : "false", s_ip,
             VOICE_TCP_PORT);
}
