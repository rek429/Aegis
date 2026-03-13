#pragma once

#include <cstdint>
#include <istream>
#include <string>
#include <vector>

namespace aegis::simulation {
enum class FaultKind {
    battery_drain,
    low_voltage,
    solar_failure,
    overheating,
    thermal_failure,
    sensor_invalid,
    communication_loss,
    ack_delay,
    ack_loss,
    telemetry_generation,
    telemetry_delivery
};
struct Fault {
    FaultKind kind;
    std::int64_t start_us;
    std::int64_t duration_us;
    double magnitude;
};
// Immutable after launch; half-open simulation-time windows, at most 32 entries.
class FaultPlan {
  public:
    explicit FaultPlan(std::vector<Fault> faults = {});
    [[nodiscard]] double value(FaultKind kind, std::int64_t time_us) const noexcept;
    [[nodiscard]] bool active(FaultKind kind, std::int64_t time_us) const noexcept;
    [[nodiscard]] bool empty() const noexcept { return faults_.empty(); }

  private:
    std::vector<Fault> faults_;
};
[[nodiscard]] FaultPlan read_fault_plan(std::istream &input);
} // namespace aegis::simulation
