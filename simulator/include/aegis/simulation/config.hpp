#pragma once

#include "aegis/simulation/state.hpp"

#include <cstdint>
#include <istream>
#include <string>

namespace aegis::simulation {

struct BatteryConfig {
    double capacity_wh{100.0};
    double initial_percent{80.0};
    double charge_efficiency{0.95};
    double discharge_efficiency{0.95};
    double max_charge_w{60.0};
    double max_discharge_w{80.0};
    void validate() const;
};

struct PowerConfig {
    double irradiance_w_m2{1361.0};
    double panel_area_m2{0.12};
    double panel_efficiency{0.28};
    double calibration_variation{0.01};
    double safe_load_w{8.0};
    double nominal_load_w{20.0};
    double science_load_w{35.0};
    void validate() const;
};

struct ThermalConfig {
    double initial_k{293.15};
    double capacity_j_k{2000.0};
    double absorptivity{0.6};
    double sun_area_m2{0.05};
    double radiator_area_m2{0.2};
    double emissivity{0.8};
    double sink_k{3.0};
    double background_w{10.0};
    double internal_heat_fraction{0.8};
    void validate() const;
};

struct OrbitConfig {
    double altitude_km{410.0};
    double inclination_deg{51.6};
    double ascending_node_deg{0.0};
    double initial_anomaly_deg{0.0};
    void validate() const;
};

struct Config {
    std::string spacecraft_id{"AEGIS-SAT-001"};
    std::int64_t step_us{100'000};
    std::uint32_t telemetry_hz{1};
    std::uint32_t seed{42};
    Mode initial_mode{Mode::nominal};
    Quaternion attitude;
    BatteryConfig battery;
    PowerConfig power;
    ThermalConfig thermal;
    OrbitConfig orbit;
    void validate() const;
};

// Strict, bounded key=value configuration. Unknown/repeated keys are errors.
[[nodiscard]] Config read_config(std::istream &input);

} // namespace aegis::simulation
