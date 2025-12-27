#include "aegis/simulation/state.hpp"

#include <cmath>
#include <stdexcept>

namespace aegis::simulation {

std::string_view mode_name(Mode mode) {
    switch (mode) {
    case Mode::safe:
        return "safe";
    case Mode::nominal:
        return "nominal";
    case Mode::science:
        return "science";
    }
    throw std::invalid_argument("invalid operating mode");
}

Mode parse_mode(std::string_view name) {
    if (name == "safe") {
        return Mode::safe;
    }
    if (name == "nominal") {
        return Mode::nominal;
    }
    if (name == "science") {
        return Mode::science;
    }
    throw std::invalid_argument("unknown operating mode");
}

Quaternion normalized(Quaternion q) {
    const double length = std::hypot(std::hypot(q.w, q.x), std::hypot(q.y, q.z));
    if (!std::isfinite(length) || length < 1e-12) {
        throw std::invalid_argument("attitude must have a finite nonzero norm");
    }
    return {q.w / length, q.x / length, q.y / length, q.z / length};
}

Vector3 panel_normal(Quaternion value) {
    const auto q = normalized(value);
    // Rotate the body +X panel normal into the inertial reference frame.
    return {1.0 - 2.0 * (q.y * q.y + q.z * q.z), 2.0 * (q.x * q.y + q.w * q.z),
            2.0 * (q.x * q.z - q.w * q.y)};
}

} // namespace aegis::simulation
