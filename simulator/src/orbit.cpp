#include "aegis/subsystems/models.hpp"

#include <cmath>
#include <numbers>
#include <stdexcept>

namespace aegis::subsystems {
namespace {
constexpr double radians = std::numbers::pi / 180.0;
constexpr double tau = 2.0 * std::numbers::pi;
} // namespace

double orbital_period_s(const simulation::OrbitConfig &config) {
    config.validate();
    const double radius = earth_radius_km + config.altitude_km;
    return tau * std::sqrt(radius * radius * radius / earth_mu_km3_s2);
}

bool in_earth_shadow(simulation::Vector3 r) {
    const double radius = std::hypot(r.x, r.y, r.z);
    if (!std::isfinite(r.x) || !std::isfinite(r.y) || !std::isfinite(r.z) ||
        !std::isfinite(radius) || radius <= earth_radius_km) {
        throw std::invalid_argument("eclipse position must be finite and outside Earth");
    }
    // Sun fixed along inertial +X: Earth's shadow is a cylinder extending along -X.
    return r.x < 0.0 && std::hypot(r.y, r.z) < earth_radius_km;
}

simulation::OrbitState orbit_at(const simulation::OrbitConfig &config, double time_s) {
    config.validate();
    if (!std::isfinite(time_s) || time_s < 0.0 || time_s > 31'536'000.0) {
        throw std::invalid_argument("orbit time must be within one simulated year");
    }
    const double radius = earth_radius_km + config.altitude_km;
    const double angle = std::remainder(
        tau * time_s / orbital_period_s(config) + config.initial_anomaly_deg * radians, tau);
    const double inclination = config.inclination_deg * radians;
    const double node = config.ascending_node_deg * radians;
    const double x = radius * std::cos(angle);
    const double y = radius * std::sin(angle);
    const simulation::Vector3 position{
        std::cos(node) * x - std::sin(node) * std::cos(inclination) * y,
        std::sin(node) * x + std::cos(node) * std::cos(inclination) * y, std::sin(inclination) * y};
    const double rotation = std::remainder(tau * time_s / sidereal_day_s, tau);
    const double ecef_x = std::cos(rotation) * position.x + std::sin(rotation) * position.y;
    const double ecef_y = -std::sin(rotation) * position.x + std::cos(rotation) * position.y;
    double longitude = std::atan2(ecef_y, ecef_x) / radians;
    if (longitude >= 180.0) {
        longitude -= 360.0;
    }
    return {position, radius - earth_radius_km,
            std::atan2(position.z, std::hypot(position.x, position.y)) / radians, longitude,
            in_earth_shadow(position)};
}

} // namespace aegis::subsystems
