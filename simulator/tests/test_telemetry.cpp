#include "aegis/simulation/telemetry.hpp"

#include <gtest/gtest.h>
#include <limits>
#include <locale>
#include <stdexcept>

using namespace aegis::simulation;

namespace {
Telemetry sample() {
    Config c;
    c.step_us = 1'000'000;
    Spacecraft craft(c);
    return craft.advance().value();
}

class CommaPunctuation : public std::numpunct<char> {
    char do_decimal_point() const override { return ','; }
};
} // namespace

TEST(Telemetry, IncludesActualModelStateAndDerivedFlags) {
    const auto reading = sample();
    const auto json = telemetry_json(reading);
    EXPECT_NE(json.find("\"spacecraft_id\":\"AEGIS-SAT-001\""), std::string::npos);
    EXPECT_NE(json.find("\"simulation_time_us\":1000000"), std::string::npos);
    EXPECT_NE(json.find("\"telemetry_sequence\":1"), std::string::npos);
    EXPECT_NE(json.find("\"mode\":\"nominal\""), std::string::npos);
    EXPECT_NE(json.find("\"eclipsed\":false"), std::string::npos);
    EXPECT_NE(json.find("\"fault_flags\":[]"), std::string::npos);
    auto invalid = reading;
    invalid.state.electrical.battery_percent = 5;
    invalid.state.electrical.unserved_power_w = 2;
    invalid.state.temperature_k = 250;
    const auto flags = telemetry_json(invalid);
    EXPECT_NE(flags.find("low_battery"), std::string::npos);
    EXPECT_NE(flags.find("power_deficit"), std::string::npos);
    EXPECT_NE(flags.find("temperature_outside_nominal"), std::string::npos);
}

TEST(Telemetry, RejectsUnsafeIdentityNonfiniteFieldsAndInvalidEnums) {
    auto reading = sample();
    reading.spacecraft_id = "a\"b";
    EXPECT_THROW(static_cast<void>(telemetry_json(reading)), std::invalid_argument);
    reading = sample();
    reading.state.temperature_k = std::numeric_limits<double>::quiet_NaN();
    EXPECT_THROW(static_cast<void>(telemetry_json(reading)), std::invalid_argument);
    reading = sample();
    reading.state.attitude.w = 2;
    EXPECT_THROW(static_cast<void>(telemetry_json(reading)), std::invalid_argument);
    reading = sample();
    reading.state.mode = static_cast<Mode>(99);
    EXPECT_THROW(static_cast<void>(telemetry_json(reading)), std::invalid_argument);
    reading = sample();
    reading.telemetry_sequence = 0;
    EXPECT_THROW(static_cast<void>(telemetry_json(reading)), std::invalid_argument);
    reading = sample();
    reading.telemetry_sequence = 9'007'199'254'740'992ULL;
    EXPECT_THROW(static_cast<void>(telemetry_json(reading)), std::invalid_argument);
}

TEST(Telemetry, SerializationIsIndependentOfGlobalNumericLocale) {
    const auto reading = sample();
    const auto before = telemetry_json(reading);
    const auto previous = std::locale();
    std::locale::global(std::locale(previous, new CommaPunctuation));
    try {
        EXPECT_EQ(telemetry_json(reading), before);
    } catch (...) {
        std::locale::global(previous);
        throw;
    }
    std::locale::global(previous);
}
