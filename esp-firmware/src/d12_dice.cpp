/*
  HUEMIXLINK V3 - D12 DICE FIRMWARE (DODECAHEDRON)
  Supports: ESP32 only

  Device concept:
  - Battery-powered dodecahedron with a BMI160 IMU (SPI).
  - Sleeps with the IMU any-motion interrupt armed (~15 uA). Rolling it wakes
    the ESP32 (EXT1), it settles, detects which of the 12 faces is UP
    (gravity dot-product match against ideal dodecahedron normals) and sends
    a PKT_D12_EVENT with the physical die face number 1-12.

  Reporting rules:
  - New face UP              -> always report.
  - Same face as last report -> only report if the die was in motion long
    enough since wake (motionTimeMs >= retrigger threshold). This keeps
    desk taps that wake the device on the same face silent, while a real
    roll (in hand, then placed) re-triggers the same face.

  Sleep Strategy:
  - Wake from BMI160 any-motion interrupt via EXT1 (shared ANY_HIGH mask with
    the RESET button) -> settle -> send event
  - Unpaired devices do NOT wake from motion and do not report (same as the
    motion sensor). They sleep with RESET-button wake only and pair via a
    RESET single press (HELLO broadcast).
  - Motionless on an edge/tilt for 3s without a valid face -> sleep
  - Always keep RESET button wake via EXT1

  Face detection engine ported from the magic-cube reference project
  (BMI160 SPI driver, ideal dodecahedron vectors, physical die remap table,
  stillness/settle detection).
*/

#include "HueMixLink.h"
#include "sec_device.h"
#include <Preferences.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_adc_cal.h>
#include <esp_ota_ops.h>
#include <esp_partition.h>
#include <esp_system.h>
#include "mbedtls/sha256.h"
#include <SPI.h>
#include <Ticker.h>

// --- GPIO PINS ---
// Every pin can be overridden per-board with a build flag, e.g. -DPIN_INT=33
#ifndef PIN_CS
#define PIN_CS      5    // BMI160 Chip Select (VSPI)
#endif
#ifndef PIN_SCK
#define PIN_SCK     18   // VSPI SCK
#endif
#ifndef PIN_MISO
#define PIN_MISO    19   // VSPI MISO (SDO)
#endif
#ifndef PIN_MOSI
#define PIN_MOSI    23   // VSPI MOSI (SDI)
#endif
#ifndef PIN_INT
#define PIN_INT     27   // BMI160 INT1 -> RTC GPIO for Deep Sleep Wakeup
#endif
#ifndef PIN_RESET
#define PIN_RESET   14   // Factory reset button
#endif
#ifndef PIN_LED
#define PIN_LED     4    // Status LED
#endif
#ifndef PIN_BATTERY
#define PIN_BATTERY 35   // Battery voltage ADC
#endif
#ifndef PIN_BAT_TYPE
#define PIN_BAT_TYPE 16  // Battery type detect: HIGH=CR123A, LOW=Li-Ion
#endif

#define LED_ACTIVE_HIGH HIGH

// --- BMI160 REGISTERS ---
#define REG_CHIP_ID       0x00
#define REG_PMU_STATUS    0x03
#define REG_DATA_START    0x0C // Burst read: 6 bytes Gyro + 6 bytes Accel
#define REG_INT_STATUS_0  0x1C // Interrupt status 0 (bit 2=anym, bit 6=orient, bit 7=flat)
#define REG_INT_STATUS    0x1F // Interrupt status 3
#define REG_ACC_CONF      0x40
#define REG_ACC_RANGE     0x41
#define REG_GYR_CONF      0x42
#define REG_GYR_RANGE     0x43
#define REG_INT_EN_0      0x50
#define REG_INT_OUT_CTRL  0x53
#define REG_INT_LATCH     0x54
#define REG_INT_MAP_0     0x55
#define REG_INT_MOTION_0  0x5F
#define REG_INT_MOTION_1  0x60
#define REG_INT_ORIENT_0  0x65
#define REG_INT_ORIENT_1  0x66
#define REG_INT_FLAT_0    0x67
#define REG_INT_FLAT_1    0x68
#define REG_CMD           0x7E

// --- SYSTEM COMMANDS (must match python/constants.py) ---
#define CMD_SET_D12_RETRIGGER 0x42  // payload[2..5] = same-face re-trigger threshold in ms (uint32 LE, 0 = report every roll)

// --- FACE DETECTION TUNING ---
// Table stillness (strict: rejects in-hand micro-tremor so holding it never sends)
#define GYRO_STILL_LIMIT     0.15f  // rad/s (~8.6 deg/s)
#define ACC_JITTER_LIMIT     0.025f // g jitter between samples
#define ACC_MIN              0.80f  // g (gravity sanity window)
#define ACC_MAX              1.20f
#define FACE_CONFIRM_DOT     0.82f  // adjacent dodecahedron faces dot ~0.45, so >0.82 is unambiguous
#define FACE_SETTLE_MS       900    // must rest solidly on a face this long before sending
#define IN_HAND_GLOW_MS      150    // minimum motion before alive-in-hand glow starts (ignores brief bumps)
#define MOTIONLESS_SLEEP_MS  3000   // resting motionless on edge/tilt -> sleep
// Awake idle poll (looser: ignores light desk vibrations during the 3s post-event window)
#define AWAKE_MOTION_GYRO    0.50f  // rad/s
#define AWAKE_MOTION_ACC     0.10f  // g
#define SAMPLE_INTERVAL_MS   20
#define DEFAULT_RETRIGGER_MS 2000UL // same-face re-trigger after this much in-hand motion
#define MAX_RETRIGGER_MS 60000UL    // sanity clamp on incoming threshold

// Conversion factors (+/- 4g range: 8192 LSB/g, +/- 500 deg/s range)
const float ACC_SCALE = 1.0f / 8192.0f; // in g's
const float GYR_SCALE = 500.0f / 32768.0f * (3.14159265f / 180.0f); // rad/s

// --- IDEAL DODECAHEDRON GEOMETRY ---
const float C_THETA = 0.4472136f; // cos(theta) = 1/sqrt(5)
const float S_THETA = 0.8944272f; // sin(theta) = 2/sqrt(5)
float DODECA_VECTORS[12][3];

// ------------------------------------------------------------------
// PHYSICAL D12 DIE REMAPPING TABLE (Opposites sum to 13)
// ------------------------------------------------------------------
const int MATH_TO_PHYSICAL[13] = {
  0,   // index 0 unused
  1,   // Math 1  -> Physical 1
  3,   // Math 2  -> Physical 3  (was swapped with 2)
  2,   // Math 3  -> Physical 2  (was swapped with 3)
  4,   // Math 4  -> Physical 4
  6,   // Math 5  -> Physical 6  (was swapped with 5)
  5,   // Math 6  -> Physical 5  (was swapped with 6)
  7,   // Math 7  -> Physical 7  (Opposite of 6: 13 - 6 = 7)
  8,   // Math 8  -> Physical 8  (Opposite of 5: 13 - 5 = 8)
  10,  // Math 9  -> Physical 10 (Opposite of 3: 13 - 3 = 10)
  11,  // Math 10 -> Physical 11 (Opposite of 2: 13 - 2 = 11)
  9,   // Math 11 -> Physical 9  (Opposite of 4: 13 - 4 = 9)
  12   // Math 12 -> Physical 12 (Opposite of 1: 13 - 1 = 12)
};

// --- LED BREATHING (for OTA & alive-in-hand PWM) ---
#define LED_PWM_FREQ 5000
#define LED_PWM_RESOLUTION 12
#define LED_PWM_MAX ((1 << LED_PWM_RESOLUTION) - 1)  // 4095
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

// --- D12 REPORT STATE ---
RTC_DATA_ATTR uint8_t lastReportedFace = 0xFF;  // 0xFF = never reported
uint32_t retriggerMs = DEFAULT_RETRIGGER_MS;    // same-face re-trigger threshold
uint32_t motionTimeMs = 0;                      // accumulated motion time since wake
uint8_t g_reportFace = 0;                       // face prepared for sendPacket
uint8_t g_reportConfidence = 0;
float lastPollAx = 0, lastPollAy = 0, lastPollAz = 0;
bool lastPollValid = false;

// Wakeup tracking
bool wakeupFromInt = false;
bool wakeupFromReset = false;
bool imuFault = false;  // BMI160 not responding over SPI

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
SPISettings spiSettings(1000000, MSBFIRST, SPI_MODE0);

// --- FUNCTION PROTOTYPES ---
void settleAndReport();
void sendPacket(uint8_t packetType, uint8_t action);
void goToSleepDice();

// --- LED FUNCTIONS ---
bool ledPwmActive = false;
float ledCurrentLevel = 0.0f; // Perceptual brightness 0.0..1.0

static inline uint32_t ledLevelToDuty(float level) {
  if (level <= 0.0f) return 0;
  if (level >= 1.0f) return LED_PWM_MAX;
  // Gamma 2.4 maps linear 0..1 to smooth human-eye brightness on 12-bit PWM
  float corrected = powf(level, 2.4f);
  return (uint32_t)(corrected * (float)LED_PWM_MAX + 0.5f);
}

void ledPwmBegin() {
  if (breathingActive || ledPwmActive) return;
  ledcAttach(PIN_LED, LED_PWM_FREQ, LED_PWM_RESOLUTION);
  ledPwmActive = true;
}

void ledPwmWriteLevel(float level) {
  if (breathingActive) return;
  if (!ledPwmActive) ledPwmBegin();
  if (level < 0.0f) level = 0.0f;
  if (level > 1.0f) level = 1.0f;
  ledCurrentLevel = level;
  uint32_t duty = ledLevelToDuty(level);
  ledcWrite(PIN_LED, LED_ACTIVE_HIGH ? duty : (LED_PWM_MAX - duty));
}

void ledPwmSlewTo(float target, float alpha = 0.16f) {
  ledPwmWriteLevel(ledCurrentLevel + (target - ledCurrentLevel) * alpha);
}

void ledPwmEnd() {
  if (!ledPwmActive) return;
  ledcWrite(PIN_LED, LED_ACTIVE_HIGH ? 0 : LED_PWM_MAX);
  ledcDetach(PIN_LED);
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, !LED_ACTIVE_HIGH);
  ledPwmActive = false;
  ledCurrentLevel = 0.0f;
}

void ledPwmFadeOut(uint16_t durationMs = 240) {
  if (breathingActive || !ledPwmActive || ledCurrentLevel <= 0.005f) {
    ledPwmEnd();
    return;
  }
  float start = ledCurrentLevel;
  const int steps = 24;
  uint16_t stepDelay = durationMs / steps;
  for (int i = 1; i <= steps; i++) {
    float t = 1.0f - ((float)i / (float)steps);
    ledPwmWriteLevel(start * t);
    delay(stepDelay);
  }
  ledPwmEnd();
}

void ledConfirmPulse() {
  if (breathingActive) return;
  ledPwmBegin();
  float start = ledCurrentLevel;
  // Smooth swell to full brightness (~110 ms)
  for (int i = 1; i <= 11; i++) {
    float t = (float)i / 11.0f;
    float ease = 1.0f - (1.0f - t) * (1.0f - t);
    ledPwmWriteLevel(start + (1.0f - start) * ease);
    delay(10);
  }
  // Silky perceptual fade to off (~380 ms)
  for (int i = 1; i <= 38; i++) {
    float t = 1.0f - ((float)i / 38.0f);
    ledPwmWriteLevel(t);
    delay(10);
  }
  ledPwmEnd();
  lastActivityTime = millis();
}

void triggerLed(int duration) {
  if (breathingActive) return;
  ledPwmEnd();
  digitalWrite(PIN_LED, LED_ACTIVE_HIGH);
  delay(duration);
  digitalWrite(PIN_LED, !LED_ACTIVE_HIGH);
  lastActivityTime = millis();
}

void ledBlink(int times, int delayMs) {
  if (breathingActive) return;
  ledPwmEnd();
  for(int i = 0; i < times; i++) {
    digitalWrite(PIN_LED, LED_ACTIVE_HIGH);
    delay(delayMs);
    digitalWrite(PIN_LED, !LED_ACTIVE_HIGH);
    delay(delayMs);
  }
}

void updateBreathing() {
  breathingBrightness += breathingDirection * 8;
  if (breathingBrightness >= 255) {
    breathingBrightness = 255;
    breathingDirection = -1;
  } else if (breathingBrightness <= 0) {
    breathingBrightness = 0;
    breathingDirection = 1;
  }

  uint32_t duty = ledLevelToDuty((float)breathingBrightness / 255.0f);
  ledcWrite(PIN_LED, LED_ACTIVE_HIGH ? duty : (LED_PWM_MAX - duty));
}

void startLedBreathing() {
  ledPwmEnd();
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

  // Send OTA_READY response with actual firmware size to confirm readiness (dual-stack v1/v2)
  HueMixLinkPacket ready;
  memset(&ready, 0, sizeof(HueMixLinkPacket));
  ready.type = PKT_OTA_READY;
  WiFi.macAddress(ready.sourceMAC);
  memset(ready.targetMAC, 0xFF, 6);
  ready.payload.otaReady.firmware_size = expected_firmware_size;
  ready.payload.otaReady.battery_mv = battery_mv;
  ready.signature = calculateHash(ready.payload.raw, 185, HOME_ID);

  uint8_t readyTxBuf[sizeof(HueMixLinkPacket)];
  size_t readyTxLen = 0;
  if (sec_device_is_v2(&secState)) {
    Payload_OtaReady r = {};
    r.firmware_size = expected_firmware_size;
    r.battery_mv = battery_mv;
    const uint8_t backendMac[6] = {0, 0, 0, 0, 0, 0};
    readyTxLen = sec_device_encode_tx(
        &secState, &secCounter, PKT_OTA_READY, ready.sourceMAC, backendMac, 0,
        (const uint8_t*)&r, sizeof(r), readyTxBuf, sizeof(readyTxBuf)
    );
  } else {
    memcpy(readyTxBuf, &ready, sizeof(ready));
    readyTxLen = sizeof(ready);
  }

  // Try sending to gateways sequentially
  bool sent = false;
  int successfulGatewayIndex = -1;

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

  // Check chunk order: accept current or future chunks, ignore duplicates
  if (chunk_idx < expected_chunk_index) {
    // This is a duplicate chunk we already received - ignore it silently
    Serial.printf("[OTA] Ignoring duplicate chunk %d (already at %d)\n", chunk_idx, expected_chunk_index);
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
    Serial.printf("[OTA] Set boot failed: %d\n", err);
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
    const uint8_t backendMac[6] = {0, 0, 0, 0, 0, 0};
    ackTxLen = sec_device_encode_tx(
        &secState, &secCounter, PKT_OTA_CHUNK_ACK, ack.sourceMAC, backendMac, 0,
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

// ------------------------------------------------------------------
// BMI160 SPI DRIVER (ported from magic-cube reference)
// ------------------------------------------------------------------
void writeReg(uint8_t reg, uint8_t val) {
  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  delayMicroseconds(10);
  SPI.transfer(reg & 0x7F);
  SPI.transfer(val);
  delayMicroseconds(10);
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
}

uint8_t readReg(uint8_t reg) {
  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  delayMicroseconds(10);
  SPI.transfer(reg | 0x80);
  uint8_t val = SPI.transfer(0x00);
  delayMicroseconds(10);
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
  return val;
}

void readSensor(float &ax, float &ay, float &az, float &gx, float &gy, float &gz) {
  uint8_t raw[12];

  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  delayMicroseconds(10);

  SPI.transfer(REG_DATA_START | 0x80);
  for (int i = 0; i < 12; i++) {
    raw[i] = SPI.transfer(0x00);
  }

  delayMicroseconds(10);
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();

  int16_t raw_gx = (int16_t)((raw[1] << 8) | raw[0]);
  int16_t raw_gy = (int16_t)((raw[3] << 8) | raw[2]);
  int16_t raw_gz = (int16_t)((raw[5] << 8) | raw[4]);

  int16_t raw_ax = (int16_t)((raw[7] << 8) | raw[6]);
  int16_t raw_ay = (int16_t)((raw[9] << 8) | raw[8]);
  int16_t raw_az = (int16_t)((raw[11] << 8) | raw[10]);

  gx = raw_gx * GYR_SCALE;
  gy = raw_gy * GYR_SCALE;
  gz = raw_gz * GYR_SCALE;

  ax = raw_ax * ACC_SCALE;
  ay = raw_ay * ACC_SCALE;
  az = raw_az * ACC_SCALE;
}

bool initBMI160() {
  // Diagnostics: a floating MISO (no chip / wrong pins) reads 0x00 or 0xFF
  uint8_t chipId = readReg(REG_CHIP_ID);
  Serial.printf("[IMU] Chip ID: 0x%02X\n", chipId);
  if (chipId == 0x00 || chipId == 0xFF) {
    Serial.println("[IMU] ERROR: BMI160 not responding over SPI! Check wiring/pins.");
    imuFault = true;
    return false;
  }

  digitalWrite(PIN_CS, LOW);
  delayMicroseconds(10);
  digitalWrite(PIN_CS, HIGH);
  delay(10);
  readReg(0x7F);
  delay(10);

  writeReg(REG_CMD, 0xB6);  // Soft reset
  delay(80);

  readReg(0x7F);
  delay(10);

  writeReg(REG_CMD, 0x11); // ACC normal mode
  delay(50);

  for (int i = 0; i < 20; i++) {
    uint8_t pmu = readReg(REG_PMU_STATUS);
    if ((pmu & 0x30) == 0x10) break;
    delay(10);
  }

  writeReg(REG_ACC_RANGE, 0x05); // +/- 4g
  delay(5);
  writeReg(REG_GYR_RANGE, 0x02); // +/- 500 deg/s
  delay(5);

  writeReg(REG_ACC_CONF, 0x28);  // 100 Hz ODR
  writeReg(REG_GYR_CONF, 0x28);

  return true;
}

void wakeBMI160() {
  writeReg(REG_CMD, 0x11);  // ACC normal mode
  delay(10);
  writeReg(REG_CMD, 0x15);  // GYR normal mode (datasheet startup up to 80 ms)
  delay(80);
}

// Arm orientation-change + high-threshold any-motion interrupts and put IMU in low power
void setupAnyMotionSleep() {
  // Orientation interrupt: wakes on real sustained tilts (>100ms) across XY quadrants
  // or up/down flips. blocking=0b11 + 187.5mg hysteresis rejects desk taps/vibrations.
  writeReg(REG_INT_ORIENT_0, 0x3C);   // hyst=3 (187.5mg), blocking=0b11 (tap/spike reject + 100ms), symmetrical
  writeReg(REG_INT_ORIENT_1, 0x48);   // ud_en=1 (up/down included), theta=8 (~5.6 deg)

  // High-threshold any-motion fallback: only catches real rolls between faces sharing
  // an orientation quadrant (e.g. 2<->3, 10<->11) without waking on desk taps
  writeReg(REG_INT_MOTION_0, 0x03);   // 4 consecutive samples
  writeReg(REG_INT_MOTION_1, 0x18);   // ~375mg threshold at +/- 4g

  // Note: INT_FLAT intentionally omitted - its 640ms hold timer fires after entering sleep.
  writeReg(REG_INT_EN_0, 0x47);       // Enable orient (6), any-motion x/y/z (2..0)
  writeReg(REG_INT_MAP_0, 0x44);      // Map orient (6), any-motion (2) -> INT1
  writeReg(REG_INT_OUT_CTRL, 0x0A);   // INT1 active high, push-pull
  writeReg(REG_INT_LATCH, 0x0F);      // Latched

  writeReg(REG_CMD, 0x14); // GYR suspend
  delay(5);
  writeReg(REG_CMD, 0x12); // ACC low-power mode (~15 uA)
  delay(150);              // Wait past INT_ORIENT's 100ms initial evaluation window
  writeReg(REG_CMD, 0xB1); // INT_RESET: clear initial orient latch so INT1 starts LOW
  delay(5);
}

// ------------------------------------------------------------------
// FACE DETECTION (ported from magic-cube reference)
// ------------------------------------------------------------------
// BMI160 (U2, rotated 90 deg on the pentagonal PCB) sits 36 deg off in yaw
// relative to the 0/36 deg reference crowns, so rotate both crowns by -36 deg
// to align the ideal normals with the physical faces.
const float D12_YAW_OFFSET_DEG = -36.0f;

void computeIdealDodecahedronVectors() {
  // Face 1: Top (+Z)
  DODECA_VECTORS[0][0] = 0.0f;
  DODECA_VECTORS[0][1] = 0.0f;
  DODECA_VECTORS[0][2] = 1.0f;

  // Faces 2 to 6: Upper crown of 5 faces (tilted at 63.43 degrees from +Z)
  for (int k = 0; k < 5; k++) {
    float alpha = (D12_YAW_OFFSET_DEG + k * 72.0f) * (3.14159265f / 180.0f);
    DODECA_VECTORS[k + 1][0] = S_THETA * cos(alpha);
    DODECA_VECTORS[k + 1][1] = S_THETA * sin(alpha);
    DODECA_VECTORS[k + 1][2] = C_THETA;
  }

  // Faces 7 to 11: Lower crown of 5 faces (tilted at 63.43 degrees from -Z, offset by 36 deg)
  for (int k = 0; k < 5; k++) {
    float beta = (D12_YAW_OFFSET_DEG + 36.0f + k * 72.0f) * (3.14159265f / 180.0f);
    DODECA_VECTORS[k + 6][0] = S_THETA * cos(beta);
    DODECA_VECTORS[k + 6][1] = S_THETA * sin(beta);
    DODECA_VECTORS[k + 6][2] = -C_THETA;
  }

  // Face 12: Bottom (-Z)
  DODECA_VECTORS[11][0] = 0.0f;
  DODECA_VECTORS[11][1] = 0.0f;
  DODECA_VECTORS[11][2] = -1.0f;
}

int detectFace(float ax, float ay, float az, float &bestConfidence) {
  float norm = sqrt(ax * ax + ay * ay + az * az);
  if (norm < 0.1f) return 0;

  float ux = ax / norm;
  float uy = ay / norm;
  float uz = az / norm;

  int bestMathFace = 0;
  bestConfidence = -1.0f;

  for (int i = 0; i < 12; i++) {
    float dot = ux * DODECA_VECTORS[i][0] + uy * DODECA_VECTORS[i][1] + uz * DODECA_VECTORS[i][2];
    if (dot > bestConfidence) {
      bestConfidence = dot;
      bestMathFace = i + 1; // 1 to 12 in geometric order
    }
  }

  // Translate to physical die number
  if (bestMathFace >= 1 && bestMathFace <= 12) {
    return MATH_TO_PHYSICAL[bestMathFace];
  }

  return 0;
}

// ------------------------------------------------------------------
// SETTLE ENGINE (Stillness Detection + Report Decision)
// Blocks until a face is confirmed (and reported per rules) or the die
// rests motionless on an edge/tilt for 3s.
// ------------------------------------------------------------------
void settleAndReport() {
  if (HOME_ID == 0) {
    // Unpaired devices do not report motion. Pairing happens via the RESET
    // button (single press -> HELLO broadcast).
    Serial.println("[D12] Unpaired - motion reporting disabled. Single-press RESET to pair.");
    lastActivityTime = millis();
    return;
  }

  Serial.println("[D12] Measuring - place on a face...");

  unsigned long stableFaceStart = 0;
  unsigned long motionlessStart = millis();
  unsigned long lastSampleMs = millis();
  unsigned long glowStartMs = 0;
  bool inHandGlowActive = false;
  int candidateFace = 0;

  // Seed baseline accel so the first sample doesn't look like a 1g jump from (0,0,0)
  float lastAx = 0, lastAy = 0, lastAz = 0, dummyGx = 0, dummyGy = 0, dummyGz = 0;
  readSensor(lastAx, lastAy, lastAz, dummyGx, dummyGy, dummyGz);
  delay(SAMPLE_INTERVAL_MS);
  lastSampleMs = millis();

  while (true) {
    float ax, ay, az, gx, gy, gz;
    readSensor(ax, ay, az, gx, gy, gz);

    unsigned long now = millis();
    unsigned long dt = now - lastSampleMs;
    lastSampleMs = now;

    float gyroMag  = sqrt(gx*gx + gy*gy + gz*gz);
    float totalAcc = sqrt(ax*ax + ay*ay + az*az); // in g's

    float deltaAcc = sqrt(pow(ax - lastAx, 2) + pow(ay - lastAy, 2) + pow(az - lastAz, 2));
    lastAx = ax; lastAy = ay; lastAz = az;

    // Physical stillness:
    // 1. Gyro is quiet (< 0.35 rad/s)
    // 2. Acceleration is steady (< 0.05 g jitter)
    // 3. Gravity magnitude sits around 1.0g (0.80 to 1.20 g)
    bool isStationary = (gyroMag < GYRO_STILL_LIMIT) && (deltaAcc < ACC_JITTER_LIMIT) &&
                        (totalAcc > ACC_MIN && totalAcc < ACC_MAX);

    if (isStationary) {
      float confidence = 0.0f;
      int instantFace = detectFace(ax, ay, az, confidence);

      // In a dodecahedron, adjacent faces have a dot product of ~0.45.
      // A threshold of > 0.82 guarantees clean detection of the true face.
      if (instantFace != 0 && confidence > FACE_CONFIRM_DOT) {
        if (instantFace != candidateFace) {
          candidateFace = instantFace;
          stableFaceStart = now;
        } else {
          unsigned long settledFor = now - stableFaceStart;

          // While settling on a face, gently glide the glow down to a soft hold
          if (inHandGlowActive && settledFor >= 150 && settledFor < FACE_SETTLE_MS) {
            ledPwmSlewTo(0.18f, 0.10f);
          } else if (inHandGlowActive && settledFor < 150) {
            // Brief pauses in hand keep breathing smoothly without stepping
            float phase = (float)(now - glowStartMs) * (2.0f * 3.14159265f / 1800.0f);
            float wave = 0.5f - 0.5f * cosf(phase);
            ledPwmSlewTo(0.14f + 0.44f * wave, 0.14f);
          }

          if (settledFor >= FACE_SETTLE_MS) {
            // Face confirmed!
            bool isNewFace = ((uint8_t)candidateFace != lastReportedFace);

            Serial.printf("[D12] CONFIRMED: Face %d is UP (Match: %.1f%%, motion: %lu ms, %s)\n",
              candidateFace, confidence * 100.0f, (unsigned long)motionTimeMs,
              isNewFace ? "new face" : "same face");

            if (isNewFace || motionTimeMs >= retriggerMs) {
              // New faces always report so flips stay responsive. Same-face
              // re-triggers require continuous in-hand motion since the die
              // last rested (desk taps and nudges never reach the threshold).
              g_reportFace = (uint8_t)candidateFace;
              float conf255 = confidence * 255.0f;
              if (conf255 > 255.0f) conf255 = 255.0f;
              if (conf255 < 0.0f) conf255 = 0.0f;
              g_reportConfidence = (uint8_t)conf255;
              lastReportedFace = (uint8_t)candidateFace;

              sendPacket(PKT_D12_EVENT, ACT_D12_FACE_UP);

              // Require fresh in-hand motion before the next same-face report
              motionTimeMs = 0;
            } else {
              Serial.println("[D12] Same face, brief tap - no report");
              ledPwmFadeOut(150);
              // Same-face without enough in-hand motion: forget the accumulated
              // nudges so brief taps never stack up toward the threshold.
              motionTimeMs = 0;
            }

            lastActivityTime = millis();
            return;
          }
        }
      } else {
        candidateFace = 0;
        stableFaceStart = millis();
        if (inHandGlowActive) {
          ledPwmSlewTo(0.14f, 0.08f);
        }
      }

      // 3-SECOND STILLNESS SLEEP:
      // If resting motionless on an edge or tilted surface for 3s
      if (millis() - motionlessStart >= MOTIONLESS_SLEEP_MS) {
        Serial.println("[D12] Motionless for 3s (not flat on a face). No report.");
        ledPwmFadeOut(200);
        // The die has clearly come to rest - forget any partial motion
        motionTimeMs = 0;
        lastActivityTime = millis();
        return;
      }

    } else {
      // Actively moving in hand! Reset timers, accumulate motion time
      motionlessStart = millis();
      candidateFace = 0;
      stableFaceStart = millis();
      motionTimeMs += dt;

      // Alive-in-hand soft breathing glow (only after IN_HAND_GLOW_MS so brief bumps stay dark)
      if (motionTimeMs >= IN_HAND_GLOW_MS) {
        if (!inHandGlowActive) {
          inHandGlowActive = true;
          glowStartMs = now;
        }
        // Smooth perceptual breath between 0.14 and 0.58 (~1.8s period, gamma-corrected 12-bit)
        float phase = (float)(now - glowStartMs) * (2.0f * 3.14159265f / 1800.0f);
        float wave = 0.5f - 0.5f * cosf(phase); // starts smoothly at 0
        float target = 0.14f + 0.44f * wave;
        ledPwmSlewTo(target, 0.14f);
      }
    }

    delay(SAMPLE_INTERVAL_MS);
  }
}

// --- PACKET SENDING ---
void sendPacket(uint8_t packetType, uint8_t action) {
  HueMixLinkPacket pkt;
  memset(&pkt, 0, sizeof(HueMixLinkPacket));
  pkt.type = packetType;
  pkt.msgID = 0;
  memset(pkt.targetMAC, 0, 6);
  WiFi.macAddress(pkt.sourceMAC);

  if (packetType == PKT_D12_EVENT) {
    pkt.payload.d12.action = action;
    pkt.payload.d12.battery_mv = battery_mv;
    pkt.payload.d12.face = g_reportFace;
    pkt.payload.d12.confidence = g_reportConfidence;

    #ifdef FIRMWARE_VERSION
      const char* ver = FIRMWARE_VERSION;
      uint8_t major = 0, minor = 0, patch = 0;
      sscanf(ver, "%hhu.%hhu.%hhu", &major, &minor, &patch);
      pkt.payload.d12.version_major = major;
      pkt.payload.d12.version_minor = minor;
      pkt.payload.d12.version_patch = patch;
    #else
      pkt.payload.d12.version_major = 0;
      pkt.payload.d12.version_minor = 0;
      pkt.payload.d12.version_patch = 0;
    #endif

    uint8_t platformFlags = 0;
    #if defined(ESP8266)
      platformFlags |= PLATFORM_FLAG_ESP8266;
    #endif
    if (digitalRead(PIN_BAT_TYPE) == HIGH) {
      platformFlags |= PLATFORM_FLAG_BATTERY_CR123A;
    }
    pkt.payload.d12.platform = platformFlags;

    pkt.signature = calculateHash(pkt.payload.raw, 185, HOME_ID);
  } else if (packetType == PKT_HELLO) {
    pkt.payload.raw[0] = DEV_D12;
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
    if (digitalRead(PIN_BAT_TYPE) == HIGH) {
      platformFlags |= PLATFORM_FLAG_BATTERY_CR123A;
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
    uint8_t v2Wire[128];
    size_t v2Len = 0;
    const uint8_t* txPtr = (const uint8_t*)&pkt;
    size_t txLen = sizeof(pkt);
    if (sec_device_is_v2(&secState) && packetType == PKT_D12_EVENT) {
      const uint8_t backendMac[6] = {0, 0, 0, 0, 0, 0};
      v2Len = sec_device_encode_tx(
          &secState, &secCounter, PKT_D12_EVENT, pkt.sourceMAC, backendMac, 0,
          (const uint8_t*)&pkt.payload.d12, sizeof(Payload_D12),
          v2Wire, sizeof(v2Wire)
      );
      if (v2Len == 0) {
        Serial.println("[D12] SECURITY_PANIC: halting TX");
        ledBlink(6, 80);
        return;
      }
      txPtr = v2Wire;
      txLen = v2Len;
    }

    for(int i = 0; i < gateways.count; i++) {
      Serial.printf("[D12] Attempt %d/%d (%s): %02X:%02X:%02X:%02X:%02X:%02X\n", i+1, gateways.count,
        (v2Len > 0) ? "v2" : "v1",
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
          Serial.println("[D12]   ACK received!");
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
        ledConfirmPulse();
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
      pairRequested = true;
      pairRequestTime = millis();
      // Use the same retry + short ACK wait strategy for pairing HELLO.
      Serial.printf("[D12][HELLO] Broadcast");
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
      Serial.printf("[D12] PAIRED v2! ID: 0x%X\n", HOME_ID);
    } else if (res == SEC_RX_DATA_V2 && hdr.type == PKT_SYS_CMD) {
      uint8_t rspBuf[96];
      size_t rspLen = 0;
      if (sec_device_handle_set_pin_cmd(&secState, &secCounter, myMac, pt, pt_len, rspBuf, sizeof(rspBuf), &rspLen)) {
        lastActivityTime = millis();
        esp_now_peer_info_t p = {}; memcpy(p.peer_addr, mac, 6); p.channel = HUEMIXLINK_CHANNEL; p.encrypt = false;
        if (!esp_now_is_peer_exist(mac)) esp_now_add_peer(&p);
        esp_now_send(mac, rspBuf, rspLen);
        Serial.println("[D12] Processed v2 CMD_SET_PIN and sent ACK");
      } else if (pt_len >= 6 && pt[0] == CMD_SET_D12_RETRIGGER) {
        uint32_t ms = 0;
        memcpy(&ms, pt + 2, sizeof(uint32_t));
        if (ms > MAX_RETRIGGER_MS) ms = MAX_RETRIGGER_MS;
        retriggerMs = ms;
        prefs.putUInt("retrig", retriggerMs);
        lastActivityTime = millis();
        Serial.printf("[D12] (v2) Same-face re-trigger threshold set to %lu ms\n", (unsigned long)retriggerMs);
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
      lastActivityTime = millis();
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
    } else if (res == SEC_RX_DATA_V2 && hdr.type == PKT_GW_LIST_UPD && pt_len >= sizeof(Payload_GatewayList)) {
      memcpy(&gateways, pt, sizeof(Payload_GatewayList));
      saveGateways();
      lastActivityTime = millis();
      Serial.printf("[GW] (v2) Gateway list updated: %d gateways\n", gateways.count);
    }
    return;
  }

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
          Serial.printf("[D12] SECURITY: Invalid signature on gateway list. Expected 0x%08X, got 0x%08X\n", expected_sig, pkt.signature);
          Serial.println("[D12] Rejected unauthorized gateway list");
          return;
        }
      }

      Serial.printf("[D12] Server sent %d gateways:\n", pkt.payload.gwList.count);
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
    if (HOME_ID != 0) {
      uint32_t expected_sig = calculateHash(pkt.payload.raw, 185, HOME_ID);
      if (pkt.signature == expected_sig) {
        uint8_t cmd = pkt.payload.sys.cmd;
        if (cmd == CMD_SET_D12_RETRIGGER) {
          // Threshold is a uint32 LE at payload offset 2 (milliseconds)
          uint32_t ms = 0;
          memcpy(&ms, pkt.payload.raw + 2, sizeof(uint32_t));
          if (ms > MAX_RETRIGGER_MS) ms = MAX_RETRIGGER_MS;
          retriggerMs = ms;
          prefs.putUInt("retrig", retriggerMs);
          Serial.printf("[D12] Same-face re-trigger threshold set to %lu ms\n", (unsigned long)retriggerMs);
        } else if (cmd == CMD_UPGRADE_TO_V2 && !sec_device_is_v2(&secState)) {
          pendingUpgradeHello = true;
          lastActivityTime = millis();
          Serial.println("[D12] Received CMD_UPGRADE_TO_V2; scheduling v2 HELLO");
        }
      }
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
        Serial.printf("[D12] SECURITY: Invalid OTA signature. Expected 0x%08X, got 0x%08X\n", expected_sig, pkt.signature);
        Serial.println("[D12] Rejected unauthorized OTA packet");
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
void goToSleepDice() {
  sec_counter_prepare_sleep(&secCounter);
  if (HOME_ID == 0) {
    // Unpaired devices should not wake from motion (same as the motion sensor).
    // Pairing happens via the RESET button. Suspend the accelerometer too so
    // the IMU draws near-zero current and cannot fire any-motion.
    Serial.println("Going to sleep with RESET wakeup only (unpaired)");
    Serial.flush();

    if (!imuFault) {
      writeReg(REG_CMD, 0x14); // GYR suspend
      delay(5);
      writeReg(REG_CMD, 0x10); // ACC suspend
      delay(5);
    }
  } else {
    if (!imuFault) {
      // Clear any latched interrupt so the wake pin doesn't stay high.
      for (int i = 0; i < 25; i++) {
        writeReg(REG_CMD, 0xB1); // INT_RESET
        readReg(REG_INT_STATUS);
        delay(5);
        if (digitalRead(PIN_INT) == LOW) break;
      }
      setupAnyMotionSleep();
      // If the die moved again while arming, the INT fired once more - clear it
      // so we don't loop-wake, but only after confirming it is low.
      for (int i = 0; i < 25; i++) {
        if (digitalRead(PIN_INT) == LOW) break;
        writeReg(REG_CMD, 0xB1); // INT_RESET
        readReg(REG_INT_STATUS);
        delay(5);
      }
      Serial.printf("[D12] INT pin level before sleep: %d\n", digitalRead(PIN_INT));
      Serial.println("Going to sleep with orientation/motion wakeup (EXT1)");
    } else {
      Serial.println("[D12] IMU fault - arming RESET-button wake only!");
    }
    Serial.flush();
  }

  stopLedBreathing();
  ledPwmEnd();
  pinMode(PIN_LED, INPUT);
  WiFi.mode(WIFI_OFF);
  btStop();

  // Sensor works with EXT1: BMI160 any-motion INT1 wakes the device together
  // with the reset button (ANY_HIGH). Unpaired/faulty IMU -> RESET button only.
  uint64_t wakeMask = ((HOME_ID != 0 && !imuFault) ? ((uint64_t)1 << PIN_INT) : 0) | ((uint64_t)1 << PIN_RESET);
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
  Serial.println("\n--- D12 DICE WAKE ---");

  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  pinMode(PIN_MISO, INPUT);
  pinMode(PIN_INT, INPUT_PULLDOWN);
  pinMode(PIN_RESET, INPUT);
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_BAT_TYPE, INPUT_PULLDOWN);
  digitalWrite(PIN_LED, !LED_ACTIVE_HIGH);
  analogRead(PIN_BATTERY);  // Dummy read to initialize ADC

  // Initialize ADC (12-bit resolution = 0-4095)
  analogSetWidth(12);
  analogSetPinAttenuation(PIN_BATTERY, ADC_2_5db);
  esp_adc_cal_characterize(ADC_UNIT_1, ADC_ATTEN_DB_2_5, ADC_WIDTH_BIT_12, 1100, &adc_chars_battery);

  getBatteryVoltage();
  Serial.println("[SETUP] ADC initialization complete");

  // BMI160 setup
  SPI.begin(PIN_SCK, PIN_MISO, PIN_MOSI, PIN_CS);
  delay(50);
  uint8_t wakeIntStatus = readReg(REG_INT_STATUS_0);
  Serial.printf("[IMU] Wake INT_STATUS_0: 0x%02X (anym=%d orient=%d)\n",
    wakeIntStatus, (wakeIntStatus >> 2) & 1, (wakeIntStatus >> 6) & 1);
  computeIdealDodecahedronVectors();
  if (!initBMI160()) {
    // No IMU = no motion wake possible. Blink a fault pattern so the problem
    // is visible, then continue (sleep will arm RESET-button wake only).
    Serial.println("[SETUP] IMU fault detected!");
    ledBlink(3, 300);
  } else {
    wakeBMI160();
  }

  prefs.begin("huemixlink", false);
  HOME_ID = prefs.getUInt("hid", 0);
  prefs.getBytes("gw", &gateways, sizeof(gateways));
  retriggerMs = prefs.getUInt("retrig", DEFAULT_RETRIGGER_MS);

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
    int wakeupPin = getWakeupPin();

    if (wakeupPin == PIN_RESET) {
      wakeupFromReset = true;
      motionTimeMs = 0;
      Serial.println("Wakeup: RESET button (EXT1)");
      // Handle reset button in main loop
    } else {
      // IMU INT1 wakes via EXT1 (ANY_HIGH, shared mask with the reset button)
      // Stay dark on wake - LED only glows once real in-hand motion is detected.
      wakeupFromInt = true;
      motionTimeMs = 0;
      Serial.println("Wakeup: BMI160 orient/motion (EXT1)");
    }
  } else if (wakeupReason == ESP_SLEEP_WAKEUP_EXT0) {
    // Legacy path: earlier builds armed the IMU INT via EXT0
    wakeupFromInt = true;
    motionTimeMs = 0;
    Serial.println("Wakeup: BMI160 orient/motion (EXT0)");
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
    goToSleepDice();
  }

  Serial.printf("HOME_ID: 0x%08X\n", HOME_ID);
  Serial.printf("Battery: %d mV\n", battery_mv);
  Serial.printf("Gateways: %d\n", gateways.count);
  Serial.printf("Re-trigger threshold: %lu ms\n", (unsigned long)retriggerMs);
  Serial.printf("Last reported face: %d\n", (lastReportedFace == 0xFF) ? -1 : (int)lastReportedFace);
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

  // Handle the motion-wakeup settle: detect face and (maybe) report
  if (wakeupFromInt) {
    wakeupFromInt = false;
    lastActivityTime = millis();
    settleAndReport();
    lastPollValid = false;
  }

  // Handle OTA mode timeouts
  if (ota_mode) {
    if (otaState == OTA_WAITING_NOTIFY) {
      // Waiting for NOTIFY packet - timeout after 30 seconds
      if (millis() - ota_wake_time > 30000) {
        Serial.println("[OTA] No NOTIFY received within 30s, returning to normal");
        abortOta("NOTIFY timeout");
        goToSleepDice();
      }
    } else if (otaState == OTA_RECEIVING) {
      // Actively receiving chunks - timeout if no activity for 30 seconds
      if (millis() - last_ota_activity > 30000) {
        Serial.println("[OTA] No chunk received for 30s, aborting");
        abortOta("Chunk timeout");
        goToSleepDice();
      }
      // Overall OTA timeout - 10 minutes from start
      if (millis() - ota_wake_time > 600000) {
        Serial.println("[OTA] Overall timeout (10 min), aborting");
        abortOta("Overall timeout");
        goToSleepDice();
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

        // Send OTA_READY announcement (dual-stack v1/v2)
        HueMixLinkPacket ready;
        memset(&ready, 0, sizeof(ready));
        ready.type = PKT_OTA_READY;
        WiFi.macAddress(ready.sourceMAC);
        memset(ready.targetMAC, 0xFF, 6);
        ready.payload.otaReady.firmware_size = 0;
        ready.payload.otaReady.battery_mv = battery_mv;
        ready.signature = calculateHash(ready.payload.raw, 185, HOME_ID);

        uint8_t readyTxBuf[sizeof(HueMixLinkPacket)];
        size_t readyTxLen = 0;
        if (sec_device_is_v2(&secState)) {
          Payload_OtaReady r = {};
          r.firmware_size = 0;
          r.battery_mv = battery_mv;
          const uint8_t backendMac[6] = {0, 0, 0, 0, 0, 0};
          readyTxLen = sec_device_encode_tx(
              &secState, &secCounter, PKT_OTA_READY, ready.sourceMAC, backendMac, 0,
              (const uint8_t*)&r, sizeof(r), readyTxBuf, sizeof(readyTxBuf)
          );
        } else {
          memcpy(readyTxBuf, &ready, sizeof(ready));
          readyTxLen = sizeof(ready);
        }

        // Try sending to gateways sequentially
        bool sent = false;
        int successfulGatewayIndex = -1;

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
        prefs.clear();
        sec_device_on_factory_reset(&secState);
        HOME_ID = 0;
        gateways.count = 0;
        lastReportedFace = 0xFF;
        retriggerMs = DEFAULT_RETRIGGER_MS;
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
    sendPacket(PKT_D12_EVENT, ACT_SYNC);
    lastActivityTime = millis();
    homeSetupDone = false;
  }

  // While awake: keep watching for more rolls so quick successive rolls
  // (before the device sleeps again) are not missed.
  static unsigned long lastMotionPollMs = 0;
  if (!ota_mode && !imuFault && HOME_ID != 0 && millis() - lastMotionPollMs >= 50) {
    lastMotionPollMs = millis();

    float ax, ay, az, gx, gy, gz;
    readSensor(ax, ay, az, gx, gy, gz);

    float gyroMag = sqrt(gx*gx + gy*gy + gz*gz);
    float deltaAcc = 0.0f;
    if (lastPollValid) {
      deltaAcc = sqrt(pow(ax - lastPollAx, 2) + pow(ay - lastPollAy, 2) + pow(az - lastPollAz, 2));
    }
    lastPollAx = ax; lastPollAy = ay; lastPollAz = az;
    lastPollValid = true;

    if (gyroMag > AWAKE_MOTION_GYRO || deltaAcc > AWAKE_MOTION_ACC) {
      Serial.println("[D12] Movement while awake - re-running settle");
      lastActivityTime = millis();
      settleAndReport();
      lastPollValid = false;
      lastMotionPollMs = millis();
    }
  }

  // If not in OTA mode and idle, go to sleep
  if (!ota_mode && millis() - lastActivityTime > 3000) {
    goToSleepDice();
  }

  delay(10);
}
