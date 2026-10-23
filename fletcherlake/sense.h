/* Fletcher Lake voltage and current monitors on the PMIC I2C bus.
 *
 * Voltage: two TLA2024 12-bit ADCs (ADS1015 register map).
 *   0x48 "sense_pmic":  AIN0 = VIO LDO output (net 1V2), AIN1 = PMIC0, AIN2 = PMIC1, AIN3 = PMIC2
 *   0x49 "sense_vcore": AIN0 = VCORE2, AIN1 = VCORE1, AIN2 = VCORE0, AIN3 = VIO (at the load)
 * Current: two PAC1952 power monitors, every shunt 5 mOhm (R71, R87, R109, R137).
 *   0x10 "isense0": CH1 = VCORE0, CH2 = VIO
 *   0x1f "isense1": CH1 = VCORE2, CH2 = VCORE1
 * Channel numbers below are what the host's read_voltage/read_current use.
 */
#ifndef FLETCHERLAKE_SENSE_H
#define FLETCHERLAKE_SENSE_H

#include <stdbool.h>
#include <stdint.h>

#define SENSE_V_COUNT 8 /* 0 vcore0, 1 vcore1, 2 vcore2, 3 vio, 4 pmic0, 5 pmic1, 6 pmic2, 7 vio_ldo */
#define SENSE_I_COUNT 4 /* 0 vcore0, 1 vcore1, 2 vcore2, 3 vio */

typedef enum {
    SENSE_OK = 0,
    SENSE_ERR_BAD_CHANNEL,
    SENSE_ERR_I2C,
    SENSE_ERR_TIMEOUT, /* ADC conversion never completed */
} sense_result_t;

typedef struct {
    int32_t mv;
    int16_t raw;
} sense_voltage_t;

typedef struct {
    int32_t ma;
    int32_t vsense_uv;
    int32_t vbus_mv;
    uint16_t raw_vsense;
    uint16_t raw_vbus;
} sense_current_t;

const char *sense_result_name(sense_result_t result);
const char *sense_v_name(unsigned channel);
const char *sense_i_name(unsigned channel);
sense_result_t sense_read_voltage(unsigned channel, sense_voltage_t *out);
sense_result_t sense_read_current(unsigned channel, sense_current_t *out);

#endif
