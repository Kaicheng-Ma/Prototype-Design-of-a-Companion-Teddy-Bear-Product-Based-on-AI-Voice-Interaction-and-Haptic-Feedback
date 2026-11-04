#pragma once

/*
 * Voice-assistant pin assignments combine the local wiring and board revision.
 * Confirm every external wire against the physical board before enabling it.
 */
/* The local ESP32-S3 core board V3 schematic connects the D3 RGB pixel's
 * data input to GPIO48. This project does not use a DevKitC-1 pinout.
 */
#define STAGE1_MAIN_RGB_GPIO 48
#define STAGE1_SECONDARY_LED_GPIO 11
#define STAGE1_FAN_CONTROL_GPIO 10
#define FAN_INB_GPIO 9
#define VIBRATION_CONTROL_GPIO 12

/*
 * GPIO10/9 feed the L9110S logic inputs, never the bare motor or relay coil.
 * Boot initializes the PWM output low. The enable flag below controls
 * whether a bounded fan ON request may raise the GPIO10 duty cycle.
 */
/* Normal fan requests now start and run at fixed 40% PWM, limited to 30 seconds.
 * Higher duty brownouted under concurrent Wi-Fi and speaker playback; see the
 * current bounded profile in hardware_control.c. */
#define FAN_MOTOR_CONTROL_ENABLED 1
/* Set to 1 only after VCC/IN/GND wiring has been checked on the actual board. */
#define VIBRATION_WIRING_VERIFIED 1
