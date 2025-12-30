#include "aegis/subsystems/models.hpp"

#include <algorithm>
#include <cmath>
#include <stdexcept>

namespace aegis::subsystems {
namespace {
double fourth(double value) {
    const double square = value * value;
    return square * square;
}
} // namespace

double step_temperature_k(const simulation::ThermalConfig &config, double temperature_k,
                          double absorbed_solar_w, double supplied_electrical_w, double dt_s) {
    config.validate();
    if (!std::isfinite(temperature_k) || temperature_k < 3 || temperature_k > 1000 ||
        !std::isfinite(absorbed_solar_w) || absorbed_solar_w < 0 || absorbed_solar_w > 100'000 ||
        !std::isfinite(supplied_electrical_w) || supplied_electrical_w < 0 ||
        supplied_electrical_w > 100'000 || !std::isfinite(dt_s) || dt_s <= 0 || dt_s > 86'400) {
        throw std::invalid_argument("invalid thermal state, heating, or integration interval");
    }
    const double heating_w = absorbed_solar_w + config.background_w +
                             config.internal_heat_fraction * supplied_electrical_w;
    const double radiative = config.emissivity * config.radiator_area_m2 * stefan_boltzmann_w_m2_k4;
    const auto residual = [&](double next_k) {
        return next_k - temperature_k -
               dt_s / config.capacity_j_k *
                   (heating_w - radiative * (fourth(next_k) - fourth(config.sink_k)));
    };
    // Backward Euler has a strictly increasing residual, so bracketed bisection is bounded
    // and cannot numerically overshoot the positive equilibrium as explicit Euler can.
    if (residual(1000) < 0) {
        throw std::runtime_error("temperature would exceed the 1000 K model envelope");
    }
    double low = 3;
    double high = 1000;
    for (int i = 0; i < 80; ++i) {
        const double middle = (low + high) / 2.0;
        if (residual(middle) > 0) {
            high = middle;
        } else {
            low = middle;
        }
    }
    const double result = (low + high) / 2.0;
    if (!std::isfinite(result)) {
        throw std::runtime_error("nonfinite thermal result");
    }
    return result;
}

} // namespace aegis::subsystems
