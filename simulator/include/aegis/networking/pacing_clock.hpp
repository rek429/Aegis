#pragma once

#include <chrono>
#include <stdexcept>
#include <time.h>

namespace aegis::networking {
// Live pacing must not inherit NTP frequency slews. Physics still uses fixed steps.
struct PacingClock {
    using duration = std::chrono::nanoseconds;
    using rep = duration::rep;
    using period = duration::period;
    using time_point = std::chrono::time_point<PacingClock>;
    static constexpr bool is_steady = true;

    [[nodiscard]] static time_point now() {
        timespec value{};
        if (::clock_gettime(CLOCK_MONOTONIC_RAW, &value) != 0) {
            throw std::runtime_error("raw_pacing_clock_unavailable");
        }
        return time_point{std::chrono::seconds{value.tv_sec} + duration{value.tv_nsec}};
    }
};
} // namespace aegis::networking
