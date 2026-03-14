#pragma once

#include "aegis/simulation/clock.hpp"
#include "aegis/simulation/config.hpp"
#include "aegis/simulation/faults.hpp"
#include "aegis/simulation/state.hpp"

#include <cstdint>
#include <optional>
#include <string>

namespace aegis::simulation {

struct Telemetry {
    std::string spacecraft_id;
    std::uint64_t telemetry_sequence{};
    std::uint32_t telemetry_rate_hz{};
    SpacecraftState state;
};

class Spacecraft {
  public:
    explicit Spacecraft(Config config, FaultPlan faults = FaultPlan{});
    // Exactly one physics step. Reporting does not alter or skip the physics step.
    [[nodiscard]] std::optional<Telemetry> advance();
    [[nodiscard]] const SpacecraftState &state() const noexcept;
    [[nodiscard]] const Config &config() const noexcept;
    [[nodiscard]] double solar_calibration_factor() const noexcept;
    void set_mode(Mode target);
    void set_telemetry_rate(std::uint32_t hz);
    void set_attitude(Quaternion orientation);

  private:
    Config config_;
    FaultPlan faults_;
    Clock clock_;
    SpacecraftState state_;
    double calibration_factor_{};
    std::uint64_t telemetry_sequence_{};
};

} // namespace aegis::simulation
