#include "aegis/commands/engine.hpp"
#include "aegis/simulation/telemetry.hpp"
#include <gtest/gtest.h>

namespace {
using namespace std::chrono_literals;
using aegis::protocol::Json;
const std::string boot = "11111111-1111-4111-8111-111111111111";
const auto now = aegis::commands::utc_time("2026-11-22T00:00:00Z");
const auto steady = aegis::commands::Steady::time_point{};
class CommandTest : public ::testing::Test {
  protected:
    aegis::protocol::Protocol protocol{AEGIS_SCHEMA_DIR};
    aegis::commands::Engine engine{protocol, "AEGIS-SAT-001", boot};
    aegis::simulation::Spacecraft craft{aegis::simulation::Config{}};
    Json request(std::string name, Json args = Json::object()) {
        auto value = protocol.envelope("command", "AEGIS-SAT-001", "ground", boot, 1,
                                       {{"command_id", aegis::protocol::boot_uuid()},
                                        {"target_boot_id", boot},
                                        {"created_at", "2026-11-22T00:00:00Z"},
                                        {"expires_at", "2026-11-22T00:00:10Z"},
                                        {"name", name},
                                        {"arguments", args}});
        value["sent_at"] = "2026-11-22T00:00:00Z";
        return value;
    }
};

TEST_F(CommandTest, AcceptedIsNotAppliedUntilPhysicsBoundary) {
    const auto command = request("set_mode", {{"mode", "safe"}});
    EXPECT_EQ(engine.submit(command, now, steady).at("status"), "accepted");
    EXPECT_EQ(craft.state().mode, aegis::simulation::Mode::nominal);
    engine.step(craft, 0, 0, now, steady);
    const auto results = engine.take_results();
    ASSERT_EQ(results.size(), 1U);
    EXPECT_EQ(results[0].at("status"), "applied");
    EXPECT_EQ(craft.state().mode, aegis::simulation::Mode::safe);
    EXPECT_EQ(results[0].at("result").at("applied_at_simulation_time_us"), 0);
}

TEST_F(CommandTest, RepeatedIdReplaysOutcomeWithoutExecutingTwice) {
    auto command = request("request_status");
    EXPECT_EQ(engine.submit(command, now, steady).at("status"), "accepted");
    EXPECT_EQ(engine.submit(command, now, steady).at("status"), "accepted");
    engine.step(craft, 0, 0, now, steady);
    auto results = engine.take_results();
    ASSERT_EQ(results.size(), 1U);
    command["sequence"] = 2;
    const auto replay = engine.submit(command, now, steady);
    EXPECT_EQ(replay, results[0]);
    EXPECT_EQ(replay.at("result").at("applied_commands"), 1);
    engine.step(craft, 0, 0, now, steady);
    EXPECT_TRUE(engine.take_results().empty());
    command["payload"]["name"] = "request_diagnostics";
    EXPECT_EQ(engine.submit(command, now, steady).at("reason_code"), "invalid_arguments");
}

TEST_F(CommandTest, RateChangePreservesClockAndPhysics) {
    const auto command = request("set_telemetry_rate", {{"hz", 10}});
    static_cast<void>(engine.submit(command, now, steady));
    engine.step(craft, 0, 0, now, steady);
    aegis::simulation::Spacecraft reference{aegis::simulation::Config{}};
    unsigned samples = 0;
    for (int i = 0; i < 20; ++i) {
        if (craft.advance())
            ++samples;
        static_cast<void>(reference.advance());
    }
    EXPECT_EQ(samples, 20U);
    EXPECT_EQ(craft.config().step_us, 100000);
    EXPECT_EQ(craft.state().simulation_time_us, reference.state().simulation_time_us);
    EXPECT_DOUBLE_EQ(craft.state().electrical.battery_energy_wh,
                     reference.state().electrical.battery_energy_wh);
    EXPECT_DOUBLE_EQ(craft.state().temperature_k, reference.state().temperature_k);
}

TEST_F(CommandTest, IncompatibleRateRejectsWithoutChangingSettings) {
    const auto command = request("set_telemetry_rate", {{"hz", 8}});
    static_cast<void>(engine.submit(command, now, steady));
    engine.step(craft, 0, 0, now, steady);
    EXPECT_EQ(engine.take_results()[0].at("reason_code"), "invalid_arguments");
    EXPECT_EQ(craft.config().telemetry_hz, 1U);
}

TEST_F(CommandTest, ModeGuardsArePreserved) {
    craft.set_mode(aegis::simulation::Mode::safe);
    const auto command = request("set_mode", {{"mode", "science"}});
    static_cast<void>(engine.submit(command, now, steady));
    engine.step(craft, 0, 0, now, steady);
    EXPECT_EQ(engine.take_results()[0].at("status"), "rejected");
    EXPECT_EQ(craft.state().mode, aegis::simulation::Mode::safe);
}

TEST_F(CommandTest, ExpiryIsCheckedAtSubmissionAndApplication) {
    auto command = request("set_mode", {{"mode", "safe"}});
    EXPECT_EQ(engine.submit(command, now + 10s, steady).at("reason_code"), "expired");
    EXPECT_EQ(engine.submit(command, now, steady).at("status"), "accepted");
    engine.step(craft, 0, 0, now + 10s, steady + 10s);
    EXPECT_EQ(engine.take_results()[0].at("reason_code"), "expired");
    EXPECT_EQ(craft.state().mode, aegis::simulation::Mode::nominal);
}

TEST_F(CommandTest, MonotonicDeadlineSurvivesBackwardUtcCorrection) {
    const auto command = request("set_mode", {{"mode", "safe"}});
    static_cast<void>(engine.submit(command, now, steady));
    engine.step(craft, 0, 0, now - 20s, steady + 11s);
    EXPECT_EQ(engine.take_results()[0].at("reason_code"), "expired");
}

TEST_F(CommandTest, WrongBootAndExcessiveLifetimeAreRejected) {
    auto command = request("request_status");
    command["payload"]["target_boot_id"] = aegis::protocol::boot_uuid();
    EXPECT_EQ(engine.submit(command, now, steady).at("reason_code"), "wrong_boot");
    command["payload"]["target_boot_id"] = boot;
    command["payload"]["expires_at"] = "2026-11-22T00:02:00Z";
    EXPECT_EQ(engine.submit(command, now, steady).at("reason_code"), "invalid_arguments");
}

TEST_F(CommandTest, CacheCapacityRetainsLiveDeduplicationEntries) {
    aegis::commands::Engine limited{protocol, "AEGIS-SAT-001", boot, 1};
    auto first = request("request_status"), second = request("request_status");
    static_cast<void>(limited.submit(first, now, steady));
    limited.step(craft, 0, 0, now, steady);
    static_cast<void>(limited.take_results());
    EXPECT_EQ(limited.submit(second, now, steady).at("reason_code"), "busy");
    EXPECT_EQ(limited.submit(first, now, steady).at("status"), "applied");
    second["payload"]["created_at"] = "2026-11-22T00:11:00Z";
    second["payload"]["expires_at"] = "2026-11-22T00:11:10Z";
    EXPECT_EQ(limited.submit(second, now + 660s, steady + 660s).at("status"), "accepted");
}

TEST_F(CommandTest, PendingQueueIsBounded) {
    for (int i = 0; i < 32; ++i)
        EXPECT_EQ(engine.submit(request("request_status"), now, steady).at("status"), "accepted");
    EXPECT_EQ(engine.submit(request("request_status"), now, steady).at("reason_code"), "busy");
}

TEST_F(CommandTest, ClearOnlySupportedOverflowLatchAndPreserveCounters) {
    engine.step(craft, 7, 2, now, steady);
    static_cast<void>(engine.submit(request("request_diagnostics"), now, steady));
    engine.step(craft, 7, 2, now, steady);
    auto before = engine.take_results()[0].at("result");
    EXPECT_EQ(before.at("telemetry_overflow_latched"), true);
    EXPECT_EQ(before.at("telemetry_drops"), 7);
    static_cast<void>(
        engine.submit(request("clear_fault", {{"fault_id", "telemetry_overflow"}}), now, steady));
    engine.step(craft, 7, 2, now, steady);
    EXPECT_EQ(engine.take_results()[0].at("result").at("fault_active"), false);
    static_cast<void>(engine.submit(request("request_diagnostics"), now, steady));
    engine.step(craft, 7, 2, now, steady);
    const auto after = engine.take_results()[0].at("result");
    EXPECT_EQ(after.at("telemetry_overflow_latched"), false);
    EXPECT_EQ(after.at("telemetry_drops"), 7);
    static_cast<void>(
        engine.submit(request("clear_fault", {{"fault_id", "low_battery"}}), now, steady));
    engine.step(craft, 7, 2, now, steady);
    EXPECT_EQ(engine.take_results()[0].at("reason_code"), "unsupported");
}

TEST_F(CommandTest, UnsupportedAndMalformedRequestsNeverEnterQueue) {
    auto command = request("request_status");
    command["payload"]["name"] = "shell";
    EXPECT_THROW(static_cast<void>(engine.submit(command, now, steady)), aegis::protocol::Error);
    command = request("set_telemetry_rate", {{"hz", 10}});
    command["payload"]["arguments"]["hz"] = true;
    EXPECT_THROW(static_cast<void>(engine.submit(command, now, steady)), aegis::protocol::Error);
    engine.step(craft, 0, 0, now, steady);
    EXPECT_TRUE(engine.take_results().empty());
}
} // namespace
