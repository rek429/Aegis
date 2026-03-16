#include "aegis/simulation/telemetry.hpp"

#include <charconv>
#include <cstdint>
#include <fstream>
#include <iostream>
#include <map>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>

namespace aegis::simulation {
namespace {
template <typename T> T integer(std::string_view text) {
    T value{};
    const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), value);
    if (error != std::errc{} || end != text.data() + text.size()) {
        throw std::invalid_argument("invalid integer option");
    }
    return value;
}
} // namespace

int run_spacecraft_cli(int argc, char *argv[]) {
    if (argc == 2 && std::string_view(argv[1]) == "--help") {
        std::cout
            << "Usage: aegis-simulator --simulate [--config FILE] [--faults FILE] [--steps N]\n"
               "       [--step-us N] [--telemetry-hz N] [--seed N] [--mode MODE]\n"
               "Runs fixed-step physics as fast as possible; emits JSONL telemetry.\n"
               "Steps: 1..100000. File configuration loads before CLI overrides.\n"
               "No wall-clock pacing, TCP, database, or commands in this mode.\n";
        return 0;
    }
    const std::map<std::string_view, bool> supported{
        {"--faults", true},       {"--config", true}, {"--steps", true}, {"--step-us", true},
        {"--telemetry-hz", true}, {"--seed", true},   {"--mode", true}};
    std::map<std::string_view, std::string_view> options;
    for (int i = 1; i < argc; i += 2) {
        const std::string_view option(argv[i]);
        if (i + 1 >= argc || !supported.contains(option) ||
            !options.emplace(option, argv[i + 1]).second) {
            throw std::invalid_argument("missing value, unknown option, or duplicate option");
        }
    }
    Config config;
    if (const auto file = options.find("--config"); file != options.end()) {
        std::ifstream input{std::string(file->second)};
        if (!input.is_open()) {
            throw std::invalid_argument("cannot open simulation configuration");
        }
        config = read_config(input);
    }
    std::int64_t steps = 6000;
    for (const auto &[option, value] : options) {
        if (option == "--steps") {
            steps = integer<std::int64_t>(value);
        } else if (option == "--step-us") {
            config.step_us = integer<std::int64_t>(value);
        } else if (option == "--telemetry-hz") {
            config.telemetry_hz = integer<std::uint32_t>(value);
        } else if (option == "--seed") {
            config.seed = integer<std::uint32_t>(value);
        } else if (option == "--mode") {
            config.initial_mode = parse_mode(value);
        }
    }
    if (steps <= 0 || steps > 100'000) {
        throw std::invalid_argument("simulation steps must be 1..100000");
    }
    config.validate();
    if (steps * config.step_us < 1'000'000 / config.telemetry_hz) {
        throw std::invalid_argument("run must reach at least one telemetry reporting boundary");
    }
    FaultPlan faults;
    if (options.contains("--faults")) {
        std::ifstream input{std::string(options.at("--faults"))};
        if (!input)
            throw std::invalid_argument("cannot open fault schedule");
        faults = read_fault_plan(input);
    }
    Spacecraft craft(config, std::move(faults));
    for (std::int64_t i = 0; i < steps; ++i) {
        if (const auto sample = craft.advance()) {
            std::cout << telemetry_json(*sample) << '\n';
        }
    }
    if (!std::cout) {
        throw std::runtime_error("could not write telemetry output");
    }
    return 0;
}

} // namespace aegis::simulation
