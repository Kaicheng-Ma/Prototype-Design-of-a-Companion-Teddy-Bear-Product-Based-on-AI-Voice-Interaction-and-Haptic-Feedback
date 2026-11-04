#pragma once

#include <stdbool.h>
#include <stddef.h>

/* Bounds include the compact JSON request and the accepted-state reply. */
#define HARDWARE_CONTROL_REQUEST_MAX 384
#define HARDWARE_CONTROL_RESPONSE_MAX 640

void hardware_control_init(void);
/* A physical assistant-off event immediately de-energizes every output. */
void hardware_control_all_off(void);
/* Complete startup kick and stop a timed pulse even if the PC disappears. */
void hardware_control_poll(void);
bool hardware_control_handle(const char *request, char *response, size_t capacity);
