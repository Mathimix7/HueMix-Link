#include "light_sensor.h"
#include <Wire.h>
#include <math.h>

// VEML7700 I2C definitions
static constexpr uint8_t  VEML7700_ADDR         = 0x10;
static constexpr uint8_t  VEML7700_REG_ALS_CONF = 0x00;
static constexpr uint8_t  VEML7700_REG_PSM      = 0x03;
static constexpr uint8_t  VEML7700_REG_ALS      = 0x04;

// ALS_CONF_0 bit fields (Vishay VEML7700 datasheet)
static constexpr uint16_t VEML_GAIN_1    = (0x00u << 11);
static constexpr uint16_t VEML_GAIN_2    = (0x01u << 11);
static constexpr uint16_t VEML_GAIN_1_8  = (0x02u << 11);
static constexpr uint16_t VEML_GAIN_1_4  = (0x03u << 11);

static constexpr uint16_t VEML_IT_25MS   = (0x0Cu << 6);
static constexpr uint16_t VEML_IT_50MS   = (0x08u << 6);
static constexpr uint16_t VEML_IT_100MS  = (0x00u << 6);

static constexpr uint16_t VEML_SD_ON     = 0x0000u;
static constexpr uint16_t VEML_SD_OFF    = 0x0001u;

// Q1 on Motion/Door PCBs is an AO3407A P-channel MOSFET with Gate pulled up to +3.3V:
// LOW = I2C rail ON, HIGH = I2C rail OFF.
static constexpr uint8_t I2C_POWER_ON  = LOW;
static constexpr uint8_t I2C_POWER_OFF = HIGH;

// Cached across ESP32 deep sleep so LDR-only boards never touch I2C on wakeup.
RTC_DATA_ATTR static uint8_t s_detectedSensor = LIGHT_SENSOR_UNKNOWN;

// Home-calibrated Lux -> 0-10 thresholds (~2x per step, matching human perception):
//  0: < 1 lx       (pitch dark / blackout)
//  1: 1 - 2.9 lx   (very dim / nightlight)
//  2: 3 - 7.9 lx   (dim twilight / hallway spill)
//  3: 8 - 17.9 lx  (early dusk / moody room)
//  4: 18 - 34.9 lx (dim indoor / shadows)
//  5: 35 - 69.9 lx (moderate indoor / cloudy — default threshold)
//  6: 70 - 139.9 lx(comfortable ambient indoor)
//  7: 140 - 279.9 lx (well-lit indoor room)
//  8: 280 - 549.9 lx (bright indoor / sunny room)
//  9: 550 - 1099.9 lx (very bright indoor / near window)
// 10: >= 1100 lx   (direct sunlight / very bright)
uint8_t luxToLightLevel(float lux) {
  static const float kThresholds[10] = {
    1.0f, 3.0f, 8.0f, 18.0f, 35.0f, 70.0f, 140.0f, 280.0f, 550.0f, 1100.0f
  };
  if (lux < 0.0f) return 0;
  for (uint8_t lvl = 0; lvl < 10; lvl++) {
    if (lux < kThresholds[lvl]) {
      return lvl;
    }
  }
  return 10;
}

static void i2cPowerOn(uint8_t pinI2cCtrl, uint8_t pinSda, uint8_t pinScl) {
  pinMode(pinI2cCtrl, OUTPUT);
  digitalWrite(pinI2cCtrl, I2C_POWER_ON);
  delay(5);  // Allow VEML7700 + pull-ups to power up (datasheet t_startup >= 2.5ms)
  Wire.begin(pinSda, pinScl);
  Wire.setClock(100000);
  Wire.setTimeOut(50);
}

static void i2cPowerOff(uint8_t pinI2cCtrl, uint8_t pinSda, uint8_t pinScl) {
  Wire.end();
  // Release SDA/SCL to high-Z so they cannot back-power VEML7700 via ESD diodes
  pinMode(pinSda, INPUT);
  pinMode(pinScl, INPUT);
  pinMode(pinI2cCtrl, OUTPUT);
  digitalWrite(pinI2cCtrl, I2C_POWER_OFF);
}

static bool vemlWriteReg(uint8_t reg, uint16_t val) {
  Wire.beginTransmission(VEML7700_ADDR);
  Wire.write(reg);
  Wire.write((uint8_t)(val & 0xFFu));
  Wire.write((uint8_t)((val >> 8) & 0xFFu));
  return Wire.endTransmission(true) == 0;
}

static bool vemlReadReg(uint8_t reg, uint16_t* outVal) {
  Wire.beginTransmission(VEML7700_ADDR);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) {
    return false;
  }
  uint8_t n = Wire.requestFrom(VEML7700_ADDR, (uint8_t)2, (uint8_t)true);
  if (n != 2) {
    return false;
  }
  uint8_t lsb = Wire.read();
  uint8_t msb = Wire.read();
  *outVal = (uint16_t)lsb | ((uint16_t)msb << 8);
  return true;
}

static bool vemlProbe() {
  Wire.beginTransmission(VEML7700_ADDR);
  return Wire.endTransmission(true) == 0;
}

static bool vemlSample(uint16_t gainBits, uint16_t itBits, uint16_t waitMs, uint16_t* rawOut) {
  // Per Vishay VEML7700 app note: set ALS_SD=1 before changing gain/IT so the
  // next integration starts fresh instead of returning a stale prior cycle.
  if (!vemlWriteReg(VEML7700_REG_ALS_CONF, gainBits | itBits | VEML_SD_OFF)) {
    return false;
  }
  if (!vemlWriteReg(VEML7700_REG_ALS_CONF, gainBits | itBits | VEML_SD_ON)) {
    return false;
  }
  delay(waitMs);
  return vemlReadReg(VEML7700_REG_ALS, rawOut);
}

static bool readVeml7700(uint8_t pinI2cCtrl, uint8_t pinSda, uint8_t pinScl, LightReading* out) {
  i2cPowerOn(pinI2cCtrl, pinSda, pinScl);

  // Disable power-saving mode so integration time is deterministic
  if (!vemlWriteReg(VEML7700_REG_PSM, 0x0000u)) {
    i2cPowerOff(pinI2cCtrl, pinSda, pinScl);
    return false;
  }

  // First pass: Gain 1x, IT 50ms -> 0.1344 lux/count (covers ~13-1340 lux in one shot)
  uint16_t raw = 0;
  float resolution = 0.1344f;
  bool ok = vemlSample(VEML_GAIN_1, VEML_IT_50MS, 65, &raw);

  if (ok && raw < 100) {
    // Dim / dark room: re-sample at Gain 2x, IT 100ms -> 0.0336 lux/count
    resolution = 0.0336f;
    ok = vemlSample(VEML_GAIN_2, VEML_IT_100MS, 115, &raw);
  } else if (ok && raw > 10000) {
    // Very bright / sunlight: re-sample at Gain 1/8x, IT 25ms -> 2.1504 lux/count
    resolution = 2.1504f;
    ok = vemlSample(VEML_GAIN_1_8, VEML_IT_25MS, 40, &raw);
  }

  // Put sensor in shutdown before cutting power rail
  vemlWriteReg(VEML7700_REG_ALS_CONF, VEML_SD_OFF);
  i2cPowerOff(pinI2cCtrl, pinSda, pinScl);

  if (!ok) {
    return false;
  }

  double lux = (double)raw * (double)resolution;
  // Vishay datasheet non-linearity correction for high lux (> 1000 lx)
  if (lux > 1000.0) {
    lux = (((6.0135e-13 * lux - 9.3924e-9) * lux + 8.1488e-5) * lux + 1.0023) * lux;
  }
  if (lux < 0.0) lux = 0.0;

  uint16_t clampedLux = (lux >= 65535.0) ? 65535u : (uint16_t)lround(lux);
  out->lux = clampedLux;
  out->level = luxToLightLevel((float)lux);
  out->sensor_type = LIGHT_SENSOR_VEML7700;

  Serial.printf("[LIGHT] VEML7700 raw=%u, lux=%.2f (%u lx), level=%u/10\n",
                raw, (float)lux, clampedLux, out->level);
  return true;
}

static LightReading readLdr(uint8_t pinLdr, uint8_t pinLdrPower,
                            esp_adc_cal_characteristics_t* adcCharsLdr) {
  analogSetPinAttenuation(pinLdr, ADC_11db);

  digitalWrite(pinLdrPower, HIGH);
  delay(10);

  uint32_t raw = 0;
  const uint32_t light_min_mv = 150;
  const uint32_t light_max_mv = 2400;

  for (int i = 0; i < 10; i++) {
    raw += analogRead(pinLdr);
    delay(5);
  }
  raw /= 10;

  uint32_t voltage = esp_adc_cal_raw_to_voltage(raw, adcCharsLdr);
  if (voltage < light_min_mv) voltage = light_min_mv;
  if (voltage > light_max_mv) voltage = light_max_mv;

  float normalized = (float)(voltage - light_min_mv) / (light_max_mv - light_min_mv);
  float logScaled = log10f(1.0f + 9.0f * normalized);

  LightReading reading;
  reading.level = (uint8_t)(10 - (int)roundf(logScaled * 10.0f));
  reading.lux = 0;
  reading.sensor_type = LIGHT_SENSOR_LDR;

  Serial.printf("[LIGHT] LDR voltage=%u mV, level=%u/10\n", voltage, reading.level);
  digitalWrite(pinLdrPower, LOW);
  return reading;
}

void lightSensorInit(uint8_t pinLdr, uint8_t pinLdrPower,
                     uint8_t pinI2cCtrl, uint8_t pinSda, uint8_t pinScl,
                     esp_adc_cal_characteristics_t* adcCharsLdr) {
  // Always keep LDR power OFF by default
  pinMode(pinLdrPower, OUTPUT);
  digitalWrite(pinLdrPower, LOW);

  // Always keep I2C power OFF by default (P-MOSFET active-LOW)
  pinMode(pinI2cCtrl, OUTPUT);
  digitalWrite(pinI2cCtrl, I2C_POWER_OFF);

  // Initialize LDR ADC (needed for LDR boards and as fallback)
  analogRead(pinLdr);
  analogSetPinAttenuation(pinLdr, ADC_11db);
  esp_adc_cal_characterize(ADC_UNIT_1, ADC_ATTEN_DB_11, ADC_WIDTH_BIT_12, 1100, adcCharsLdr);

  // Probe I2C once on cold boot; cache in RTC memory across deep sleep
  if (s_detectedSensor == LIGHT_SENSOR_UNKNOWN) {
    i2cPowerOn(pinI2cCtrl, pinSda, pinScl);
    bool found = vemlProbe();
    i2cPowerOff(pinI2cCtrl, pinSda, pinScl);

    s_detectedSensor = found ? LIGHT_SENSOR_VEML7700 : LIGHT_SENSOR_LDR;
    Serial.printf("[LIGHT] Cold-boot detect: %s\n",
                  found ? "VEML7700 (I2C 0x10)" : "LDR (analog)");
  }
}

void lightSensorPrepareSleep(uint8_t pinLdrPower, uint8_t pinI2cCtrl,
                             uint8_t pinSda, uint8_t pinScl) {
  digitalWrite(pinLdrPower, LOW);
  pinMode(pinSda, INPUT);
  pinMode(pinScl, INPUT);
  pinMode(pinI2cCtrl, OUTPUT);
  digitalWrite(pinI2cCtrl, I2C_POWER_OFF);
}

LightReading lightSensorRead(uint8_t pinLdr, uint8_t pinLdrPower,
                             uint8_t pinI2cCtrl, uint8_t pinSda, uint8_t pinScl,
                             esp_adc_cal_characteristics_t* adcCharsLdr) {
  if (s_detectedSensor == LIGHT_SENSOR_VEML7700) {
    LightReading reading;
    if (readVeml7700(pinI2cCtrl, pinSda, pinScl, &reading)) {
      return reading;
    }
    Serial.println("[LIGHT] VEML7700 read failed, falling back to LDR");
  }
  return readLdr(pinLdr, pinLdrPower, adcCharsLdr);
}

uint8_t lightSensorGetType() {
  return (s_detectedSensor == LIGHT_SENSOR_VEML7700) ? LIGHT_SENSOR_VEML7700 : LIGHT_SENSOR_LDR;
}
