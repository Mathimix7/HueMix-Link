/* 
  HUEMIXLINK V3 - MOTION SENSOR FIRMWARE
  Supports: ESP32 only
  
  Sleep Strategy:
  - Wake from PIR (EXT1) → Send event → Deep sleep with timer (cooldown)
  - Wake from timer → Re-enable PIR → Deep sleep with EXT1
*/

#include "HueMixLink.h"
#include "light_sensor.h"
#include "sec_device.h"
#include <Preferences.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_adc_cal.h>
#include <esp_ota_ops.h>
#include <esp_partition.h>
#include <esp_system.h>
#include "mbedtls/sha256.h"
#include <Ticker.h>

// GPIO pins
#define PIN_PIR      26   // PIR sensor output (HIGH when motion detected)
#define PIN_RESET    14   // Factory reset button
#define PIN_LED      18   // Status LED
#define PIN_BATTERY  35   // Battery voltage ADC
#define PIN_LDR      34   // LDR light sensor (analog input)
#define PIN_LDR_POWER 33  // LDR power control (HIGH to enable, LOW to save battery)
#define PIN_I2C_CTRL 17   // I2C P-MOSFET gate (LOW = ON, HIGH = OFF)
#define PIN_I2C_SDA  21   // I2C SDA (optional VEML7700)
#define PIN_I2C_SCL  22   // I2C SCL (optional VEML7700)

#define LED_ACTIVE_HIGH HIGH

// Cooldown period - default 60 seconds, configurable via PKT_SYS_CMD
#define DEFAULT_COOLDOWN_SECONDS 60
#define CMD_SET_MOTION_COOLDOWN 0x40  // SysCmd to configure cooldown period (persistent)
#define CMD_SET_MOTION_SLEEP 0x41     // SysCmd to sleep for specified duration (one-time)

// Wakeup mask for EXT1 (PIR + RESET)
#define EXT1_WAKEUP_MASK ((1ULL << PIN_PIR) | (1ULL << PIN_RESET))

// After sending motion event, delay before sleep (allow network transmission)
#define TX_SETTLE_TIME 100

// --- LED BREATHING (for OTA) ---
#define LED_PWM_FREQ 5000
#define LED_PWM_RESOLUTION 8
Ticker breathingTicker;
int breathingDirection = 1;
int breathingBrightness = 0;
bool breathingActive = false;

Preferences prefs;
uint32_t HOME_ID = 0;
bool pairRequested = false;
volatile bool pendingUpgradeHello = false;
unsigned long pairRequestTime = 0;
SecPairingState secState;
SecCounter secCounter;
Payload_GatewayList gateways;
uint8_t broadcastAddress[] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

unsigned long lastActivityTime = 0;
volatile bool ackReceived = false;
bool homeSetupDone = false;
uint16_t battery_mv = 0;
uint8_t light_level = 0;
uint16_t light_lux = 0;
uint8_t light_sensor_type = LIGHT_SENSOR_LDR;
uint32_t cooldown_seconds = DEFAULT_COOLDOWN_SECONDS;  // Configurable cooldown period
uint32_t one_time_sleep_seconds = 0;  // One-time sleep override (0 = use normal cooldown)

// Wakeup tracking
bool wakeupFromPIR = false;
bool wakeupFromTimer = false;
bool wakeupFromReset = false;
bool sleepWithPIR = true;

// --- OTA STATE MACHINE ---
enum OtaState { OTA_IDLE, OTA_WAITING_NOTIFY, OTA_RECEIVING, OTA_VALIDATING, OTA_COMPLETE };
OtaState otaState = OTA_IDLE;
const esp_partition_t *update_partition = nullptr;
esp_ota_handle_t update_handle = 0;
mbedtls_sha256_context sha256_ctx;
uint32_t expected_firmware_size = 0;
uint32_t received_bytes = 0;
uint16_t expected_chunk_index = 0;
uint8_t expected_sha256[32];
unsigned long last_ota_activity = 0;
unsigned long ota_wake_time = 0;
bool ota_mode = false;

// Double-tap detection for OTA mode
unsigned long last_reset_press = 0;
uint8_t reset_tap_count = 0;
#define DOUBLE_TAP_WINDOW 1000

// Pending single press (wait to see if double-tap comes)
unsigned long pending_single_press_time = 0;
bool pending_single_press = false;
#define SINGLE_PRESS_DELAY 500  // Wait 500ms after first tap before acting

esp_now_peer_info_t peerInfo;
esp_adc_cal_characteristics_t adc_chars_battery;
esp_adc_cal_characteristics_t adc_chars_ldr;

// --- LED FUNCTIONS ---
void triggerLed(int duration) {
  if (breathingActive) return;
  digitalWrite(PIN_LED, LED_ACTIVE_HIGH);
  delay(duration);
  digitalWrite(PIN_LED, !LED_ACTIVE_HIGH);
  lastActivityTime = millis();
}

void ledBlink(int times, int delayMs) {
  if (breathingActive) return;
  for(int i = 0; i < times; i++) {
    digitalWrite(PIN_LED, LED_ACTIVE_HIGH);
    delay(delayMs);
    digitalWrite(PIN_LED, !LED_ACTIVE_HIGH);
    delay(delayMs);
  }
}

void updateBreathing() {
  breathingBrightness += breathingDirection * 10;
  if (breathingBrightness >= 255) {
    breathingBrightness = 255;
    breathingDirection = -1;
  } else if (breathingBrightness <= 0) {
    breathingBrightness = 0;
    breathingDirection = 1;
  }
  
  if (LED_ACTIVE_HIGH) {
    ledcWrite(PIN_LED, breathingBrightness);
  } else {
    ledcWrite(PIN_LED, 255 - breathingBrightness);
  }
}

void startLedBreathing() {
  ledcAttach(PIN_LED, LED_PWM_FREQ, LED_PWM_RESOLUTION);
  breathingBrightness = 0;
  breathingDirection = 1;
  breathingTicker.attach_ms(30, updateBreathing);
  breathingActive = true;
}

void stopLedBreathing() {
  if (!breathingActive) return;
  breathingTicker.detach();
  ledcDetach(PIN_LED);
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, !LED_ACTIVE_HIGH);
  breathingActive = false;
}

// --- GATEWAY MANAGEMENT ---
void saveGateways() { 
  prefs.putBytes("gw", &gateways, sizeof(gateways)); 
}

void addGateway(const uint8_t *mac) {
  for(int i=0; i<gateways.count; i++) {
    if(memcmp(gateways.macs[i], mac, 6) == 0) return;
  }
  if(gateways.count < MAX_GATEWAYS) {
    memcpy(gateways.macs[gateways.count++], mac, 6);
    saveGateways();
  }
}

// --- OTA FUNCTIONS ---
void abortOta(const char* reason) {
  Serial.printf("[OTA] ABORT: %s\n", reason);
  if (update_handle) {
    esp_ota_abort(update_handle);
    update_handle = 0;
  }
  otaState = OTA_IDLE;
  expected_chunk_index = 0;
  received_bytes = 0;
  ota_mode = false;
  stopLedBreathing();
  ledBlink(3, 100);
}

void handleOtaNotify(HueMixLinkPacket* pkt) {
  if (otaState != OTA_WAITING_NOTIFY) {
    Serial.println("[OTA] Not in OTA mode");
    return;
  }
  
  Serial.println("[OTA] NOTIFY received");
  
  expected_firmware_size = pkt->payload.otaNotify.firmware_size;
  memcpy(expected_sha256, pkt->payload.otaNotify.sha256_hash, 32);
  
  update_partition = esp_ota_get_next_update_partition(NULL);
  if (!update_partition) {
    Serial.println("[OTA] No update partition available");
    abortOta("No partition");
    return;
  }
  
  Serial.printf("[OTA] Starting update: %u bytes\n", expected_firmware_size);
  
  esp_err_t err = esp_ota_begin(update_partition, OTA_SIZE_UNKNOWN, &update_handle);
  if (err != ESP_OK) {
    Serial.printf("[OTA] Begin failed: %d\n", err);
    abortOta("Begin failed");
    return;
  }
  
  mbedtls_sha256_init(&sha256_ctx);
  mbedtls_sha256_starts(&sha256_ctx, 0);
  
  otaState = OTA_RECEIVING;
  expected_chunk_index = 0;
  received_bytes = 0;
  last_ota_activity = millis();
  
  Serial.println("[OTA] Ready to receive chunks");
  startLedBreathing();
  
  // Send OTA_READY response with actual firmware size to confirm readiness
  HueMixLinkPacket ready;
  memset(&ready, 0, sizeof(HueMixLinkPacket));
  ready.type = PKT_OTA_READY;
  WiFi.macAddress(ready.sourceMAC);
  memset(ready.targetMAC, 0xFF, 6);
  ready.payload.otaReady.firmware_size = expected_firmware_size;
  ready.payload.otaReady.battery_mv = battery_mv;
  ready.signature = calculateHash(ready.payload.raw, 185, HOME_ID);
  
  // Try sending to gateways sequentially
  bool sent = false;
  int successfulGatewayIndex = -1;
  
  uint8_t readyTxBuf[sizeof(HueMixLinkPacket)];
  size_t readyTxLen = 0;
  if (sec_device_is_v2(&secState)) {
    Payload_OtaReady r = {};
    r.firmware_size = expected_firmware_size;
    r.battery_mv = battery_mv;
    uint8_t myMac[6];
    WiFi.macAddress(myMac);
    const uint8_t backendMac[6] = {0, 0, 0, 0, 0, 0};
    readyTxLen = sec_device_encode_tx(
        &secState, &secCounter, PKT_OTA_READY, myMac, backendMac, 0,
        (const uint8_t*)&r, sizeof(r), readyTxBuf, sizeof(readyTxBuf)
    );
  } else {
    memcpy(readyTxBuf, &ready, sizeof(ready));
    readyTxLen = sizeof(ready);
  }

  if (readyTxLen > 0) {
  for(int i = 0; i < gateways.count; i++) {
    if (!esp_now_is_peer_exist(gateways.macs[i])) {
      memcpy(peerInfo.peer_addr, gateways.macs[i], 6);
      peerInfo.channel = 0;
      peerInfo.encrypt = false;
      esp_now_add_peer(&peerInfo);
    }
    
    if (esp_now_send(gateways.macs[i], readyTxBuf, readyTxLen) == ESP_OK) {
      sent = true;
      successfulGatewayIndex = i;
      Serial.printf("[OTA] Sent OTA_READY response via gateway %d\n", i);
      break;
    }
  }
  }
  
  // Move successful gateway to front of list
  if (successfulGatewayIndex > 0) {
    uint8_t tempMac[6];
    memcpy(tempMac, gateways.macs[successfulGatewayIndex], 6);
    for(int j = successfulGatewayIndex; j > 0; j--) {
      memcpy(gateways.macs[j], gateways.macs[j-1], 6);
    }
    memcpy(gateways.macs[0], tempMac, 6);
    saveGateways();
  }
  
  if (!sent) {
    Serial.println("[OTA] Failed to send OTA_READY to any gateway");
  }
}

void handleOtaChunkRaw(uint16_t chunk_idx, const uint8_t* chunk_data, uint16_t data_len) {
  if (otaState != OTA_RECEIVING) {
    return;
  }
  last_ota_activity = millis();
  ota_wake_time = millis();
  if (chunk_idx < expected_chunk_index) {
    return;
  }
  if (chunk_idx != expected_chunk_index) {
    Serial.printf("[OTA] Ignoring out-of-order chunk %d (expecting %d)\n", chunk_idx, expected_chunk_index);
    return;
  }
  esp_err_t err = esp_ota_write(update_handle, chunk_data, data_len);
  if (err != ESP_OK) {
    Serial.printf("[OTA] Write failed at chunk %d: %d\n", chunk_idx, err);
    abortOta("Write failed");
    return;
  }
  mbedtls_sha256_update(&sha256_ctx, chunk_data, data_len);
  received_bytes += data_len;
  expected_chunk_index++;
  if (chunk_idx % 50 == 0) {
    Serial.printf("[OTA] Progress: %u / %u bytes (%.1f%%)\n",
      received_bytes, expected_firmware_size,
      (received_bytes * 100.0) / expected_firmware_size);
  }
}

void handleOtaChunk(HueMixLinkPacket* pkt) {
  handleOtaChunkRaw(pkt->payload.otaChunk.chunk_index, pkt->payload.otaChunk.data, pkt->payload.otaChunk.data_len);
}

void handleOtaComplete(HueMixLinkPacket* pkt) {
  if (otaState != OTA_RECEIVING) {
    return;
  }
  
  Serial.println("[OTA] COMPLETE received, validating...");
  otaState = OTA_VALIDATING;
  
  uint8_t calculated_sha256[32];
  mbedtls_sha256_finish(&sha256_ctx, calculated_sha256);
  mbedtls_sha256_free(&sha256_ctx);
  
  if (memcmp(calculated_sha256, expected_sha256, 32) != 0) {
    Serial.println("[OTA] SHA256 MISMATCH!");
    abortOta("SHA256 mismatch");
    return;
  }
  
  Serial.println("[OTA] SHA256 verified!");
  
  esp_err_t err = esp_ota_end(update_handle);
  if (err != ESP_OK) {
    Serial.printf("[OTA] End failed: %d\n", err);
    abortOta("End failed");
    return;
  }
  update_handle = 0;
  
  err = esp_ota_set_boot_partition(update_partition);
  if (err != ESP_OK) {
    Serial.printf("[OTA] Set boot partition failed: %d\n", err);
    abortOta("Set boot failed");
    return;
  }
  
  Serial.println("[OTA] UPDATE SUCCESSFUL! Rebooting...");
  otaState = OTA_COMPLETE;
  
  stopLedBreathing();
  ledBlink(10, 100);
  ESP.restart();
}

void handleOtaAbort(HueMixLinkPacket* pkt) {
  Serial.println("[OTA] ABORT received from server");
  abortOta("Server abort");
}

void handleOtaCheckpointReq(HueMixLinkPacket* pkt) {
  if (otaState != OTA_RECEIVING) {
    return;
  }
  
  // Send checkpoint ACK with last successfully received chunk
  uint16_t last_chunk = (expected_chunk_index > 0) ? (expected_chunk_index - 1) : 0;
  Serial.printf("[OTA] Checkpoint request - last chunk received: %d\n", last_chunk);
  
  // Build OTA_CHUNK_ACK packet
  HueMixLinkPacket ack;
  memset(&ack, 0, sizeof(HueMixLinkPacket));
  ack.type = PKT_OTA_CHUNK_ACK;
  WiFi.macAddress(ack.sourceMAC);
  memset(ack.targetMAC, 0, 6);  // Server doesn't need target MAC
  ack.msgID = 0;
  ack.payload.otaChunkAck.last_chunk_index = last_chunk;
  ack.signature = calculateHash(ack.payload.raw, 185, HOME_ID);
  
  // Try sending to gateways (dual-stack v1/v2)
  bool sent = false;
  int successfulGatewayIndex = -1;
  uint8_t ackTxBuf[sizeof(HueMixLinkPacket)];
  size_t ackTxLen = 0;
  if (sec_device_is_v2(&secState)) {
    Payload_OtaChunkAck a = {};
    a.last_chunk_index = last_chunk;
    uint8_t myMac[6];
    WiFi.macAddress(myMac);
    const uint8_t backendMac[6] = {0, 0, 0, 0, 0, 0};
    ackTxLen = sec_device_encode_tx(
        &secState, &secCounter, PKT_OTA_CHUNK_ACK, myMac, backendMac, 0,
        (const uint8_t*)&a, sizeof(a), ackTxBuf, sizeof(ackTxBuf)
    );
  } else {
    memcpy(ackTxBuf, &ack, sizeof(ack));
    ackTxLen = sizeof(ack);
  }
  
  if (ackTxLen > 0) {
  for(int i = 0; i < gateways.count; i++) {
    if (!esp_now_is_peer_exist(gateways.macs[i])) {
      memcpy(peerInfo.peer_addr, gateways.macs[i], 6);
      peerInfo.channel = 0;
      peerInfo.encrypt = false;
      esp_now_add_peer(&peerInfo);
    }
    
    if (esp_now_send(gateways.macs[i], ackTxBuf, ackTxLen) == ESP_OK) {
      sent = true;
      successfulGatewayIndex = i;
      Serial.printf("[OTA] Sent checkpoint ACK via gateway %d: last_chunk=%d\n", i, last_chunk);
      break;
    }
  }
  }
  
  // Move successful gateway to front of list for future OTA packets
  if (successfulGatewayIndex > 0) {
    uint8_t tempMac[6];
    memcpy(tempMac, gateways.macs[successfulGatewayIndex], 6);
    for(int j = successfulGatewayIndex; j > 0; j--) {
      memcpy(gateways.macs[j], gateways.macs[j-1], 6);
    }
    memcpy(gateways.macs[0], tempMac, 6);
    saveGateways();
  }
  
  if (!sent) {
    Serial.println("[OTA] Failed to send checkpoint ACK to any gateway");
  }
}

// --- BATTERY MONITORING ---
void getBatteryVoltage() {
  // Ensure attenuation is set for this pin before reading
  analogSetPinAttenuation(PIN_BATTERY, ADC_2_5db);
  
  uint32_t raw = 0;
  for(int i = 0; i < 10; i++) {
    raw += analogRead(PIN_BATTERY);
    delay(5);
  }
  raw /= 10;
  
  uint32_t voltage = esp_adc_cal_raw_to_voltage(raw, &adc_chars_battery);
  battery_mv = (voltage * 1300) / 300;
  
  Serial.printf("[BATTERY] Raw ADC: %lu, ADC voltage: %lu mV, Calculated battery: %u mV\n", raw, voltage, battery_mv);
}

// --- AMBIENT LIGHT SENSOR (VEML7700 auto-detect + LDR fallback) ---
void getLightLevel() {
  LightReading reading = lightSensorRead(
      PIN_LDR, PIN_LDR_POWER, PIN_I2C_CTRL, PIN_I2C_SDA, PIN_I2C_SCL, &adc_chars_ldr);
  light_level = reading.level;
  light_lux = reading.lux;
  light_sensor_type = reading.sensor_type;
}

// --- PACKET SENDING ---
void sendPacket(uint8_t packetType, uint8_t action) {
  HueMixLinkPacket pkt;
  memset(&pkt, 0, sizeof(HueMixLinkPacket));
  pkt.type = packetType;
  pkt.msgID = 0;
  memset(pkt.targetMAC, 0, 6);
  WiFi.macAddress(pkt.sourceMAC);

  if (packetType == PKT_MOTION_EVENT) {
    pkt.payload.motion.action = action;
    pkt.payload.motion.battery_mv = battery_mv;
    pkt.payload.motion.light_level = light_level;

    #ifdef FIRMWARE_VERSION
      const char* ver = FIRMWARE_VERSION;
      uint8_t major = 0, minor = 0, patch = 0;
      sscanf(ver, "%hhu.%hhu.%hhu", &major, &minor, &patch);
      pkt.payload.motion.version_major = major;
      pkt.payload.motion.version_minor = minor;
      pkt.payload.motion.version_patch = patch;
    #else
      pkt.payload.motion.version_major = 0;
      pkt.payload.motion.version_minor = 0;
      pkt.payload.motion.version_patch = 0;
    #endif

    uint8_t platformFlags = 0;
    #if defined(ESP8266)
      platformFlags |= PLATFORM_FLAG_ESP8266;
    #endif
    if (light_sensor_type == LIGHT_SENSOR_VEML7700) {
      platformFlags |= PLATFORM_FLAG_LIGHT_VEML7700;
    }
    pkt.payload.motion.platform = platformFlags;
    pkt.payload.motion.light_lux = light_lux;

    pkt.signature = calculateHash(pkt.payload.raw, 185, HOME_ID);
  } else if (packetType == PKT_HELLO) {
    pkt.payload.raw[0] = DEV_MOTION;
    pkt.payload.raw[1] = 0;  // Reserved for RSSI (gateway fills this in)

    #ifdef FIRMWARE_VERSION
      const char* ver = FIRMWARE_VERSION;
      uint8_t major = 0, minor = 0, patch = 0;
      sscanf(ver, "%hhu.%hhu.%hhu", &major, &minor, &patch);
      pkt.payload.raw[2] = major;
      pkt.payload.raw[3] = minor;
      pkt.payload.raw[4] = patch;
    #else
      pkt.payload.raw[2] = 0;
      pkt.payload.raw[3] = 0;
      pkt.payload.raw[4] = 0;
    #endif

    uint8_t platformFlags = 0;
    #if defined(ESP8266)
      platformFlags |= PLATFORM_FLAG_ESP8266;
    #endif
    if (lightSensorGetType() == LIGHT_SENSOR_VEML7700) {
      platformFlags |= PLATFORM_FLAG_LIGHT_VEML7700;
    }
    pkt.payload.raw[5] = platformFlags;

    if (HOME_ID == 0 || (pairRequested && !sec_device_is_v2(&secState))) {
      sec_device_prepare_unpaired_hello(&secState, pkt.payload.raw, 6);
    }

    pkt.signature = calculateHash(pkt.payload.raw, 185, HOME_ID);
  }

  ackReceived = false;
  bool sent = false;
  int successfulGatewayIndex = -1;

  // A. PAIRED MODE
  if (HOME_ID != 0 && gateways.count > 0) {
    // HELLO packets don't receive PKT_ACK_TO_BTN - send directly to preferred gateway
    if (packetType == PKT_HELLO) {
      Serial.println("[MOTION] Sending HELLO packet (no ACK required)");
      if (!esp_now_is_peer_exist(gateways.macs[0])) {
        memcpy(peerInfo.peer_addr, gateways.macs[0], 6);
        peerInfo.channel = 0;
        peerInfo.encrypt = false;
        esp_now_add_peer(&peerInfo);
      }
      esp_now_send(gateways.macs[0], (uint8_t*)&pkt, sizeof(pkt));
      return;
    }

    uint8_t v2Wire[128];
    size_t v2Len = 0;
    const uint8_t* txPtr = (const uint8_t*)&pkt;
    size_t txLen = sizeof(pkt);
    if (sec_device_is_v2(&secState) && packetType == PKT_MOTION_EVENT) {
      const uint8_t backendMac[6] = {0, 0, 0, 0, 0, 0};
      v2Len = sec_device_encode_tx(
          &secState, &secCounter, PKT_MOTION_EVENT, pkt.sourceMAC, backendMac, 0,
          (const uint8_t*)&pkt.payload.motion, sizeof(Payload_Motion),
          v2Wire, sizeof(v2Wire)
      );
      if (v2Len == 0) {
        Serial.println("[MOTION] SECURITY_PANIC: halting TX");
        ledBlink(6, 80);
        return;
      }
      txPtr = v2Wire;
      txLen = v2Len;
    }

    for(int i = 0; i < gateways.count; i++) {
      Serial.printf("[MOTION] Attempt %d/%d: %02X:%02X:%02X:%02X:%02X:%02X\n", i+1, gateways.count,
        gateways.macs[i][0], gateways.macs[i][1], gateways.macs[i][2],
        gateways.macs[i][3], gateways.macs[i][4], gateways.macs[i][5]);

      if (!esp_now_is_peer_exist(gateways.macs[i])) {
        memcpy(peerInfo.peer_addr, gateways.macs[i], 6);
        peerInfo.channel = 0;
        peerInfo.encrypt = false;
        esp_now_add_peer(&peerInfo);
      }
      
      if (esp_now_send(gateways.macs[i], txPtr, txLen) == ESP_OK) {
        unsigned long w = millis();
        while(millis() - w < 75 && !ackReceived) delay(1);
        if (ackReceived) {
          Serial.println("[MOTION]   ACK received!");
          sent = true;
          successfulGatewayIndex = i;
          break;
        }
      }
    }
    
    // Move successful gateway to front
    if (successfulGatewayIndex > 0) {
      uint8_t tempMac[6];
      memcpy(tempMac, gateways.macs[successfulGatewayIndex], 6);
      for(int j = successfulGatewayIndex; j > 0; j--) {
        memcpy(gateways.macs[j], gateways.macs[j-1], 6);
      }
      memcpy(gateways.macs[0], tempMac, 6);
      saveGateways();
    }

    if (action != ACT_SYNC) {
      if (sent) {
        triggerLed(100);
      } else {
        ledBlink(2, 100);
      }
    }
  }
  // B. UNPAIRED MODE
  else if (HOME_ID == 0) {
    memcpy(peerInfo.peer_addr, broadcastAddress, 6);
    peerInfo.channel = 0;
    peerInfo.encrypt = false;
    if(!esp_now_is_peer_exist(broadcastAddress)) esp_now_add_peer(&peerInfo);

    if (packetType == PKT_HELLO) {
      // Use the same retry + short ACK wait strategy for pairing HELLO.
      pairRequested = true;
      pairRequestTime = millis();
      Serial.printf("[MOTION][HELLO] Broadcast");
      if (esp_now_send(broadcastAddress, (uint8_t*)&pkt, sizeof(pkt)) == ESP_OK) {
        unsigned long w = millis();
        while(millis() - w < 500 && !ackReceived) delay(1);
        if(!ackReceived) ledBlink(2, 200);
      }
    }
  }
}

void OnDataRecv(const esp_now_recv_info_t * info, const uint8_t *data, int len) {
  const uint8_t *mac = info->src_addr;

  if (len != (int)sizeof(HueMixLinkPacket)) {
    if (len < V2_MIN_FRAME_SIZE || len > V2_MAX_FRAME_ESP32 || data[1] != PROTO_VERSION_V2) return;
    uint8_t myMac[6];
    WiFi.macAddress(myMac);
    HueMixLinkHeaderV2 hdr;
    static uint8_t pt[1440];
    size_t pt_len = 0;
    uint32_t newHomeId = 0;
    uint8_t ackBuf[96];
    size_t ackLen = 0;

    bool wasV1 = !sec_device_is_v2(&secState);
    SecRxResult res = sec_device_handle_rx_v2(
        &secState, &secCounter, myMac, data, (size_t)len,
        &hdr, pt, sizeof(pt), &pt_len, &newHomeId, ackBuf, sizeof(ackBuf), &ackLen
    );
    if (res == SEC_RX_PAIRED_V2 && (HOME_ID == 0 || wasV1) && pairRequested && (millis() - pairRequestTime) <= PAIR_WINDOW_MS) {
      HOME_ID = newHomeId;
      pairRequested = false;
      addGateway(mac);
      ackReceived = true;
      lastActivityTime = millis();
      homeSetupDone = true;
      esp_now_peer_info_t p = {}; memcpy(p.peer_addr, mac, 6); p.channel = HUEMIXLINK_CHANNEL; p.encrypt = false;
      if (!esp_now_is_peer_exist(mac)) esp_now_add_peer(&p);
      esp_now_send(mac, ackBuf, ackLen);
      Serial.printf("[MOTION] PAIRED v2! ID: 0x%X\n", HOME_ID);
    } else if (res == SEC_RX_DATA_V2 && hdr.type == PKT_SYS_CMD && pt_len >= 1) {
      uint8_t rspBuf[96];
      size_t rspLen = 0;
      if (sec_device_handle_set_pin_cmd(&secState, &secCounter, myMac, pt, pt_len, rspBuf, sizeof(rspBuf), &rspLen)) {
        lastActivityTime = millis();
        esp_now_peer_info_t p = {}; memcpy(p.peer_addr, mac, 6); p.channel = HUEMIXLINK_CHANNEL; p.encrypt = false;
        if (!esp_now_is_peer_exist(mac)) esp_now_add_peer(&p);
        esp_now_send(mac, rspBuf, rspLen);
        Serial.println("[MOTION] Processed v2 CMD_SET_PIN and sent ACK");
      } else if (pt[0] == CMD_SET_MOTION_COOLDOWN && pt_len >= 6) {
        uint32_t new_cooldown = 0;
        memcpy(&new_cooldown, pt + 2, sizeof(uint32_t));
        if (new_cooldown >= 5 && new_cooldown <= 60) {
          cooldown_seconds = new_cooldown;
          prefs.putUInt("cooldown", cooldown_seconds);
          Serial.printf("[MOTION] v2 Cooldown period updated to %u seconds\n", cooldown_seconds);
          lastActivityTime = millis();
        }
      } else if (pt[0] == CMD_SET_MOTION_SLEEP && pt_len >= 6) {
        uint32_t sleep_seconds = 0;
        memcpy(&sleep_seconds, pt + 2, sizeof(uint32_t));
        if (sleep_seconds >= 1 && sleep_seconds <= 60) {
          Serial.printf("[MOTION] v2 One-time sleep for %u seconds\n", sleep_seconds);
          one_time_sleep_seconds = sleep_seconds;
          lastActivityTime = 0;
        }
      }
    } else if (res == SEC_RX_DATA_V2 && hdr.type == PKT_GW_LIST_UPD && pt_len >= sizeof(Payload_GatewayList)) {
      Payload_GatewayList rxList;
      memcpy(&rxList, pt, sizeof(Payload_GatewayList));
      if (rxList.count > 0 && rxList.count <= MAX_GATEWAYS) {
        gateways = rxList;
        saveGateways();
      }
    } else if (res == SEC_RX_DATA_V2 && (hdr.type == PKT_OTA_NOTIFY || hdr.type == PKT_OTA_CHUNK ||
               hdr.type == PKT_OTA_CHECKPOINT_REQ || hdr.type == PKT_OTA_COMPLETE || hdr.type == PKT_OTA_ABORT)) {
      if (hdr.type == PKT_OTA_CHUNK && pt_len >= sizeof(Payload_OtaChunkV2Header)) {
        Payload_OtaChunkV2Header ch;
        memcpy(&ch, pt, sizeof(ch));
        if (sizeof(ch) + ch.data_len <= pt_len) {
          handleOtaChunkRaw(ch.chunk_index, pt + sizeof(ch), ch.data_len);
          lastActivityTime = millis();
        }
      } else {
        HueMixLinkPacket synth;
        memset(&synth, 0, sizeof(synth));
        synth.type = hdr.type;
        memcpy(synth.sourceMAC, hdr.sourceMAC, 6);
        memcpy(synth.targetMAC, myMac, 6);
        size_t cp = (pt_len > sizeof(synth.payload.raw)) ? sizeof(synth.payload.raw) : pt_len;
        memcpy(synth.payload.raw, pt, cp);
        if (hdr.type == PKT_OTA_NOTIFY) {
          if (otaState == OTA_IDLE) {
            ota_mode = true;
            otaState = OTA_WAITING_NOTIFY;
          }
          handleOtaNotify(&synth);
          lastActivityTime = millis();
          ota_wake_time = millis();
        }
        else if (hdr.type == PKT_OTA_CHECKPOINT_REQ) { handleOtaCheckpointReq(&synth); }
        else if (hdr.type == PKT_OTA_COMPLETE) { handleOtaComplete(&synth); }
        else if (hdr.type == PKT_OTA_ABORT) { handleOtaAbort(&synth); }
      }
    } else if (res == SEC_RX_DATA_V2 && hdr.type == PKT_ACK_TO_BTN) {
      ackReceived = true;
      if (pt_len >= sizeof(Payload_GatewayList)) {
        Payload_GatewayList rxList;
        memcpy(&rxList, pt, sizeof(Payload_GatewayList));
        if (rxList.count > 0 && rxList.count <= MAX_GATEWAYS) {
          Payload_GatewayList newList;
          newList.count = 0;
          for (int i = 0; i < gateways.count && newList.count < MAX_GATEWAYS; i++) {
            for (int j = 0; j < rxList.count; j++) {
              if (memcmp(gateways.macs[i], rxList.macs[j], 6) == 0) {
                memcpy(newList.macs[newList.count++], gateways.macs[i], 6);
                break;
              }
            }
          }
          for (int i = 0; i < rxList.count && newList.count < MAX_GATEWAYS; i++) {
            bool isNew = true;
            for (int j = 0; j < newList.count; j++) {
              if (memcmp(rxList.macs[i], newList.macs[j], 6) == 0) { isNew = false; break; }
            }
            if (isNew) memcpy(newList.macs[newList.count++], rxList.macs[i], 6);
          }
          gateways = newList;
          saveGateways();
        }
      }
    }
    return;
  }
  if (sec_device_is_v2(&secState)) return;
  
  HueMixLinkPacket pkt;
  memcpy(&pkt, data, sizeof(pkt));
  
  uint32_t expectedSig = calculateHash(pkt.payload.raw, 185, HOME_ID);
  if(pkt.signature != expectedSig && HOME_ID != 0) return;
  
  lastActivityTime = millis();
  
  if (pkt.type == PKT_PAIR_CONFIRM) {
    if(HOME_ID == 0 && pairRequested && (millis() - pairRequestTime) <= PAIR_WINDOW_MS && sec_pairing_allow_v1_confirm(&secState)) {
      uint32_t sig = calculateHash(pkt.payload.raw, 185, 0);
      if (pkt.signature == sig) {
        HOME_ID = pkt.payload.pair.newHomeID;
        pairRequested = false;
        addGateway(mac);
        ackReceived = true;
        Serial.printf("PAIRED! ID: 0x%X\n", HOME_ID);
        lastActivityTime = millis();
        homeSetupDone = true;
      }
    }
  }
  else if (pkt.type == PKT_ACK_TO_BTN) {
    ackReceived = true;
    if (pkt.payload.gwList.count > 0) {
      // Security: Verify signature to ensure gateway list comes from trusted source with correct HOME_ID
      if (HOME_ID != 0) {
        uint32_t expected_sig = calculateHash(pkt.payload.raw, 185, HOME_ID);
        if (pkt.signature != expected_sig) {
          Serial.printf("[MOTION] SECURITY: Invalid signature on gateway list. Expected 0x%08X, got 0x%08X\n", expected_sig, pkt.signature);
          Serial.println("[MOTION] Rejected unauthorized gateway list");
          return;
        }
      }
      
      Serial.printf("[MOTION] Server sent %d gateways:\n", pkt.payload.gwList.count);
      for(int i = 0; i < pkt.payload.gwList.count; i++) {
        Serial.printf("  [%d] %02X:%02X:%02X:%02X:%02X:%02X\n", i,
          pkt.payload.gwList.macs[i][0], pkt.payload.gwList.macs[i][1],
          pkt.payload.gwList.macs[i][2], pkt.payload.gwList.macs[i][3],
          pkt.payload.gwList.macs[i][4], pkt.payload.gwList.macs[i][5]);
      }

      // Merge new gateway list while preserving successful order
      Payload_GatewayList newList;
      newList.count = 0;

      // First, add existing gateways that are still in the new list (preserve order)
      for(int i = 0; i < gateways.count && newList.count < MAX_GATEWAYS; i++) {
        bool stillExists = false;
        for(int j = 0; j < pkt.payload.gwList.count; j++) {
          if (memcmp(gateways.macs[i], pkt.payload.gwList.macs[j], 6) == 0) {
            stillExists = true;
            break;
          }
        }
        if (stillExists) {
          memcpy(newList.macs[newList.count], gateways.macs[i], 6);
          newList.count++;
        }
      }

      // Then, add any new gateways from server that we don't have yet
      for(int i = 0; i < pkt.payload.gwList.count && newList.count < MAX_GATEWAYS; i++) {
        bool isNew = true;
        for(int j = 0; j < newList.count; j++) {
          if (memcmp(pkt.payload.gwList.macs[i], newList.macs[j], 6) == 0) {
            isNew = false;
            break;
          }
        }
        if (isNew) {
          memcpy(newList.macs[newList.count], pkt.payload.gwList.macs[i], 6);
          newList.count++;
        }
      }

      gateways = newList;
      saveGateways();
    }
  }
  else if (pkt.type == PKT_GW_LIST_UPD) {
    memcpy(&gateways, &pkt.payload.gwList, sizeof(Payload_GatewayList));
    saveGateways();
    Serial.printf("[GW] Gateway list updated: %d gateways\n", gateways.count);
  }
  else if (pkt.type == PKT_SYS_CMD) {
    if (pkt.payload.sys.cmd == CMD_SET_MOTION_COOLDOWN) {
      // Receive cooldown setting as uint32_t from raw payload bytes
      uint32_t new_cooldown;
      memcpy(&new_cooldown, &pkt.payload.raw[2], sizeof(uint32_t));
      
      // Validate range (1-3600 seconds = 1 second to 1 hour)
      if (new_cooldown >= 5 && new_cooldown <= 60) {
        cooldown_seconds = new_cooldown;
        prefs.putUInt("cooldown", cooldown_seconds);
        Serial.printf("[MOTION] Cooldown period updated to %u seconds\n", cooldown_seconds);
        lastActivityTime = millis();
      } else {
        Serial.printf("[MOTION] Invalid cooldown value: %u (must be 5-60)s\n", new_cooldown);
      }
    }
    else if (pkt.payload.sys.cmd == CMD_SET_MOTION_SLEEP) {
      // Receive one-time sleep duration as uint32_t from raw payload bytes
      uint32_t sleep_seconds;
      memcpy(&sleep_seconds, &pkt.payload.raw[2], sizeof(uint32_t));
      
      // Validate range (1-60 seconds)
      if (sleep_seconds >= 1 && sleep_seconds <= 60) {
        Serial.printf("[MOTION] One-time sleep for %u seconds\n", sleep_seconds);
        one_time_sleep_seconds = sleep_seconds;
        lastActivityTime = 0;  // Trigger immediate sleep
      } else {
        Serial.printf("[MOTION] Invalid sleep duration: %u (must be 1-60)s\n", sleep_seconds);
      }
    }
    else if (pkt.payload.sys.cmd == CMD_UPGRADE_TO_V2 && !sec_device_is_v2(&secState)) {
      pendingUpgradeHello = true;
      lastActivityTime = millis();
      Serial.println("[MOTION] Received CMD_UPGRADE_TO_V2; scheduling v2 HELLO");
    }
  }
  // OTA Handling
  // Security: Verify all OTA packets before processing
  if (pkt.type == PKT_OTA_NOTIFY || pkt.type == PKT_OTA_CHUNK || 
      pkt.type == PKT_OTA_CHECKPOINT_REQ || pkt.type == PKT_OTA_COMPLETE || 
      pkt.type == PKT_OTA_ABORT) {
    if (HOME_ID != 0) {
      uint32_t expected_sig = calculateHash(pkt.payload.raw, 185, HOME_ID);
      if (pkt.signature != expected_sig) {
        Serial.printf("[MOTION] SECURITY: Invalid OTA signature. Expected 0x%08X, got 0x%08X\n", expected_sig, pkt.signature);
        Serial.println("[MOTION] Rejected unauthorized OTA packet");
        return;
      }
    }
  }
  
  if (pkt.type == PKT_OTA_NOTIFY) {
    handleOtaNotify(&pkt);
    lastActivityTime = millis();
    ota_wake_time = millis();
    return;
  } 
  else if (pkt.type == PKT_OTA_CHUNK) {
    handleOtaChunk(&pkt);
    lastActivityTime = millis();
    return;
  } 
  else if (pkt.type == PKT_OTA_CHECKPOINT_REQ) {
    handleOtaCheckpointReq(&pkt);
    return;
  } 
  else if (pkt.type == PKT_OTA_COMPLETE) {
    handleOtaComplete(&pkt);
    return;
  } 
  else if (pkt.type == PKT_OTA_ABORT) {
    handleOtaAbort(&pkt);
    return;
  }
}

// --- SLEEP FUNCTIONS ---
void goToSleepWithTimer() {
  sec_counter_prepare_sleep(&secCounter);
  // Check for one-time sleep override
  uint32_t sleep_duration = cooldown_seconds;
  if (one_time_sleep_seconds > 0) {
    sleep_duration = one_time_sleep_seconds;
    one_time_sleep_seconds = 0;  // Clear after use
  }
  
  uint64_t cooldown_us = (uint64_t)sleep_duration * 1000000ULL;
  Serial.printf("Going to sleep with timer wakeup (%u seconds cooldown)\n", sleep_duration);
  Serial.flush();
  
  pinMode(PIN_LED, INPUT);
  lightSensorPrepareSleep(PIN_LDR_POWER, PIN_I2C_CTRL, PIN_I2C_SDA, PIN_I2C_SCL);
  WiFi.mode(WIFI_OFF);
  btStop();
  
  // Sleep with TIMER + RESET button (PIR disabled during cooldown)
  esp_sleep_enable_timer_wakeup(cooldown_us);
  esp_sleep_enable_ext1_wakeup((1ULL << PIN_RESET), ESP_EXT1_WAKEUP_ANY_HIGH);
  esp_deep_sleep_start();
}

void goToSleepWithPIR() {
  sec_counter_prepare_sleep(&secCounter);
  if (HOME_ID == 0) {
    Serial.println("Going to sleep with RESET wakeup only (unpaired)");
  } else {
    Serial.println("Going to sleep with PIR wakeup (EXT1)");
  }
  Serial.flush();
  
  pinMode(PIN_LED, INPUT);
  lightSensorPrepareSleep(PIN_LDR_POWER, PIN_I2C_CTRL, PIN_I2C_SDA, PIN_I2C_SCL);
  WiFi.mode(WIFI_OFF);
  btStop();
  
  // Unpaired devices should not wake from PIR.
  uint64_t wakeMask = (HOME_ID == 0) ? (1ULL << PIN_RESET) : EXT1_WAKEUP_MASK;
  esp_sleep_enable_ext1_wakeup(wakeMask, ESP_EXT1_WAKEUP_ANY_HIGH);
  esp_deep_sleep_start();
}

int getWakeupPin() {
  uint64_t wakeup_pin_mask = esp_sleep_get_ext1_wakeup_status();
  if (wakeup_pin_mask == 0) return -1;
  return __builtin_ctzll(wakeup_pin_mask);
}

// --- SETUP ---
void setup() {
  // Initialize Serial FIRST so we can see debug output
  Serial.begin(115200);
  Serial.println("\n--- MOTION SENSOR WAKE ---");
  
  pinMode(PIN_PIR, INPUT);
  pinMode(PIN_RESET, INPUT);
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, !LED_ACTIVE_HIGH);
  analogRead(PIN_BATTERY);  // Dummy read to initialize ADC

  // Initialize ADC (12-bit resolution = 0-4095)
  analogSetWidth(12);
  
  // Set pin attenuations BEFORE characterization and reading
  analogSetPinAttenuation(PIN_BATTERY, ADC_2_5db);
  esp_adc_cal_characterize(ADC_UNIT_1, ADC_ATTEN_DB_2_5, ADC_WIDTH_BIT_12, 1100, &adc_chars_battery);

  // Initialize ambient light sensor (auto-detects VEML7700 on cold boot, caches in RTC)
  lightSensorInit(PIN_LDR, PIN_LDR_POWER, PIN_I2C_CTRL, PIN_I2C_SDA, PIN_I2C_SCL, &adc_chars_ldr);
  light_sensor_type = lightSensorGetType();
  
  getBatteryVoltage();
  Serial.println("[SETUP] ADC initialization complete");
  
  prefs.begin("huemixlink", false);
  HOME_ID = prefs.getUInt("hid", 0);
  prefs.getBytes("gw", &gateways, sizeof(gateways));
  cooldown_seconds = prefs.getUInt("cooldown", DEFAULT_COOLDOWN_SECONDS);

  WiFi.mode(WIFI_STA);
  WiFi.setTxPower(WIFI_POWER_19_5dBm);
  if (esp_now_init() != ESP_OK) ESP.restart();
  
  sec_device_init(&secState, &secCounter);
  esp_now_register_recv_cb(OnDataRecv);
  
  // Initialize peer info structure
  memset(&peerInfo, 0, sizeof(peerInfo));
  
  lastActivityTime = millis();
  
  // Check wakeup reason
  esp_sleep_wakeup_cause_t wakeupReason = esp_sleep_get_wakeup_cause();
  
  if (wakeupReason == ESP_SLEEP_WAKEUP_EXT1) {
    // Woke from PIR or RESET button
    int wakeupPin = getWakeupPin();
    
    if (wakeupPin == PIN_PIR) {
      wakeupFromPIR = true;
      Serial.println("Wakeup: PIR detected motion");
    } else if (wakeupPin == PIN_RESET) {
      wakeupFromReset = true;
      Serial.println("Wakeup: RESET button");
      // Handle reset button in main loop
    }
    
  } else if (wakeupReason == ESP_SLEEP_WAKEUP_TIMER) {
    // Woke from timer (cooldown finished)
    wakeupFromTimer = true;
    Serial.println("Wakeup: Cooldown timer expired");
    
    // Check if RESET was also pressed during timer wakeup
    int wakeupPin = getWakeupPin();
    if (wakeupPin == PIN_RESET) {
      Serial.println("RESET button also pressed during cooldown");
      // Handle in main loop
    } else {
      // Cooldown finished, re-enable PIR and go back to sleep
      goToSleepWithPIR();
    }
    
  } else {
    // Cold boot
    Serial.println("Cold boot");
    
    // Check if we just rebooted from software reset (e.g., after OTA)
    esp_reset_reason_t reset_reason = esp_reset_reason();
    if (reset_reason == ESP_RST_SW && HOME_ID != 0 && gateways.count > 0) {
      Serial.println("[OTA] Software reset detected - sending HELLO with new version");
      delay(100);
      sendPacket(PKT_HELLO, 0);
      delay(200);
    } 
    ledBlink(5, 100);
    goToSleepWithPIR();
  }
  
  Serial.printf("HOME_ID: 0x%08X\n", HOME_ID);
  Serial.printf("Battery: %d mV\n", battery_mv);
  Serial.printf("Gateways: %d\n", gateways.count);
  Serial.printf("Cooldown: %u seconds\n", cooldown_seconds);
}

void loop() {
  if (pendingUpgradeHello) {
    pendingUpgradeHello = false;
    pairRequested = true;
    pairRequestTime = millis();
    lastActivityTime = millis();
    sendPacket(PKT_HELLO, 0);
  }

  if (wakeupFromReset) {
    wakeupFromReset = false;
    if (digitalRead(PIN_RESET) == LOW && !ota_mode) {
      unsigned long now = millis();
      reset_tap_count = 1;
      last_reset_press = now;
      pending_single_press = true;
      pending_single_press_time = now;
      lastActivityTime = now;
      Serial.println("[RESET] Wake-from-reset tap latched, waiting for possible second tap...");
    }
  }

  // Handle PIR motion event sending (from wakeup)
  if (wakeupFromPIR) {
    wakeupFromPIR = false;
    
    // Read light level from LDR sensor
    getLightLevel();
    Serial.printf("Light level: %d\n", light_level);
     
    if (HOME_ID == 0) {
      // Unpaired - send HELLO packet
      sendPacket(PKT_HELLO, 0);
      Serial.println("Motion detected (pair request)");
    } else {
      // Paired - send motion event
      sendPacket(PKT_MOTION_EVENT, ACT_MOTION_DETECTED);
      Serial.println("Motion detected (paired)");
    }
        
    // Wait for transmission to complete
    delay(TX_SETTLE_TIME);
    
    // If pairing just happened, wait for gateway list and save
    if (homeSetupDone) {
      Serial.println("Pairing detected, waiting for gateway list...");
      delay(200); // Give time for gateway list to arrive
      
      prefs.putUInt("hid", HOME_ID);
      ledBlink(5, 50);
      Serial.println("Paired! Requesting Full Gateway List...");
      sendPacket(PKT_MOTION_EVENT, ACT_SYNC);
      delay(100);
      homeSetupDone = false;
    }

    sleepWithPIR = false;
  }
  
  // Handle OTA mode timeouts
  if (ota_mode) {
    if (otaState == OTA_WAITING_NOTIFY) {
      // Waiting for NOTIFY packet - timeout after 30 seconds
      if (millis() - ota_wake_time > 30000) {
        Serial.println("[OTA] No NOTIFY received within 30s, returning to normal");
        abortOta("NOTIFY timeout");
        goToSleepWithPIR();
      }
    } else if (otaState == OTA_RECEIVING) {
      // Actively receiving chunks - timeout if no activity for 30 seconds
      if (millis() - last_ota_activity > 30000) {
        Serial.println("[OTA] No chunk received for 30s, aborting");
        abortOta("Chunk timeout");
        goToSleepWithPIR();
      }
      // Overall OTA timeout - 10 minutes from start
      if (millis() - ota_wake_time > 600000) {
        Serial.println("[OTA] Overall timeout (10 min), aborting");
        abortOta("Overall timeout");
        goToSleepWithPIR();
      }
    }
  }
  
  // Handle RESET button: single press (HELLO), double-tap (OTA), 5s hold (factory reset)
  static bool reset_button_was_high = false;
  static unsigned long reset_press_start = 0;
  
  if (digitalRead(PIN_RESET) == HIGH && !reset_button_was_high) {
    unsigned long now = millis();
    reset_press_start = now;
    
    if (now - last_reset_press < DOUBLE_TAP_WINDOW) {
      reset_tap_count++;
      // Cap at 2 to prevent counter from running away
      if (reset_tap_count > 2) reset_tap_count = 2;
      Serial.printf("[RESET] Tap detected! Count: %d\n", reset_tap_count);
      
      // Cancel pending single press if second tap detected
      if (reset_tap_count >= 2 && pending_single_press) {
        Serial.println("[RESET] Second tap detected, cancelling pending single press");
        pending_single_press = false;
      }
    } else {
      reset_tap_count = 1;
      Serial.println("[RESET] First tap detected");
    }
    last_reset_press = now;
  }
  
  if (digitalRead(PIN_RESET) == LOW && reset_button_was_high) {
    unsigned long press_duration = millis() - reset_press_start;
    
    Serial.printf("[RESET] Button released (count=%d, duration=%lums, ota_mode=%d)\n", 
                  reset_tap_count, press_duration, ota_mode);
    
    // Check for double-tap (OTA mode) - only if not already in OTA mode
    if (reset_tap_count >= 2 && !ota_mode) {
        Serial.println("[OTA] Double-tap detected! Entering OTA mode...");
        pending_single_press = false;  // Cancel any pending single press
        otaState = OTA_WAITING_NOTIFY;
        ota_mode = true;
        ota_wake_time = millis();
        lastActivityTime = millis();
        ledBlink(3, 200);
        
        // Send OTA_READY announcement
        HueMixLinkPacket ready;
        memset(&ready, 0, sizeof(ready));
        ready.type = PKT_OTA_READY;
        WiFi.macAddress(ready.sourceMAC);
        memset(ready.targetMAC, 0xFF, 6);
        ready.payload.otaReady.firmware_size = 0;
        ready.payload.otaReady.battery_mv = battery_mv;
        ready.signature = calculateHash(ready.payload.raw, 185, HOME_ID);
        
        // Try sending to gateways sequentially (dual-stack v1/v2)
        bool sent = false;
        int successfulGatewayIndex = -1;
        uint8_t readyTxBuf[sizeof(HueMixLinkPacket)];
        size_t readyTxLen = 0;
        if (sec_device_is_v2(&secState)) {
          Payload_OtaReady r = {};
          r.firmware_size = 0;
          r.battery_mv = battery_mv;
          uint8_t myMac[6];
          WiFi.macAddress(myMac);
          const uint8_t backendMac[6] = {0, 0, 0, 0, 0, 0};
          readyTxLen = sec_device_encode_tx(
              &secState, &secCounter, PKT_OTA_READY, myMac, backendMac, 0,
              (const uint8_t*)&r, sizeof(r), readyTxBuf, sizeof(readyTxBuf)
          );
        } else {
          memcpy(readyTxBuf, &ready, sizeof(ready));
          readyTxLen = sizeof(ready);
        }
        
        if (readyTxLen > 0) {
        for(int i = 0; i < gateways.count; i++) {
          if (!esp_now_is_peer_exist(gateways.macs[i])) {
            memcpy(peerInfo.peer_addr, gateways.macs[i], 6);
            peerInfo.channel = 0;
            peerInfo.encrypt = false;
            esp_now_add_peer(&peerInfo);
          }
          
          if (esp_now_send(gateways.macs[i], readyTxBuf, readyTxLen) == ESP_OK) {
            sent = true;
            successfulGatewayIndex = i;
            Serial.printf("[OTA] Sent OTA_READY announcement via gateway %d\n", i);
            break;
          }
        }
        }
        
        // Move successful gateway to front of list
        if (successfulGatewayIndex > 0) {
          uint8_t tempMac[6];
          memcpy(tempMac, gateways.macs[successfulGatewayIndex], 6);
          for(int j = successfulGatewayIndex; j > 0; j--) {
            memcpy(gateways.macs[j], gateways.macs[j-1], 6);
          }
          memcpy(gateways.macs[0], tempMac, 6);
          saveGateways();
        }
        
        if (!sent) {
          Serial.println("[OTA] Failed to send OTA_READY to any gateway");
        }
        
        reset_tap_count = 0;
    }
    // Single press - set pending (wait to see if second tap comes)
    else if (reset_tap_count == 1 && press_duration < 5000 && !pending_single_press) {
      Serial.println("[RESET] Single tap released, waiting to confirm (no second tap)...");
      pending_single_press = true;
      pending_single_press_time = millis();
      lastActivityTime = millis();
    }
  }
  
  reset_button_was_high = (digitalRead(PIN_RESET) == HIGH);
  
  // Check if pending single press should be activated (no second tap came)
  if (HOME_ID == 0 && pending_single_press && millis() - pending_single_press_time >= SINGLE_PRESS_DELAY) {
    Serial.println("[RESET] No second tap detected, sending pairing request");
    pending_single_press = false;
    sendPacket(PKT_HELLO, 0);
    lastActivityTime = millis();
    delay(200); // Wait for potential pairing response
    reset_tap_count = 0;
  }
  
  // Reset button 5s hold for factory reset (check on rising edge only to avoid updating lastActivityTime every loop)
  if (digitalRead(PIN_RESET) == HIGH && !ota_mode) {
    unsigned long holdStart = millis();
    while(digitalRead(PIN_RESET) == HIGH) {
      if (millis() - holdStart > 5000) {
        Serial.println("Factory reset initiated...");
        ledBlink(10, 50);
        prefs.clear();  // Clears HOME_ID, gateways, and cooldown setting
        sec_device_on_factory_reset(&secState);
        HOME_ID = 0;
        gateways.count = 0;
        cooldown_seconds = DEFAULT_COOLDOWN_SECONDS;
        Serial.println("Reset complete, restarting...");
        ESP.restart();
      }
      delay(10);
    }
    // Only update activity time after checking for 5s hold
    lastActivityTime = millis();
  }
  
  // Save pairing info if just paired
  if (homeSetupDone) {
    prefs.putUInt("hid", HOME_ID);
    ledBlink(5, 50);
    Serial.println("Paired! Requesting Full Gateway List...");
    sendPacket(PKT_MOTION_EVENT, ACT_SYNC);
    lastActivityTime = millis();
    homeSetupDone = false;
  }
  
  // If not in OTA mode and idle, go to sleep
  if (!ota_mode && millis() - lastActivityTime > 3000) {
    if (sleepWithPIR && HOME_ID != 0) {
      goToSleepWithPIR();
    } else {
      goToSleepWithTimer();
    }
  }
  
  delay(10);
}
