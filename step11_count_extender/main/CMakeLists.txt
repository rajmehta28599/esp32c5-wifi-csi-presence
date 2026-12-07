# csi_stream.c is compiled only with CONFIG_CSI_STREAM_ENABLE; with it off,
# csi_stream.h supplies inline no-op stubs.
set(srcs "main.c")
if(CONFIG_CSI_STREAM_ENABLE)
    list(APPEND srcs "csi_stream.c")
endif()
# csi_flog.c (rolling flash log) only with CONFIG_CSI_FLASH_LOG; csi_flog.h
# supplies inline no-op stubs otherwise.
if(CONFIG_CSI_FLASH_LOG)
    list(APPEND srcs "csi_flog.c" "csi_flog_dl.c")
endif()
# csi_ctl.c (control and firmware update over Wi-Fi) only with CONFIG_CSI_REMOTE_CTL.
if(CONFIG_CSI_REMOTE_CTL)
    list(APPEND srcs "csi_ctl.c")
endif()
idf_component_register(SRCS ${srcs}
                       INCLUDE_DIRS "."
                       REQUIRES esp_wifi esp_netif nvs_flash lwip esp_event esp_timer esp_driver_gpio
                                esp_app_format esp_partition mbedtls app_update
                                bootloader_support)
