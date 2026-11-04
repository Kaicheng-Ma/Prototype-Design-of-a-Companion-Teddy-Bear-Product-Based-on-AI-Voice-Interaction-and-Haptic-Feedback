# Merge continuous microphone transport with verified Stage 1 light controls.
idf_component_register(SRCS "main.c" "hardware_control.c" "speaker_output.c" "face_display.c" "wifi_transport.c" INCLUDE_DIRS "." REQUIRES json esp_driver_gpio esp_driver_i2s esp_driver_i2c esp_driver_ledc esp_driver_rmt esp_driver_usb_serial_jtag esp_timer esp_wifi esp_event esp_netif nvs_flash lwip vfs)
