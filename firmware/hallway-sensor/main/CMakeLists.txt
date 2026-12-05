idf_component_register(SRCS "main.c" "config.c" "net.c" "web.c" "mqtt_ha.c" "ble_mouse.c" "pir.c" "led.c" "led_strip_encoder.c"
                       INCLUDE_DIRS "."
                       EMBED_TXTFILES "index.html"
                       REQUIRES nvs_flash esp_wifi esp_netif esp_event esp_http_server mqtt app_update
                                esp_timer driver esp_hid bt mbedtls json esp_app_format)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wno-format-truncation)
