#pragma once

#include <cstdint>

namespace aegis::simulation {

// Integer microseconds describe simulation time, independent of wall-clock speed.
class Clock {
  public:
    explicit Clock(std::int64_t step_us);
    void advance(std::int64_t steps = 1);
    void reset() noexcept;
    [[nodiscard]] std::int64_t elapsed_us() const noexcept;
    [[nodiscard]] std::int64_t step_us() const noexcept;

  private:
    std::int64_t step_us_;
    std::int64_t elapsed_us_{0};
};

} // namespace aegis::simulation
