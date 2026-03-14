#pragma once

#include <cstdint>
#include <string_view>

namespace aegis::simulation {

struct Vector3 {
    double x{};
    double y{};
    double z{};
};

// Scalar-first, body-to-inertial orientation. A model accepts only a normalized copy.
struct Quaternion {
    double w{1.0};
    double x{};
    double y{};
    double z{};
};

enum class Mode { safe, nominal, science };
[[nodiscard]] std::string_view mode_name(Mode mode);
[[nodiscard]] Mode parse_mode(std::string_view name);
[[nodiscard]] Quaternion normalized(Quaternion value);
[[nodiscard]] Vector3 panel_normal(Quaternion orientation);

struct OrbitState {
    Vector3 position_eci_km;
    double altitude_km{};
    double latitude_deg{};
    double longitude_deg{};
    bool eclipsed{};
};

struct ElectricalState {
    double battery_energy_wh{};
    double battery_percent{};
    double solar_power_w{};
    double load_power_w{};
    double supplied_power_w{};
    double battery_power_w{}; // Positive: discharge into bus. Negative: bus charging battery.
    double unserved_power_w{};
    double curtailed_power_w{};
    double bus_voltage_v{};
};

struct SpacecraftState {
    std::int64_t simulation_time_us{};
    Mode mode{Mode::nominal};
    Quaternion attitude;
    OrbitState orbit;
    ElectricalState electrical;
    double temperature_k{};
    bool fault_metadata{false};
    bool temperature_valid{true};
    bool solar_healthy{true};
    bool thermal_healthy{true};
};

} // namespace aegis::simulation
