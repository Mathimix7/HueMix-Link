#ifndef LIGHT_SENSOR_H
#define LIGHT_SENSOR_H

#include <Arduino.h>
#include <esp_adc_cal.h>

// Sensor types detected at runtime (cached in RTC memory across deep sleep)
#define LIGHT_SENSOR_UNKNOWN  0
#define LIGHT_SENSOR_LDR      1
#define LIGHT_SENSOR_VEML7700 2

struct LightReading {
  uint8_t  level;        // 0-10 scale (home-calibrated for VEML7700, log-scaled for LDR)
  uint16_t lux;          // Calibrated lux (0-65535) for VEML7700; 0 for LDR
  uint8_t  sensor_type;  // LIGHT_SENSOR_LDR or LIGHT_SENSOR_VEML7700
};

// Map calibrated lux (float) to a 0-10 home-automation scale.
// Resolution is concentrated in 0-300 lux where indoor motion/door triggers matter.
uint8_t luxToLightLevel(float lux);

// Initialize power-control pins and (on cold boot) probe I2C for VEML7700.
// Result is cached in RTC_DATA_ATTR so deep-sleep wakes on LDR boards skip I2C completely.
void lightSensorInit(uint8_t pinLdr, uint8_t pinLdrPower,
                     uint8_t pinI2cCtrl, uint8_t pinSda, uint8_t pinScl,
                     esp_adc_cal_characteristics_t* adcCharsLdr);

// Ensure the I2C power rail and bus pins are safely powered down before deep sleep.
void lightSensorPrepareSleep(uint8_t pinLdrPower, uint8_t pinI2cCtrl,
                             uint8_t pinSda, uint8_t pinScl);

// Read ambient light using the detected sensor (with automatic fallback to LDR if I2C fails).
LightReading lightSensorRead(uint8_t pinLdr, uint8_t pinLdrPower,
                             uint8_t pinI2cCtrl, uint8_t pinSda, uint8_t pinScl,
                             esp_adc_cal_characteristics_t* adcCharsLdr);

// Returns LIGHT_SENSOR_LDR or LIGHT_SENSOR_VEML7700 after lightSensorInit().
uint8_t lightSensorGetType();

#endif // LIGHT_SENSOR_H
