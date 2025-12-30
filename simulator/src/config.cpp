#include "aegis/simulation/config.hpp"

#include <charconv>
#include <cmath>
#include <map>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string_view>
#include <system_error>

namespace aegis::simulation {
namespace {
void range(double value, double low, double high, std::string_view name) {
    if (!std::isfinite(value) || value < low || value > high) {
        throw std::invalid_argument(std::string(name) + " is outside its finite model range");
    }
}

std::string trim(std::string value) {
    const auto first = value.find_first_not_of(" \t\r");
    if (first == std::string::npos) {
        return {};
    }
    return value.substr(first, value.find_last_not_of(" \t\r") - first + 1);
}

template <typename T> T number(std::string_view text) {
    T value{};
    const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), value);
    if (error != std::errc{} || end != text.data() + text.size()) {
        throw std::invalid_argument("invalid numeric configuration value");
    }
    return value;
}
} // namespace

void BatteryConfig::validate() const {
    range(capacity_wh, 0.1, 10'000, "battery.capacity_wh");
    range(initial_percent, 0, 100, "battery.initial_percent");
    range(charge_efficiency, 0.01, 1, "battery.charge_efficiency");
    range(discharge_efficiency, 0.01, 1, "battery.discharge_efficiency");
    range(max_charge_w, 0, 10'000, "battery.max_charge_w");
    range(max_discharge_w, 0, 10'000, "battery.max_discharge_w");
}

void PowerConfig::validate() const {
    range(irradiance_w_m2, 0, 2000, "power.irradiance_w_m2");
    range(panel_area_m2, 0, 10, "power.panel_area_m2");
    range(panel_efficiency, 0, 1, "power.panel_efficiency");
    range(calibration_variation, 0, 0.1, "power.calibration_variation");
    range(safe_load_w, 0, 10'000, "power.safe_load_w");
    range(nominal_load_w, safe_load_w, 10'000, "power.nominal_load_w");
    range(science_load_w, nominal_load_w, 10'000, "power.science_load_w");
}

void ThermalConfig::validate() const {
    range(initial_k, 3, 1000, "thermal.initial_k");
    range(capacity_j_k, 1, 1e7, "thermal.capacity_j_k");
    range(absorptivity, 0, 1, "thermal.absorptivity");
    range(sun_area_m2, 0, 10, "thermal.sun_area_m2");
    range(radiator_area_m2, 0, 10, "thermal.radiator_area_m2");
    range(emissivity, 0, 1, "thermal.emissivity");
    range(sink_k, 3, 1000, "thermal.sink_k");
    range(background_w, 0, 10'000, "thermal.background_w");
    range(internal_heat_fraction, 0, 1, "thermal.internal_heat_fraction");
}

void OrbitConfig::validate() const {
    range(altitude_km, 100, 2000, "orbit.altitude_km");
    range(inclination_deg, 0, 180, "orbit.inclination_deg");
    range(ascending_node_deg, 0, 360, "orbit.ascending_node_deg");
    range(initial_anomaly_deg, 0, 360, "orbit.initial_anomaly_deg");
}

void Config::validate() const {
    if (spacecraft_id.empty() || spacecraft_id.size() > 32) {
        throw std::invalid_argument("spacecraft_id must contain 1 to 32 safe ASCII characters");
    }
    for (const char c : spacecraft_id) {
        if (!((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
              c == '-' || c == '_')) {
            throw std::invalid_argument("spacecraft_id contains an unsafe character");
        }
    }
    if (step_us < 1000 || step_us > 1'000'000) {
        throw std::invalid_argument("step_us must be 1000..1000000 microseconds");
    }
    if (telemetry_hz == 0 || telemetry_hz > 100 || 1'000'000 % telemetry_hz != 0 ||
        (1'000'000 / telemetry_hz) % step_us != 0) {
        throw std::invalid_argument("telemetry period must be integral and divisible by step_us");
    }
    static_cast<void>(mode_name(initial_mode));
    static_cast<void>(normalized(attitude));
    battery.validate();
    power.validate();
    thermal.validate();
    orbit.validate();
}

Config read_config(std::istream &input) {
    std::string text;
    char c{};
    while (input.get(c)) {
        if (text.size() == 16'384) {
            throw std::invalid_argument("configuration exceeds 16 KiB");
        }
        text.push_back(c);
    }
    if (input.bad()) {
        throw std::invalid_argument("could not read configuration");
    }
    Config config;
    std::map<std::string, double *> fields{
        {"battery.capacity_wh", &config.battery.capacity_wh},
        {"battery.initial_percent", &config.battery.initial_percent},
        {"battery.charge_efficiency", &config.battery.charge_efficiency},
        {"battery.discharge_efficiency", &config.battery.discharge_efficiency},
        {"battery.max_charge_w", &config.battery.max_charge_w},
        {"battery.max_discharge_w", &config.battery.max_discharge_w},
        {"power.irradiance_w_m2", &config.power.irradiance_w_m2},
        {"power.panel_area_m2", &config.power.panel_area_m2},
        {"power.panel_efficiency", &config.power.panel_efficiency},
        {"power.calibration_variation", &config.power.calibration_variation},
        {"power.safe_load_w", &config.power.safe_load_w},
        {"power.nominal_load_w", &config.power.nominal_load_w},
        {"power.science_load_w", &config.power.science_load_w},
        {"thermal.initial_k", &config.thermal.initial_k},
        {"thermal.capacity_j_k", &config.thermal.capacity_j_k},
        {"thermal.absorptivity", &config.thermal.absorptivity},
        {"thermal.sun_area_m2", &config.thermal.sun_area_m2},
        {"thermal.radiator_area_m2", &config.thermal.radiator_area_m2},
        {"thermal.emissivity", &config.thermal.emissivity},
        {"thermal.sink_k", &config.thermal.sink_k},
        {"thermal.background_w", &config.thermal.background_w},
        {"thermal.internal_heat_fraction", &config.thermal.internal_heat_fraction},
        {"orbit.altitude_km", &config.orbit.altitude_km},
        {"orbit.inclination_deg", &config.orbit.inclination_deg},
        {"orbit.ascending_node_deg", &config.orbit.ascending_node_deg},
        {"orbit.initial_anomaly_deg", &config.orbit.initial_anomaly_deg},
        {"attitude.w", &config.attitude.w},
        {"attitude.x", &config.attitude.x},
        {"attitude.y", &config.attitude.y},
        {"attitude.z", &config.attitude.z},
    };
    std::set<std::string> seen;
    std::istringstream lines(text);
    std::string line;
    while (std::getline(lines, line)) {
        line = trim(line.substr(0, line.find('#')));
        if (line.empty()) {
            continue;
        }
        const auto equals = line.find('=');
        if (equals == std::string::npos) {
            throw std::invalid_argument("configuration requires key=value lines");
        }
        const auto key = trim(line.substr(0, equals));
        const auto value = trim(line.substr(equals + 1));
        if (!seen.insert(key).second) {
            throw std::invalid_argument("duplicate configuration key");
        }
        if (const auto field = fields.find(key); field != fields.end()) {
            *field->second = number<double>(value);
        } else if (key == "spacecraft_id") {
            config.spacecraft_id = value;
        } else if (key == "step_us") {
            config.step_us = number<std::int64_t>(value);
        } else if (key == "telemetry_hz") {
            config.telemetry_hz = number<std::uint32_t>(value);
        } else if (key == "seed") {
            config.seed = number<std::uint32_t>(value);
        } else if (key == "mode") {
            config.initial_mode = parse_mode(value);
        } else {
            throw std::invalid_argument("unknown configuration key");
        }
    }
    config.validate();
    return config;
}

} // namespace aegis::simulation
