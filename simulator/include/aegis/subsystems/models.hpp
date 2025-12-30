#pragma once

#include "aegis/simulation/config.hpp"
#include "aegis/simulation/state.hpp"

namespace aegis::subsystems {

inline constexpr double earth_radius_km = 6378.0;
inline constexpr double earth_mu_km3_s2 = 398600.435507;
inline constexpr double sidereal_day_s = 86164.09054;
inline constexpr double stefan_boltzmann_w_m2_k4 = 5.670374419e-8;

// Pure subsystem interfaces: no clocks, sockets, databases, or shared mutable state.
[[nodiscard]] double orbital_period_s(const simulation::OrbitConfig &config);
[[nodiscard]] simulation::OrbitState orbit_at(const simulation::OrbitConfig &config,
                                              double simulation_time_s);
[[nodiscard]] bool in_earth_shadow(simulation::Vector3 position_eci_km);
[[nodiscard]] double solar_incidence(simulation::Quaternion attitude);
[[nodiscard]] double solar_power_w(const simulation::PowerConfig &config,
                                   simulation::Quaternion attitude, bool eclipsed,
                                   double calibration_factor = 1.0);
[[nodiscard]] double mode_load_w(const simulation::PowerConfig &config, simulation::Mode mode);
[[nodiscard]] simulation::ElectricalState step_battery(const simulation::BatteryConfig &config,
                                                       double energy_wh, double solar_w,
                                                       double load_w, double dt_s);
[[nodiscard]] double step_temperature_k(const simulation::ThermalConfig &config,
                                        double temperature_k, double absorbed_solar_w,
                                        double supplied_electrical_w, double dt_s);

} // namespace aegis::subsystems
