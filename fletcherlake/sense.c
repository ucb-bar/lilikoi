/* TLA2024 and PAC1952 readers.  Register maps per the TI TLA2024 and Microchip PAC195x
 * data sheets; channel wiring per the Fletcher Lake Power sheet (2026-10-02). */
#include "sense.h"

#include "pico/stdlib.h"
#include "pmic.h"

/* ---- TLA2024 ------------------------------------------------------------ */

#define TLA_REG_CONVERSION 0x00
#define TLA_REG_CONFIG 0x01
#define TLA_CFG_OS 0x8000           /* write: start single conversion; read: 1 = idle */
#define TLA_CFG_MUX_SINGLE(ch) ((uint16_t)((4u + (ch)) << 12))
#define TLA_CFG_PGA_2048 (0x2u << 9) /* +-2.048 V full scale: 1 mV per LSB */
#define TLA_CFG_MODE_SINGLE 0x0100
#define TLA_CFG_DR_1600 (0x4u << 5)
#define TLA_CFG_RESERVED 0x0003
#define TLA_CONVERSION_POLLS 40      /* x 100 us: one 1600 SPS conversion takes ~0.7 ms */

typedef struct {
    const char *name;
    uint8_t address;
    uint8_t ain;
} vsense_channel_t;

static const vsense_channel_t vsense[SENSE_V_COUNT] = {
    {"vcore0", 0x49, 2}, {"vcore1", 0x49, 1}, {"vcore2", 0x49, 0}, {"vio", 0x49, 3},
    {"pmic0", 0x48, 1},  {"pmic1", 0x48, 2},  {"pmic2", 0x48, 3},  {"vio_ldo", 0x48, 0},
};

/* ---- PAC1952 ------------------------------------------------------------ */

#define PAC_CMD_REFRESH_V 0x1f /* latch new readings without clearing accumulators */
#define PAC_REG_VBUS1 0x07
#define PAC_REG_VSENSE1 0x0b
#define PAC_VBUS_FSR_MV 32000      /* PAC1952T-2 is the 32 V variant (-1 would be 9 V); unipolar, 16-bit */
#define PAC_VSENSE_FSR_UV 100000   /* +-100 mV shunt range, unipolar default */
#define PAC_REFRESH_SETTLE_US 1100
#define SHUNT_UOHM 5000

typedef struct {
    const char *name;
    uint8_t address;
    uint8_t channel; /* 1 or 2 */
} isense_channel_t;

static const isense_channel_t isense[SENSE_I_COUNT] = {
    {"vcore0", 0x10, 1}, {"vcore1", 0x1f, 2}, {"vcore2", 0x1f, 1}, {"vio", 0x10, 2},
};

/* ---- helpers ------------------------------------------------------------ */

static bool read16(uint8_t address, uint8_t reg, uint16_t *value) {
    uint8_t buf[2];
    if (!pmic_i2c_write_read(address, &reg, 1, buf, 2)) return false;
    *value = (uint16_t)((buf[0] << 8) | buf[1]);
    return true;
}

const char *sense_result_name(sense_result_t result) {
    switch (result) {
    case SENSE_OK: return "OK";
    case SENSE_ERR_BAD_CHANNEL: return "BAD_CHANNEL";
    case SENSE_ERR_I2C: return "I2C";
    case SENSE_ERR_TIMEOUT: return "TIMEOUT";
    }
    return "UNKNOWN";
}

const char *sense_v_name(unsigned channel) {
    return channel < SENSE_V_COUNT ? vsense[channel].name : "?";
}

const char *sense_i_name(unsigned channel) {
    return channel < SENSE_I_COUNT ? isense[channel].name : "?";
}

sense_result_t sense_read_voltage(unsigned channel, sense_voltage_t *out) {
    if (channel >= SENSE_V_COUNT) return SENSE_ERR_BAD_CHANNEL;
    const vsense_channel_t *ch = &vsense[channel];
    const uint16_t config = TLA_CFG_OS | TLA_CFG_MUX_SINGLE(ch->ain) | TLA_CFG_PGA_2048 |
                            TLA_CFG_MODE_SINGLE | TLA_CFG_DR_1600 | TLA_CFG_RESERVED;
    const uint8_t start[3] = {TLA_REG_CONFIG, (uint8_t)(config >> 8), (uint8_t)config};
    if (!pmic_i2c_write_read(ch->address, start, 3, NULL, 0)) return SENSE_ERR_I2C;

    uint16_t status = 0;
    bool done = false;
    for (unsigned i = 0; i < TLA_CONVERSION_POLLS && !done; ++i) {
        sleep_us(100);
        if (!read16(ch->address, TLA_REG_CONFIG, &status)) return SENSE_ERR_I2C;
        done = (status & TLA_CFG_OS) != 0;
    }
    if (!done) return SENSE_ERR_TIMEOUT;

    uint16_t conversion;
    if (!read16(ch->address, TLA_REG_CONVERSION, &conversion)) return SENSE_ERR_I2C;
    int16_t raw = (int16_t)conversion >> 4; /* 12-bit two's complement, left justified */
    if (out) {
        out->raw = raw;
        out->mv = raw; /* 2.048 V / 2048 counts */
    }
    return SENSE_OK;
}

sense_result_t sense_read_current(unsigned channel, sense_current_t *out) {
    if (channel >= SENSE_I_COUNT) return SENSE_ERR_BAD_CHANNEL;
    const isense_channel_t *ch = &isense[channel];
    const uint8_t refresh = PAC_CMD_REFRESH_V;
    if (!pmic_i2c_write_read(ch->address, &refresh, 1, NULL, 0)) return SENSE_ERR_I2C;
    sleep_us(PAC_REFRESH_SETTLE_US);

    uint16_t vbus, vsense_raw;
    if (!read16(ch->address, (uint8_t)(PAC_REG_VBUS1 + ch->channel - 1), &vbus)) return SENSE_ERR_I2C;
    if (!read16(ch->address, (uint8_t)(PAC_REG_VSENSE1 + ch->channel - 1), &vsense_raw)) return SENSE_ERR_I2C;
    if (out) {
        out->raw_vbus = vbus;
        out->raw_vsense = vsense_raw;
        out->vbus_mv = (int32_t)(((uint32_t)vbus * PAC_VBUS_FSR_MV) >> 16);
        out->vsense_uv = (int32_t)(((uint64_t)vsense_raw * PAC_VSENSE_FSR_UV) >> 16);
        out->ma = out->vsense_uv * 1000 / SHUNT_UOHM; /* uV / uOhm = A; x1000 -> mA */
    }
    return SENSE_OK;
}
