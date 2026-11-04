#pragma once
#include <stdbool.h>

/* Small, optional UI. Commands alter expressions without affecting audio. */
typedef enum {
    FACE_IDLE = 0,
    FACE_BLINK,
    FACE_LISTENING,
    FACE_PROCESSING,
    FACE_SPEAKING,
    FACE_STATE_COUNT,
} face_state_t;

void face_display_init(void);
void face_display_set(face_state_t state);
/* A missing PC link takes precedence over animated eye states. */
void face_display_set_disconnected(bool disconnected);
void face_display_poll(void);
bool face_display_ready(void);
