# Build the merged assistant separately; the verified Stage 1 and Stage 2 stay intact.
cmake_minimum_required(VERSION 3.16)
set(COMPONENTS main)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(voice_hardware_assistant_display_wifi_dev)
