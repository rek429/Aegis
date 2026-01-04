#include "aegis/simulation/spacecraft.hpp"
#include "aegis/subsystems/models.hpp"

#include <cmath>
#include <gtest/gtest.h>
#include <stdexcept>

using namespace aegis::simulation;

TEST(Spacecraft, InitialStateComesFromConfigurationWithoutAdvancingTime) {
    Config c;
    c.battery.initial_percent = 64;
    c.thermal.initial_k = 280;
    c.orbit.altitude_km = 500;
    Spacecraft craft(c);
    EXPECT_EQ(craft.state().simulation_time_us, 0);
    EXPECT_DOUBLE_EQ(craft.state().electrical.battery_percent, 64);
    EXPECT_DOUBLE_EQ(craft.state().temperature_k, 280);
    EXPECT_DOUBLE_EQ(craft.state().orbit.altitude_km, 500);
}

TEST(Spacecraft, ReportsAtExactSimulationTimesWithoutInitialSample) {
    Spacecraft craft(Config{});
    for (int step = 1; step <= 30; ++step) {
        const auto sample = craft.advance();
        EXPECT_EQ(sample.has_value(), step % 10 == 0);
        if (sample) {
            EXPECT_EQ(sample->telemetry_sequence, static_cast<std::uint64_t>(step / 10));
            EXPECT_EQ(sample->state.simulation_time_us, step * 100'000);
        }
    }
}

TEST(Spacecraft, SameConfigurationAndSeedReproduceAllSubsystemStates) {
    Spacecraft first(Config{});
    Spacecraft second(Config{});
    for (int i = 0; i < 10'000; ++i) {
        const auto a = first.advance();
        const auto b = second.advance();
        ASSERT_EQ(a.has_value(), b.has_value());
        EXPECT_DOUBLE_EQ(first.state().electrical.battery_energy_wh,
                         second.state().electrical.battery_energy_wh);
        EXPECT_DOUBLE_EQ(first.state().temperature_k, second.state().temperature_k);
        EXPECT_DOUBLE_EQ(first.state().orbit.position_eci_km.x,
                         second.state().orbit.position_eci_km.x);
    }
    EXPECT_NE(first.state().temperature_k, Config{}.thermal.initial_k);
    EXPECT_NE(first.state().electrical.battery_percent, Config{}.battery.initial_percent);
}

TEST(Spacecraft, SeedChangesCalibrationAndZeroVariationDisablesIt) {
    Config a;
    Config b;
    b.seed = 43;
    EXPECT_NE(Spacecraft(a).solar_calibration_factor(), Spacecraft(b).solar_calibration_factor());
    a.power.calibration_variation = 0;
    b.power.calibration_variation = 0;
    EXPECT_EQ(Spacecraft(a).solar_calibration_factor(), 1);
    EXPECT_EQ(Spacecraft(b).solar_calibration_factor(), 1);
}

TEST(Spacecraft, ReportingRateDoesNotChangePhysics) {
    Config slow;
    Config fast;
    fast.telemetry_hz = 10;
    Spacecraft first(slow);
    Spacecraft second(fast);
    int slow_count = 0;
    int fast_count = 0;
    for (int i = 0; i < 1000; ++i) {
        slow_count += first.advance().has_value() ? 1 : 0;
        fast_count += second.advance().has_value() ? 1 : 0;
    }
    EXPECT_EQ(slow_count, 100);
    EXPECT_EQ(fast_count, 1000);
    EXPECT_DOUBLE_EQ(first.state().electrical.battery_energy_wh,
                     second.state().electrical.battery_energy_wh);
    EXPECT_DOUBLE_EQ(first.state().temperature_k, second.state().temperature_k);
}

TEST(Spacecraft, CompletesOrbitWithEclipseAndBoundedPhysicalState) {
    Config c;
    c.step_us = 1'000'000;
    Spacecraft craft(c);
    bool saw_eclipse = false;
    bool saw_sun = false;
    for (int i = 0; i < 6000; ++i) {
        const auto sample = craft.advance();
        ASSERT_TRUE(sample);
        const auto &state = sample->state;
        EXPECT_GE(state.electrical.battery_percent, 0);
        EXPECT_LE(state.electrical.battery_percent, 100);
        EXPECT_TRUE(std::isfinite(state.temperature_k));
        EXPECT_GE(state.temperature_k, 3);
        EXPECT_LE(state.temperature_k, 1000);
        EXPECT_GE(state.orbit.latitude_deg, -90);
        EXPECT_LE(state.orbit.latitude_deg, 90);
        EXPECT_GE(state.orbit.longitude_deg, -180);
        EXPECT_LT(state.orbit.longitude_deg, 180);
        if (state.orbit.eclipsed) {
            saw_eclipse = true;
            EXPECT_EQ(state.electrical.solar_power_w, 0);
        } else {
            saw_sun = true;
            EXPECT_GT(state.electrical.solar_power_w, 0);
        }
    }
    EXPECT_TRUE(saw_sun);
    EXPECT_TRUE(saw_eclipse);
}

TEST(Spacecraft, ModeGuardsRejectUnsafeTransitionsAndAllowSafeEntry) {
    Config c;
    c.initial_mode = Mode::safe;
    Spacecraft craft(c);
    EXPECT_THROW(craft.set_mode(Mode::science), std::invalid_argument);
    EXPECT_EQ(craft.state().mode, Mode::safe);
    craft.set_mode(Mode::nominal);
    craft.set_mode(Mode::science);
    EXPECT_EQ(craft.state().mode, Mode::science);
    craft.set_mode(Mode::safe);
    EXPECT_THROW(craft.set_mode(static_cast<Mode>(99)), std::invalid_argument);
    EXPECT_EQ(craft.state().mode, Mode::safe);
    c.battery.initial_percent = 15;
    Spacecraft low_battery(c);
    EXPECT_THROW(low_battery.set_mode(Mode::nominal), std::invalid_argument);
    c.initial_mode = Mode::nominal;
    EXPECT_THROW(Spacecraft{c}, std::invalid_argument);
}

TEST(Spacecraft, ChangingModeAndAttitudeChangesModelInputs) {
    Spacecraft craft(Config{});
    craft.set_mode(Mode::science);
    craft.set_attitude({0, 0, 0, 1});
    static_cast<void>(craft.advance());
    EXPECT_EQ(craft.state().electrical.solar_power_w, 0);
    EXPECT_EQ(craft.state().electrical.load_power_w, Config{}.power.science_load_w);
    const auto before = craft.state().attitude;
    EXPECT_THROW(craft.set_attitude({0, 0, 0, 0}), std::invalid_argument);
    EXPECT_EQ(craft.state().attitude.z, before.z);
}

TEST(Spacecraft, ModelFailureDoesNotPartiallyAdvanceClockStateOrSequence) {
    Config c;
    c.initial_mode = Mode::safe;
    c.step_us = 1'000'000;
    c.thermal.initial_k = 999;
    c.thermal.capacity_j_k = 1;
    c.thermal.emissivity = 0;
    Spacecraft craft(c);
    const auto before = craft.state();
    EXPECT_THROW(static_cast<void>(craft.advance()), std::runtime_error);
    EXPECT_EQ(craft.state().simulation_time_us, before.simulation_time_us);
    EXPECT_EQ(craft.state().electrical.battery_energy_wh, before.electrical.battery_energy_wh);
    EXPECT_EQ(craft.state().temperature_k, before.temperature_k);
}

TEST(Spacecraft, ModeEntryThresholdsRejectColdHotAndInsufficientEnergy) {
    Config c;
    c.initial_mode = Mode::safe;
    for (const auto temperature : {250.0, 350.0}) {
        c.thermal.initial_k = temperature;
        Spacecraft craft(c);
        EXPECT_THROW(craft.set_mode(Mode::nominal), std::invalid_argument);
    }
    c = Config{};
    c.battery.initial_percent = 25;
    Spacecraft low(c);
    EXPECT_THROW(low.set_mode(Mode::science), std::invalid_argument);
    EXPECT_EQ(low.state().mode, Mode::nominal);
    c.battery.initial_percent = 30;
    c.thermal.initial_k = 273.15;
    Spacecraft boundary(c);
    EXPECT_NO_THROW(boundary.set_mode(Mode::science));
    EXPECT_NO_THROW(boundary.set_mode(Mode::safe));
    c.initial_mode = Mode::safe;
    c.battery.initial_percent = 20;
    c.thermal.initial_k = 263.15;
    EXPECT_NO_THROW(Spacecraft{c}.set_mode(Mode::nominal));
}

TEST(Spacecraft, SmallerPhysicsStepsAgreeWithinDocumentedThermalTolerance) {
    Config c;
    c.step_us = 1'000'000;
    Spacecraft coarse(c);
    c.step_us = 100'000;
    Spacecraft fine(c);
    for (int i = 0; i < 600; ++i) {
        static_cast<void>(coarse.advance());
        for (int j = 0; j < 10; ++j) {
            static_cast<void>(fine.advance());
        }
    }
    EXPECT_NEAR(coarse.state().temperature_k, fine.state().temperature_k, 0.001);
    EXPECT_NEAR(coarse.state().electrical.battery_energy_wh,
                fine.state().electrical.battery_energy_wh, 1e-9);
    EXPECT_NEAR(coarse.state().orbit.position_eci_km.x, fine.state().orbit.position_eci_km.x, 1e-9);
}
