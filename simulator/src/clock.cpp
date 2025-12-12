#include "aegis/simulation/clock.hpp"

#include <limits>
#include <stdexcept>

namespace aegis::simulation {

Clock::Clock(std::int64_t step_us) : step_us_(step_us) {
    if (step_us <= 0) {
        throw std::invalid_argument("step_us must be positive");
    }
}

void Clock::advance(std::int64_t steps) {
    if (steps < 0) {
        throw std::invalid_argument("steps must be nonnegative");
    }
    // Check before multiplication/addition, preserving state on failure.
    if (steps > (std::numeric_limits<std::int64_t>::max() - elapsed_us_) / step_us_) {
        throw std::overflow_error("simulation time overflow");
    }
    elapsed_us_ += steps * step_us_;
}

void Clock::reset() noexcept { elapsed_us_ = 0; }
std::int64_t Clock::elapsed_us() const noexcept { return elapsed_us_; }
std::int64_t Clock::step_us() const noexcept { return step_us_; }

} // namespace aegis::simulation
