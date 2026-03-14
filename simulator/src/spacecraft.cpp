#include "aegis/simulation/spacecraft.hpp"
#include "aegis/subsystems/models.hpp"

#include <random>
#include <stdexcept>
#include <utility>

namespace aegis::simulation {

Spacecraft::Spacecraft(Config config, FaultPlan faults)
    : config_(std::move(config)), faults_(std::move(faults)), clock_(config_.step_us) {
    config_.validate();
    std::mt19937 random(config_.seed);
    const double unit = static_cast<double>(random()) / static_cast<double>(std::mt19937::max());
    calibration_factor_ = 1.0 + (2.0 * unit - 1.0) * config_.power.calibration_variation;
    state_.mode = Mode::safe;
    state_.attitude = normalized(config_.attitude);
    state_.temperature_k = config_.thermal.initial_k;
    state_.orbit = subsystems::orbit_at(config_.orbit, 0);
    state_.electrical.battery_energy_wh =
        config_.battery.capacity_wh * (config_.battery.initial_percent / 100.0);
    state_.electrical.battery_percent = config_.battery.initial_percent;
    // Apply the same guards to the initial mode as later explicit mode transitions.
    if (config_.initial_mode == Mode::science) {
        set_mode(Mode::nominal);
    }
    set_mode(config_.initial_mode);
    state_.electrical = subsystems::step_battery(
        config_.battery, state_.electrical.battery_energy_wh,
        subsystems::solar_power_w(config_.power, state_.attitude, state_.orbit.eclipsed,
                                  calibration_factor_),
        subsystems::mode_load_w(config_.power, state_.mode), 0);
}

std::optional<Telemetry> Spacecraft::advance() {
    auto next_clock = clock_;
    next_clock.advance();
    auto next = state_;
    next.simulation_time_us = next_clock.elapsed_us();
    const double time_s = static_cast<double>(next.simulation_time_us) / 1'000'000.0;
    const double dt_s = static_cast<double>(config_.step_us) / 1'000'000.0;
    next.orbit = subsystems::orbit_at(config_.orbit, time_s);
    double generation = subsystems::solar_power_w(config_.power, next.attitude, next.orbit.eclipsed,
                                                  calibration_factor_);
    next.fault_metadata = !faults_.empty();
    next.temperature_valid = !faults_.active(FaultKind::sensor_invalid, next.simulation_time_us);
    next.solar_healthy = !faults_.active(FaultKind::solar_failure, next.simulation_time_us);
    next.thermal_healthy = !faults_.active(FaultKind::thermal_failure, next.simulation_time_us);
    if (!next.solar_healthy)
        generation = 0;
    const double load = subsystems::mode_load_w(config_.power, next.mode) +
                        faults_.value(FaultKind::battery_drain, next.simulation_time_us);
    next.electrical = subsystems::step_battery(config_.battery, state_.electrical.battery_energy_wh,
                                               generation, load, dt_s);
    if (faults_.active(FaultKind::low_voltage, next.simulation_time_us))
        next.electrical.bus_voltage_v *= 0.7;
    auto thermal = config_.thermal;
    thermal.background_w += faults_.value(FaultKind::overheating, next.simulation_time_us);
    if (!next.thermal_healthy)
        thermal.emissivity = 0;
    const double absorbed_solar =
        next.orbit.eclipsed
            ? 0.0
            : config_.power.irradiance_w_m2 * config_.thermal.sun_area_m2 *
                  config_.thermal.absorptivity * subsystems::solar_incidence(next.attitude);
    next.temperature_k = subsystems::step_temperature_k(
        thermal, state_.temperature_k, absorbed_solar, next.electrical.supplied_power_w, dt_s);
    std::optional<Telemetry> sample;
    const bool due = next.simulation_time_us % (1'000'000 / config_.telemetry_hz) == 0;
    if (due) {
        sample =
            Telemetry{config_.spacecraft_id, telemetry_sequence_ + 1, config_.telemetry_hz, next};
    }
    // Commit only once all models and snapshot construction have succeeded.
    state_ = next;
    clock_ = next_clock;
    if (due) {
        ++telemetry_sequence_;
    }
    if (faults_.active(FaultKind::telemetry_generation, next.simulation_time_us))
        return std::nullopt;
    return sample;
}

const SpacecraftState &Spacecraft::state() const noexcept { return state_; }
const Config &Spacecraft::config() const noexcept { return config_; }
double Spacecraft::solar_calibration_factor() const noexcept { return calibration_factor_; }

void Spacecraft::set_mode(Mode target) {
    static_cast<void>(mode_name(target));
    if (target == state_.mode || target == Mode::safe) {
        state_.mode = target;
        return;
    }
    const double percent = state_.electrical.battery_percent;
    const double celsius = state_.temperature_k - 273.15;
    if (state_.mode == Mode::safe && target == Mode::science) {
        throw std::invalid_argument("safe mode must transition through nominal before science");
    }
    if (state_.mode == Mode::safe && (percent < 20 || celsius < -10 || celsius > 60)) {
        throw std::invalid_argument(
            "nominal entry requires battery >=20% and temperature -10..60 C");
    }
    if (target == Mode::science && (percent < 30 || celsius < 0 || celsius > 50)) {
        throw std::invalid_argument("science entry requires battery >=30% and temperature 0..50 C");
    }
    state_.mode = target;
}

void Spacecraft::set_attitude(Quaternion orientation) { state_.attitude = normalized(orientation); }

void Spacecraft::set_telemetry_rate(std::uint32_t hz) {
    auto candidate = config_;
    candidate.telemetry_hz = hz;
    candidate.validate();
    config_.telemetry_hz = hz;
}

} // namespace aegis::simulation
