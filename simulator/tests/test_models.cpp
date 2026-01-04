#include "aegis/subsystems/models.hpp"

#include <cmath>
#include <gtest/gtest.h>
#include <limits>
#include <stdexcept>

using namespace aegis::simulation;
using namespace aegis::subsystems;

TEST(Orbit, PeriodAndQuarterOrbitFollowCircularGeometry) {
    OrbitConfig c;
    c.inclination_deg = 0;
    const double radius = earth_radius_km + c.altitude_km;
    const double period = orbital_period_s(c);
    EXPECT_GT(period, 5400);
    EXPECT_LT(period, 5700);
    const auto initial = orbit_at(c, 0);
    const auto quarter = orbit_at(c, period / 4);
    const auto full = orbit_at(c, period);
    EXPECT_NEAR(initial.position_eci_km.x, radius, 1e-9);
    EXPECT_NEAR(quarter.position_eci_km.x, 0, 1e-9);
    EXPECT_NEAR(quarter.position_eci_km.y, radius, 1e-9);
    EXPECT_NEAR(full.position_eci_km.x, radius, 1e-9);
    EXPECT_NEAR(quarter.longitude_deg, 90 - 360 * period / (4 * sidereal_day_s), 1e-9);
}

TEST(Orbit, InclinationNodeAndRadiusAreConsistent) {
    OrbitConfig c;
    c.ascending_node_deg = 90;
    const auto first = orbit_at(c, 0);
    EXPECT_NEAR(first.longitude_deg, 90, 1e-9);
    const auto quarter = orbit_at(c, orbital_period_s(c) / 4);
    EXPECT_NEAR(quarter.latitude_deg, c.inclination_deg, 1e-9);
    EXPECT_NEAR(
        std::hypot(quarter.position_eci_km.x, quarter.position_eci_km.y, quarter.position_eci_km.z),
        earth_radius_km + c.altitude_km, 1e-9);
    EXPECT_DOUBLE_EQ(quarter.altitude_km, c.altitude_km);
}

TEST(Orbit, EclipseDistinguishesSunwardShadowAndTangent) {
    EXPECT_FALSE(in_earth_shadow({7000, 0, 0}));
    EXPECT_TRUE(in_earth_shadow({-7000, 0, 0}));
    EXPECT_TRUE(in_earth_shadow({-7000, earth_radius_km - 0.001, 0}));
    EXPECT_FALSE(in_earth_shadow({-7000, earth_radius_km, 0}));
    EXPECT_FALSE(in_earth_shadow({-7000, earth_radius_km + 0.001, 0}));
    OrbitConfig c;
    EXPECT_TRUE(orbit_at(c, orbital_period_s(c) / 2).eclipsed);
    EXPECT_FALSE(orbit_at(c, 0).eclipsed);
}

TEST(Orbit, RejectsInvalidTimeAndPositions) {
    EXPECT_THROW(static_cast<void>(orbit_at({}, -1)), std::invalid_argument);
    EXPECT_THROW(static_cast<void>(orbit_at({}, std::numeric_limits<double>::infinity())),
                 std::invalid_argument);
    EXPECT_THROW(static_cast<void>(orbit_at({}, 31'536'001)), std::invalid_argument);
    EXPECT_THROW(static_cast<void>(in_earth_shadow({0, 0, 0})), std::invalid_argument);
}

TEST(Solar, GenerationDependsOnIncidenceAreaEfficiencyAndEclipse) {
    PowerConfig c;
    const double expected = c.irradiance_w_m2 * c.panel_area_m2 * c.panel_efficiency;
    EXPECT_NEAR(solar_power_w(c, {}, false), expected, 1e-12);
    EXPECT_DOUBLE_EQ(solar_power_w(c, {}, true), 0);
    EXPECT_DOUBLE_EQ(solar_power_w(c, {0, 0, 0, 1}, false), 0);
    const double half = std::sqrt(0.5);
    EXPECT_NEAR(solar_power_w(c, {half, 0, 0, half}, false), 0, 1e-12);
    c.panel_area_m2 *= 2;
    EXPECT_NEAR(solar_power_w(c, {}, false), 2 * expected, 1e-12);
}

TEST(Solar, CalibrationAndModeLoadsAreValidated) {
    PowerConfig c;
    EXPECT_NEAR(solar_power_w(c, {}, false, 1.05), solar_power_w(c, {}, false) * 1.05, 1e-12);
    EXPECT_THROW(static_cast<void>(solar_power_w(c, {}, false, 2)), std::invalid_argument);
    EXPECT_LT(mode_load_w(c, Mode::safe), mode_load_w(c, Mode::nominal));
    EXPECT_LT(mode_load_w(c, Mode::nominal), mode_load_w(c, Mode::science));
    EXPECT_THROW(static_cast<void>(mode_load_w(c, static_cast<Mode>(99))), std::invalid_argument);
}

TEST(Battery, AnalyticalChargeAndDischargeIncludeEfficiencies) {
    BatteryConfig c;
    c.charge_efficiency = 0.8;
    c.discharge_efficiency = 0.5;
    const auto charged = step_battery(c, 50, 30, 20, 3600);
    EXPECT_NEAR(charged.battery_energy_wh, 58, 1e-12);
    EXPECT_NEAR(charged.battery_power_w, -10, 1e-12);
    const auto discharged = step_battery(c, 50, 0, 10, 3600);
    EXPECT_NEAR(discharged.battery_energy_wh, 30, 1e-12);
    EXPECT_NEAR(discharged.battery_power_w, 10, 1e-12);
    EXPECT_DOUBLE_EQ(discharged.unserved_power_w, 0);
}

TEST(Battery, FullAndEmptyStorageReportCurtailmentAndDeficit) {
    BatteryConfig c;
    const auto full = step_battery(c, 100, 60, 20, 1);
    EXPECT_DOUBLE_EQ(full.battery_percent, 100);
    EXPECT_DOUBLE_EQ(full.curtailed_power_w, 40);
    const auto empty = step_battery(c, 0, 0, 20, 1);
    EXPECT_DOUBLE_EQ(empty.battery_percent, 0);
    EXPECT_DOUBLE_EQ(empty.unserved_power_w, 20);
    EXPECT_DOUBLE_EQ(empty.supplied_power_w, 0);
    EXPECT_DOUBLE_EQ(empty.bus_voltage_v, 0);
    const auto partial = step_battery(c, 0.001, 0, 20, 3600);
    EXPECT_DOUBLE_EQ(partial.battery_energy_wh, 0);
    EXPECT_NEAR(partial.supplied_power_w, 0.00095, 1e-12);
}

TEST(Battery, PowerLimitsAndConservationHold) {
    BatteryConfig c;
    c.max_charge_w = 5;
    c.max_discharge_w = 4;
    for (const auto solar : {0.0, 10.0, 20.0, 100.0}) {
        const auto state = step_battery(c, 50, solar, 20, 1);
        EXPECT_NEAR(state.solar_power_w + state.battery_power_w,
                    state.supplied_power_w + state.curtailed_power_w, 1e-12);
        EXPECT_NEAR(state.supplied_power_w + state.unserved_power_w, 20, 1e-12);
        EXPECT_GE(state.battery_power_w, -5);
        EXPECT_LE(state.battery_power_w, 4);
    }
}

TEST(Battery, RejectsInvalidStateAndIntervals) {
    EXPECT_THROW(static_cast<void>(step_battery({}, -1, 0, 1, 1)), std::invalid_argument);
    EXPECT_THROW(static_cast<void>(step_battery({}, 101, 0, 1, 1)), std::invalid_argument);
    EXPECT_THROW(static_cast<void>(step_battery({}, 50, -1, 1, 1)), std::invalid_argument);
    EXPECT_THROW(static_cast<void>(step_battery({}, 50, 0, 1, -1)), std::invalid_argument);
    EXPECT_THROW(
        static_cast<void>(step_battery({}, 50, 0, 1, std::numeric_limits<double>::quiet_NaN())),
        std::invalid_argument);
}

TEST(Thermal, ZeroRadiationReducesToAnalyticalHeating) {
    ThermalConfig c;
    c.emissivity = 0;
    c.background_w = 0;
    c.internal_heat_fraction = 1;
    c.capacity_j_k = 1000;
    EXPECT_NEAR(step_temperature_k(c, 300, 10, 20, 10), 300.3, 1e-10);
}

TEST(Thermal, RadiativeCoolingAndHeatingApproachEquilibriumWithoutOvershoot) {
    ThermalConfig c;
    c.background_w = 0;
    c.sink_k = 100;
    const auto cooled = step_temperature_k(c, 300, 0, 0, 86'400);
    EXPECT_GT(cooled, 100);
    EXPECT_LT(cooled, 300);
    const double equilibrium = 300;
    const double heating = c.emissivity * c.radiator_area_m2 * stefan_boltzmann_w_m2_k4 *
                           (std::pow(equilibrium, 4) - std::pow(c.sink_k, 4));
    EXPECT_NEAR(step_temperature_k(c, equilibrium, heating, 0, 60), equilibrium, 1e-10);
    EXPECT_LT(step_temperature_k(c, 200, heating, 0, 86'400), equilibrium);
}

TEST(Thermal, RejectsInvalidNumbersAndExcessTemperatureRatherThanClipping) {
    EXPECT_THROW(static_cast<void>(step_temperature_k({}, -1, 0, 0, 1)), std::invalid_argument);
    EXPECT_THROW(static_cast<void>(step_temperature_k({}, 300, -1, 0, 1)), std::invalid_argument);
    EXPECT_THROW(static_cast<void>(step_temperature_k({}, 300, 0, 0, 0)), std::invalid_argument);
    ThermalConfig c;
    c.capacity_j_k = 1;
    c.emissivity = 0;
    EXPECT_THROW(static_cast<void>(step_temperature_k(c, 999, 100, 0, 1)), std::runtime_error);
}

TEST(Battery, EnergyAndBusBalancesHoldAcrossSaturationAndZeroLoad) {
    BatteryConfig c;
    for (const double energy : {0.0, 0.001, 50.0, 99.999, 100.0}) {
        for (const double solar : {0.0, 0.01, 20.0, 100.0}) {
            for (const double load : {0.0, 20.0, 100.0}) {
                for (const double dt : {0.0, 1.0, 3600.0}) {
                    const auto state = step_battery(c, energy, solar, load, dt);
                    const double energy_delta =
                        state.battery_power_w > 0
                            ? -state.battery_power_w * dt / (3600 * c.discharge_efficiency)
                            : -state.battery_power_w * dt * c.charge_efficiency / 3600;
                    EXPECT_NEAR(state.battery_energy_wh, energy + energy_delta, 1e-10);
                    EXPECT_NEAR(solar + state.battery_power_w,
                                state.supplied_power_w + state.curtailed_power_w, 1e-10);
                    EXPECT_NEAR(load, state.supplied_power_w + state.unserved_power_w, 1e-10);
                    EXPECT_GE(state.battery_energy_wh, 0);
                    EXPECT_LE(state.battery_energy_wh, c.capacity_wh);
                }
            }
        }
    }
}

TEST(Solar, ZeroAreaAndEfficiencyProduceNoGeneration) {
    PowerConfig c;
    c.panel_area_m2 = 0;
    EXPECT_EQ(solar_power_w(c, {}, false), 0);
    c = PowerConfig{};
    c.panel_efficiency = 0;
    EXPECT_EQ(solar_power_w(c, {}, false), 0);
}

TEST(Thermal, PreservesNoHeatNoRadiationAndRefinesWithSmallerSteps) {
    ThermalConfig c;
    c.emissivity = 0;
    c.background_w = 0;
    c.internal_heat_fraction = 0;
    EXPECT_NEAR(step_temperature_k(c, 3, 0, 0, 1000), 3, 1e-12);
    EXPECT_NEAR(step_temperature_k(c, 1000, 0, 0, 1000), 1000, 1e-12);
    c = ThermalConfig{};
    double coarse = 300;
    double fine = 300;
    for (int i = 0; i < 100; ++i) {
        coarse = step_temperature_k(c, coarse, 50, 20, 1);
        for (int j = 0; j < 10; ++j) {
            fine = step_temperature_k(c, fine, 50, 20, 0.1);
        }
    }
    EXPECT_NEAR(coarse, fine, 0.001);
}
