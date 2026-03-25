#include "aegis/simulation/faults.hpp"
#include "aegis/simulation/spacecraft.hpp"
#include "aegis/simulation/telemetry.hpp"
#include <gtest/gtest.h>
#include <limits>
#include <sstream>

using namespace aegis::simulation;

TEST(FaultPlan, HalfOpenWindowsAndDistinctConcurrentFaults) {
    FaultPlan plan(
        {{FaultKind::solar_failure, 100, 200, 1}, {FaultKind::sensor_invalid, 100, 200, 1}});
    EXPECT_FALSE(plan.active(FaultKind::solar_failure, 99));
    EXPECT_TRUE(plan.active(FaultKind::solar_failure, 100));
    EXPECT_TRUE(plan.active(FaultKind::sensor_invalid, 299));
    EXPECT_FALSE(plan.active(FaultKind::solar_failure, 300));
}
TEST(FaultPlan, RejectsMalformedOversizedAndAmbiguousSchedules) {
    for (const std::string text : {"bogus 0 10 1", "solar_failure 0 0 1", "ack_delay 0 100 11",
                                   "low_voltage -1 10 1", "solar_failure 0 100 1 extra"}) {
        std::istringstream input(text);
        EXPECT_THROW(static_cast<void>(read_fault_plan(input)), std::invalid_argument);
    }
    EXPECT_THROW(
        FaultPlan({{FaultKind::solar_failure, 0, 200, 1}, {FaultKind::solar_failure, 100, 200, 1}}),
        std::invalid_argument);
    std::string embedded_nul = "solar_failure 0 100 1";
    embedded_nul.push_back('\0');
    embedded_nul += "hidden";
    std::istringstream nul(embedded_nul);
    EXPECT_THROW(static_cast<void>(read_fault_plan(nul)), std::invalid_argument);
    std::istringstream huge(std::string(10000, 'x'));
    EXPECT_THROW(static_cast<void>(read_fault_plan(huge)), std::invalid_argument);
    EXPECT_THROW(FaultPlan(std::vector<Fault>(33, {FaultKind::solar_failure, 0, 1, 1})),
                 std::invalid_argument);
    EXPECT_THROW(
        FaultPlan({{FaultKind::solar_failure, 0, 1, std::numeric_limits<double>::infinity()}}),
        std::invalid_argument);
}
TEST(FaultPlan, ParsesEverySupportedScenario) {
    std::istringstream input(
        "battery_drain 0 100 100\nlow_voltage 0 100 1\n"
        "solar_failure 0 100 1\noverheating 0 100 200\nthermal_failure 0 100 1\n"
        "sensor_invalid 0 100 1\ncommunication_loss 0 100 1\nack_delay 0 100 2\n"
        "ack_loss 0 100 1\ntelemetry_generation 0 100 1\ntelemetry_delivery 0 100 1\n");
    const auto plan = read_fault_plan(input);
    EXPECT_TRUE(plan.active(FaultKind::telemetry_delivery, 99));
    EXPECT_DOUBLE_EQ(plan.value(FaultKind::overheating, 0), 200);
}
TEST(FaultModels, SolarFailureAndVoltageRecoverAtWindowEnd) {
    Config config;
    config.telemetry_hz = 10;
    Spacecraft craft(config, FaultPlan({{FaultKind::solar_failure, 100'000, 200'000, 1},
                                        {FaultKind::low_voltage, 100'000, 200'000, 1}}));
    const auto faulted = craft.advance();
    ASSERT_TRUE(faulted);
    EXPECT_EQ(faulted->state.electrical.solar_power_w, 0);
    EXPECT_LT(faulted->state.electrical.bus_voltage_v, 9);
    EXPECT_FALSE(faulted->state.solar_healthy);
    static_cast<void>(craft.advance());
    const auto recovered = craft.advance();
    ASSERT_TRUE(recovered);
    EXPECT_GT(recovered->state.electrical.solar_power_w, 0);
    EXPECT_GT(recovered->state.electrical.bus_voltage_v, 11);
    EXPECT_TRUE(recovered->state.solar_healthy);
}
TEST(FaultModels, HeatingAndCoolingFailureChangeActualModelState) {
    Config config;
    Spacecraft normal(config);
    Spacecraft hot(config, FaultPlan({{FaultKind::overheating, 0, 10'000'000, 1000},
                                      {FaultKind::thermal_failure, 0, 10'000'000, 1}}));
    for (int i = 0; i < 50; ++i) {
        static_cast<void>(normal.advance());
        static_cast<void>(hot.advance());
    }
    EXPECT_GT(hot.state().temperature_k, normal.state().temperature_k);
    EXPECT_FALSE(hot.state().thermal_healthy);
}
TEST(FaultModels, SensorFailureDoesNotCorruptInternalPhysicsAndRecovers) {
    Config config;
    config.telemetry_hz = 10;
    Spacecraft normal(config);
    Spacecraft sensor(config, FaultPlan({{FaultKind::sensor_invalid, 0, 200'000, 1}}));
    auto sample = sensor.advance();
    static_cast<void>(normal.advance());
    ASSERT_TRUE(sample);
    EXPECT_FALSE(sample->state.temperature_valid);
    EXPECT_DOUBLE_EQ(sensor.state().temperature_k, normal.state().temperature_k);
    EXPECT_NE(telemetry_json(*sample).find("\"temperature\":false"), std::string::npos);
    static_cast<void>(sensor.advance());
    EXPECT_TRUE(sensor.state().temperature_valid);
}
TEST(FaultModels, GenerationLossConsumesTelemetryCounterWithoutSkippingPhysics) {
    Config config;
    config.telemetry_hz = 10;
    Spacecraft craft(config, FaultPlan({{FaultKind::telemetry_generation, 0, 300'000, 1}}));
    EXPECT_FALSE(craft.advance());
    EXPECT_FALSE(craft.advance());
    const auto sample = craft.advance();
    ASSERT_TRUE(sample);
    EXPECT_EQ(sample->telemetry_sequence, 3);
    EXPECT_EQ(sample->state.simulation_time_us, 300'000);
}
TEST(FaultModels, DrainConsumesEnergyWithoutInstantRestoration) {
    Config config;
    config.battery.capacity_wh = 0.1;
    config.battery.initial_percent = 10;
    config.initial_mode = Mode::safe;
    Spacecraft normal(config);
    Spacecraft drain(config, FaultPlan({{FaultKind::battery_drain, 0, 2'000'000, 1000},
                                        {FaultKind::solar_failure, 0, 2'000'000, 1}}));
    for (int i = 0; i < 20; ++i) {
        static_cast<void>(normal.advance());
        static_cast<void>(drain.advance());
    }
    EXPECT_LT(drain.state().electrical.battery_percent, normal.state().electrical.battery_percent);
    EXPECT_LT(drain.state().electrical.battery_percent, 10);
}
TEST(FaultModels, ReplayHasIdenticalTelemetryWithSameSeedAndSchedule) {
    Config config;
    config.telemetry_hz = 10;
    FaultPlan plan({{FaultKind::sensor_invalid, 200'000, 500'000, 1},
                    {FaultKind::overheating, 100'000, 600'000, 500}});
    Spacecraft first(config, plan), second(config, plan);
    for (int i = 0; i < 50; ++i) {
        const auto a = first.advance();
        const auto b = second.advance();
        ASSERT_TRUE(a);
        ASSERT_TRUE(b);
        EXPECT_EQ(telemetry_json(*a), telemetry_json(*b));
    }
}
