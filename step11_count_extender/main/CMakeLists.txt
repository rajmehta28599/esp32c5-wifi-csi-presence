# csi_stream.c is compiled only with CONFIG_CSI_STREAM_ENABLE; with it off,
# csi_stream.h supplies inline no-op stubs.
# reanchor.c: no ESP-IDF code (host-tested, test/run_tests.sh); always
# compiled, used only with CONFIG_CSI_REANCHOR_SHADOW (D-184).
set(srcs "main.c" "reanchor.c")
if(CONFIG_CSI_STREAM_ENABLE)
    list(APPEND srcs "csi_stream.c")
endif()
# csi_flog.c (rolling flash log) only with CONFIG_CSI_FLASH_LOG; csi_flog.h
# supplies inline no-op stubs otherwise.
if(CONFIG_CSI_FLASH_LOG)
    list(APPEND srcs "csi_flog.c" "csi_flog_dl.c")
endif()
# csi_ctl.c (control and firmware update over Wi-Fi) only with CONFIG_CSI_REMOTE_CTL;
# cal_sched.c is its slot arithmetic (D-195, no ESP-IDF code, host-tested).
if(CONFIG_CSI_REMOTE_CTL)
    list(APPEND srcs "csi_ctl.c" "cal_sched.c")
endif()
# rgb_led.c (WS2812 state LED, D-186) only with CONFIG_CSI_RGB_LED_GPIO >= 0;
# rgb_led.h supplies inline no-op stubs otherwise.
if(CONFIG_CSI_RGB_LED_GPIO GREATER_EQUAL 0)
    list(APPEND srcs "rgb_led.c")
endif()
idf_component_register(SRCS ${srcs}
                       INCLUDE_DIRS "."
                       REQUIRES esp_wifi esp_netif nvs_flash lwip esp_event esp_timer esp_driver_gpio esp_driver_rmt
                                esp_app_format esp_partition mbedtls app_update
                                bootloader_support)
