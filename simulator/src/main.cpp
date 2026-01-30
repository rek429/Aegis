#include "aegis/networking/client.hpp"
#include "aegis/simulation/clock.hpp"
#include "aegis/simulation/telemetry.hpp"

#include <charconv>
#include <cstdint>
#include <exception>
#include <iostream>
#include <stdexcept>
#include <string_view>
#include <system_error>

namespace {
std::int64_t parse_positive(std::string_view text) {
    std::int64_t value{};
    const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), value);
    if (error != std::errc{} || end != text.data() + text.size() || value <= 0) {
        throw std::invalid_argument("expected a positive decimal integer");
    }
    return value;
}

void usage() {
    std::cout << "Usage: aegis-simulator [--steps N] [--step-us N]\n"
                 "Advances a deterministic clock; emits one JSON diagnostic per step.\n"
                 "Steps: 1..10000. Diagnostic clock only; no physics in this mode.\n";
    std::cout << "For the spacecraft models: aegis-simulator --simulate --help\n";
    std::cout << "For the TCP sender: aegis-simulator --stream --help\n";
}
} // namespace

int main(int argc, char *argv[]) {
    try {
        if (argc > 1 && std::string_view(argv[1]) == "--stream") {
            return aegis::networking::run_stream_cli(argc - 1, argv + 1);
        }
        if (argc > 1 && std::string_view(argv[1]) == "--simulate") {
            return aegis::simulation::run_spacecraft_cli(argc - 1, argv + 1);
        }
        std::int64_t steps = 5;
        std::int64_t step_us = 1'000'000;
        bool seen_steps = false;
        bool seen_step_us = false;
        if (argc == 2 && std::string_view(argv[1]) == "--help") {
            usage();
            return 0;
        }
        for (int i = 1; i < argc; i += 2) {
            const std::string_view option(argv[i]);
            if (i + 1 >= argc) {
                throw std::invalid_argument("missing option value");
            }
            const auto value = parse_positive(argv[i + 1]);
            if (option == "--steps" && !seen_steps) {
                steps = value;
                seen_steps = true;
            } else if (option == "--step-us" && !seen_step_us) {
                step_us = value;
                seen_step_us = true;
            } else {
                throw std::invalid_argument("unknown or repeated option");
            }
        }
        if (steps > 10'000) {
            throw std::invalid_argument("steps must not exceed 10000");
        }
        // Validate the entire run before producing partial diagnostic output.
        aegis::simulation::Clock clock(step_us);
        clock.advance(steps);
        clock.reset();
        for (std::int64_t tick = 1; tick <= steps; ++tick) {
            clock.advance();
            std::cout << "{\"tick\":" << tick << ",\"simulation_time_us\":" << clock.elapsed_us()
                      << "}\n";
        }
        return 0;
    } catch (const std::exception &error) {
        std::cerr << "aegis-simulator: " << error.what() << '\n';
        return 2;
    }
}
