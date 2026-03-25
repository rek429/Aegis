#include "aegis/simulation/faults.hpp"

#include <array>
#include <cmath>
#include <map>
#include <sstream>
#include <stdexcept>
#include <utility>

namespace aegis::simulation {
FaultPlan::FaultPlan(std::vector<Fault> faults) : faults_(std::move(faults)) {
    if (faults_.size() > 32)
        throw std::invalid_argument("fault plan exceeds 32 windows");
    for (const auto &f : faults_) {
        if (f.start_us < 0 || f.start_us > 31'536'000'000'000LL || f.duration_us <= 0 ||
            f.duration_us > 31'536'000'000'000LL - f.start_us || !std::isfinite(f.magnitude) ||
            f.magnitude <= 0 || f.magnitude > 1000 ||
            (f.kind == FaultKind::ack_delay && f.magnitude > 10))
            throw std::invalid_argument("invalid fault window or magnitude");
    }
    for (std::size_t i = 0; i < faults_.size(); ++i)
        for (std::size_t j = i + 1; j < faults_.size(); ++j) {
            const auto &a = faults_[i];
            const auto &b = faults_[j];
            if (a.kind == b.kind && a.start_us < b.start_us + b.duration_us &&
                b.start_us < a.start_us + a.duration_us)
                throw std::invalid_argument("overlapping same-kind fault windows");
        }
}
double FaultPlan::value(FaultKind kind, std::int64_t time_us) const noexcept {
    for (const auto &f : faults_)
        if (f.kind == kind && time_us >= f.start_us && time_us - f.start_us < f.duration_us)
            return f.magnitude;
    return 0;
}
bool FaultPlan::active(FaultKind kind, std::int64_t time_us) const noexcept {
    return value(kind, time_us) > 0;
}
FaultPlan read_fault_plan(std::istream &input) {
    const std::map<std::string, FaultKind> kinds{
        {"battery_drain", FaultKind::battery_drain},
        {"low_voltage", FaultKind::low_voltage},
        {"solar_failure", FaultKind::solar_failure},
        {"overheating", FaultKind::overheating},
        {"thermal_failure", FaultKind::thermal_failure},
        {"sensor_invalid", FaultKind::sensor_invalid},
        {"communication_loss", FaultKind::communication_loss},
        {"ack_delay", FaultKind::ack_delay},
        {"ack_loss", FaultKind::ack_loss},
        {"telemetry_generation", FaultKind::telemetry_generation},
        {"telemetry_delivery", FaultKind::telemetry_delivery}};
    std::vector<Fault> faults;
    std::array<char, 258> buffer{};
    std::size_t lines = 0;
    while (input.getline(buffer.data(), static_cast<std::streamsize>(buffer.size()))) {
        auto length = static_cast<std::size_t>(input.gcount());
        if (!input.eof() && length > 0)
            --length; // Exclude the consumed newline.
        const std::string line(buffer.data(), length);
        if (line.find('\0') != std::string::npos)
            throw std::invalid_argument("NUL in fault schedule");
        if (++lines > 128 || line.size() > 256)
            throw std::invalid_argument("fault file too large");
        if (line.empty() || line[0] == '#')
            continue;
        std::istringstream row(line);
        std::string kind, extra;
        Fault f{};
        if (!(row >> kind >> f.start_us >> f.duration_us >> f.magnitude) || (row >> extra) ||
            !kinds.contains(kind))
            throw std::invalid_argument("invalid fault row");
        f.kind = kinds.at(kind);
        faults.push_back(f);
        if (faults.size() > 32)
            throw std::invalid_argument("too many faults");
    }
    if (input.bad() || (!input.eof() && input.fail()))
        throw std::invalid_argument("fault file read failed or line too large");
    return FaultPlan(std::move(faults));
}
} // namespace aegis::simulation
