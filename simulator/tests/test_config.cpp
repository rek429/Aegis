#include "aegis/simulation/config.hpp"

#include <cmath>
#include <gtest/gtest.h>
#include <limits>
#include <sstream>
#include <stdexcept>
#include <string>

using namespace aegis::simulation;

TEST(Config, DefaultsAreValid) { EXPECT_NO_THROW(Config{}.validate()); }

TEST(Config, RejectsNonfiniteAndInvalidPhysicalParameters) {
    Config c;
    c.battery.capacity_wh = std::numeric_limits<double>::quiet_NaN();
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c = Config{};
    c.power.panel_area_m2 = std::numeric_limits<double>::infinity();
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c = Config{};
    c.thermal.initial_k = -1;
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c = Config{};
    c.battery.discharge_efficiency = 0;
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c = Config{};
    c.orbit.altitude_km = 0;
    EXPECT_THROW(c.validate(), std::invalid_argument);
}

TEST(Config, RejectsInvalidTimeAndReportingRates) {
    Config c;
    c.step_us = 0;
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c.step_us = 1'000'001;
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c.step_us = 3000;
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c = Config{};
    c.telemetry_hz = 0;
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c.telemetry_hz = 3;
    EXPECT_THROW(c.validate(), std::invalid_argument);
    c.telemetry_hz = 100;
    c.step_us = 1000;
    EXPECT_NO_THROW(c.validate());
}

TEST(Config, RejectsUnsafeIdentityAndInvalidMode) {
    Config c;
    for (const std::string id : {"", "a\"b", "a b", "a/b"}) {
        c.spacecraft_id = id;
        EXPECT_THROW(c.validate(), std::invalid_argument);
    }
    c = Config{};
    c.initial_mode = static_cast<Mode>(999);
    EXPECT_THROW(c.validate(), std::invalid_argument);
}

TEST(Config, ParsesOverridesAndPreservesOtherDefaults) {
    std::istringstream input("# local scenario\r\n seed = 0\n battery.initial_percent=25\n"
                             "mode=safe\nattitude.w=2\nspacecraft_id=DEMO_2\n");
    const auto c = read_config(input);
    EXPECT_EQ(c.seed, 0U);
    EXPECT_EQ(c.battery.initial_percent, 25);
    EXPECT_EQ(c.initial_mode, Mode::safe);
    EXPECT_EQ(c.spacecraft_id, "DEMO_2");
    EXPECT_EQ(c.orbit.altitude_km, 410);
}

TEST(Config, RejectsMalformedUnknownDuplicateAndOverflowingInput) {
    for (const std::string text :
         {"mystery=2", "seed=1\nseed=2", "seed=-1", "seed=1x", "seed=4294967296",
          "battery.initial_percent=nan", "power.panel_area_m2=inf", "mode=warp", "=2", "no-equals",
          "step_us=1.5", "attitude.w=0"}) {
        std::istringstream input(text);
        EXPECT_THROW(static_cast<void>(read_config(input)), std::invalid_argument) << text;
    }
    std::istringstream oversized(std::string(16'385, '#'));
    EXPECT_THROW(static_cast<void>(read_config(oversized)), std::invalid_argument);
}

TEST(Attitude, NormalizesAndRotatesPanelNormal) {
    const auto q = normalized({2, 0, 0, 0});
    EXPECT_DOUBLE_EQ(q.w, 1);
    const double root_half = std::sqrt(0.5);
    const auto normal = panel_normal({root_half, 0, 0, root_half});
    EXPECT_NEAR(normal.x, 0, 1e-12);
    EXPECT_NEAR(normal.y, 1, 1e-12);
    EXPECT_NEAR(normal.z, 0, 1e-12);
    EXPECT_THROW(static_cast<void>(normalized({0, 0, 0, 0})), std::invalid_argument);
    EXPECT_THROW(static_cast<void>(normalized({std::numeric_limits<double>::infinity(), 0, 0, 0})),
                 std::invalid_argument);
}

TEST(Mode, RoundTripsKnownNamesAndRejectsUnknown) {
    for (const auto mode : {Mode::safe, Mode::nominal, Mode::science}) {
        EXPECT_EQ(parse_mode(mode_name(mode)), mode);
    }
    EXPECT_THROW(static_cast<void>(parse_mode("unknown")), std::invalid_argument);
}
