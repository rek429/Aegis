#include "aegis/subsystems/models.hpp"

#include <algorithm>
#include <cmath>
#include <stdexcept>

namespace aegis::subsystems {

double solar_incidence(simulation::Quaternion attitude) {
    return std::clamp(simulation::panel_normal(attitude).x, 0.0, 1.0);
}

double solar_power_w(const simulation::PowerConfig &config, simulation::Quaternion attitude,
                     bool eclipsed, double calibration_factor) {
    config.validate();
    if (!std::isfinite(calibration_factor) || calibration_factor < 0.9 ||
        calibration_factor > 1.1) {
        throw std::invalid_argument("solar calibration factor must be 0.9..1.1");
    }
    const double incidence = solar_incidence(attitude);
    return eclipsed ? 0.0
                    : config.irradiance_w_m2 * config.panel_area_m2 * config.panel_efficiency *
                          calibration_factor * incidence;
}

double mode_load_w(const simulation::PowerConfig &config, simulation::Mode mode) {
    config.validate();
    switch (mode) {
    case simulation::Mode::safe:
        return config.safe_load_w;
    case simulation::Mode::nominal:
        return config.nominal_load_w;
    case simulation::Mode::science:
        return config.science_load_w;
    }
    throw std::invalid_argument("invalid operating mode");
}

simulation::ElectricalState step_battery(const simulation::BatteryConfig &config, double energy_wh,
                                         double solar_w, double load_w, double dt_s) {
    config.validate();
    if (!std::isfinite(energy_wh) || energy_wh < 0 || energy_wh > config.capacity_wh ||
        !std::isfinite(solar_w) || solar_w < 0 || solar_w > 100'000 || !std::isfinite(load_w) ||
        load_w < 0 || load_w > 100'000 || !std::isfinite(dt_s) || dt_s < 0 || dt_s > 86'400) {
        throw std::invalid_argument("invalid battery state, power, or integration interval");
    }
    const double net_w = solar_w - load_w;
    double battery_w = 0;
    double unserved_w = 0;
    double curtailed_w = 0;
    if (net_w >= 0) {
        const double headroom_w =
            dt_s > 0 ? (config.capacity_wh - energy_wh) * 3600.0 / (dt_s * config.charge_efficiency)
                     : (energy_wh < config.capacity_wh ? config.max_charge_w : 0.0);
        const double charge_w = std::min({net_w, config.max_charge_w, headroom_w});
        energy_wh += charge_w * config.charge_efficiency * dt_s / 3600.0;
        battery_w = -charge_w;
        curtailed_w = net_w - charge_w;
    } else {
        const double available_w = dt_s > 0
                                       ? energy_wh * 3600.0 * config.discharge_efficiency / dt_s
                                       : (energy_wh > 0 ? config.max_discharge_w : 0.0);
        battery_w = std::min({-net_w, config.max_discharge_w, available_w});
        energy_wh -= battery_w * dt_s / (3600.0 * config.discharge_efficiency);
        unserved_w = -net_w - battery_w;
    }
    // Only roundoff is clamped; charge/discharge limits account for physical saturation above.
    energy_wh = std::clamp(energy_wh, 0.0, config.capacity_wh);
    const double fraction = energy_wh / config.capacity_wh;
    const double supplied_w = load_w - unserved_w;
    const bool powered = solar_w > 1e-12 || (energy_wh > 1e-12 && config.max_discharge_w > 0);
    // Deliberately simple state-of-charge voltage proxy, not an electrochemical model.
    const double voltage = powered ? 10.8 + 1.8 * fraction : 0.0;
    return {energy_wh, 100.0 * fraction, solar_w,     load_w, supplied_w,
            battery_w, unserved_w,       curtailed_w, voltage};
}

} // namespace aegis::subsystems
