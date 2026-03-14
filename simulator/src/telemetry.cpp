#include "aegis/simulation/telemetry.hpp"

#include <cmath>
#include <iomanip>
#include <limits>
#include <locale>
#include <sstream>
#include <stdexcept>

namespace aegis::simulation {
namespace {
void finite_range(double value, double low, double high) {
    if (!std::isfinite(value) || value < low || value > high) {
        throw std::invalid_argument("telemetry contains an invalid numeric field");
    }
}
} // namespace

std::string telemetry_json(const Telemetry &sample) {
    Config identity;
    identity.spacecraft_id = sample.spacecraft_id;
    identity.validate();
    if (sample.telemetry_sequence == 0 || sample.telemetry_sequence > 9'007'199'254'740'991ULL ||
        sample.telemetry_rate_hz == 0 || sample.telemetry_rate_hz > 100 ||
        1'000'000 % sample.telemetry_rate_hz != 0 || sample.state.simulation_time_us <= 0 ||
        sample.state.simulation_time_us > 31'536'000'000'000LL ||
        sample.state.simulation_time_us % (1'000'000 / sample.telemetry_rate_hz) != 0) {
        throw std::invalid_argument("invalid telemetry identity, rate, sequence, or timestamp");
    }
    const auto &s = sample.state;
    const auto &e = s.electrical;
    const auto &q = s.attitude;
    finite_range(e.battery_energy_wh, 0, 10'000);
    finite_range(e.battery_percent, 0, 100);
    for (const double power : {e.solar_power_w, e.load_power_w, e.supplied_power_w,
                               e.unserved_power_w, e.curtailed_power_w}) {
        finite_range(power, 0, 100'000);
    }
    finite_range(e.battery_power_w, -100'000, 100'000);
    finite_range(e.bus_voltage_v, 0, 12.6000000001);
    finite_range(s.temperature_k, 3, 1000);
    finite_range(s.orbit.altitude_km, 100, 2000);
    finite_range(s.orbit.latitude_deg, -90, 90);
    finite_range(s.orbit.longitude_deg, -180, 180);
    if (s.orbit.longitude_deg == 180) {
        throw std::invalid_argument("telemetry longitude must be less than 180 degrees");
    }
    for (const double position :
         {s.orbit.position_eci_km.x, s.orbit.position_eci_km.y, s.orbit.position_eci_km.z}) {
        finite_range(position, -10'000, 10'000);
    }
    const auto unit = normalized(q);
    for (const double component : {q.w, q.x, q.y, q.z}) {
        finite_range(component, -1, 1);
    }
    if (std::abs(unit.w - q.w) > 1e-12 || std::abs(unit.x - q.x) > 1e-12 ||
        std::abs(unit.y - q.y) > 1e-12 || std::abs(unit.z - q.z) > 1e-12) {
        throw std::invalid_argument("telemetry attitude is not normalized");
    }
    const auto mode = mode_name(s.mode);
    std::ostringstream out;
    out.imbue(std::locale::classic());
    out << std::setprecision(std::numeric_limits<double>::max_digits10) << std::boolalpha;
    out << "{\"spacecraft_id\":\"" << sample.spacecraft_id
        << "\",\"telemetry_sequence\":" << sample.telemetry_sequence
        << ",\"simulation_time_us\":" << s.simulation_time_us
        << ",\"telemetry_rate_hz\":" << sample.telemetry_rate_hz
        << ",\"battery_energy_wh\":" << e.battery_energy_wh
        << ",\"battery_percent\":" << e.battery_percent << ",\"solar_power_w\":" << e.solar_power_w
        << ",\"load_power_w\":" << e.load_power_w << ",\"supplied_power_w\":" << e.supplied_power_w
        << ",\"battery_power_w\":" << e.battery_power_w
        << ",\"unserved_power_w\":" << e.unserved_power_w
        << ",\"curtailed_power_w\":" << e.curtailed_power_w
        << ",\"bus_voltage_v\":" << e.bus_voltage_v
        << ",\"temperature_c\":" << (s.temperature_valid ? s.temperature_k - 273.15 : 0.0)
        << ",\"altitude_km\":" << s.orbit.altitude_km
        << ",\"latitude_deg\":" << s.orbit.latitude_deg
        << ",\"longitude_deg\":" << s.orbit.longitude_deg << ",\"eclipsed\":" << s.orbit.eclipsed
        << ",\"mode\":\"" << mode << "\",\"position_eci_km\":{\"x\":" << s.orbit.position_eci_km.x
        << ",\"y\":" << s.orbit.position_eci_km.y << ",\"z\":" << s.orbit.position_eci_km.z
        << "},\"attitude\":{\"w\":" << q.w << ",\"x\":" << q.x << ",\"y\":" << q.y
        << ",\"z\":" << q.z << "},\"fault_flags\":[";
    bool first = true;
    const auto flag = [&](const char *name) {
        if (!first) {
            out << ',';
        }
        out << '"' << name << '"';
        first = false;
    };
    if (e.battery_percent < 10) {
        flag("low_battery");
    }
    if (e.unserved_power_w > 1e-9) {
        flag("power_deficit");
    }
    if (s.temperature_k < 253.15 || s.temperature_k > 343.15) {
        flag("temperature_outside_nominal");
    }
    out << "]";
    if (s.fault_metadata) {
        out << ",\"sensor_validity\":{\"temperature\":" << s.temperature_valid
            << "},\"subsystem_status\":{\"solar\":" << s.solar_healthy
            << ",\"thermal\":" << s.thermal_healthy << "}";
    }
    out << "}";
    return out.str();
}

} // namespace aegis::simulation
