#include "aegis/networking/client.hpp"

#include <charconv>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <string_view>

namespace aegis::networking {
int run_stream_cli(int argc, char *argv[]) {
    if (argc == 2 && std::string_view(argv[1]) == "--help") {
        std::cout << "Usage: aegis-simulator --stream [--host IP] [--port N] [--samples N]\n"
                     "       [--config FILE] [--faults FILE] [--telemetry-hz N] [--seed N] "
                     "[--queue-capacity N]\n"
                     "       [--schemas DIR] [--enable-commands]\n"
                     "Requires AEGIS_SPACECRAFT_TOKEN. Samples 0 (default) runs until stopped.\n"
                     "Physics is wall-paced independently of bounded TCP transmission.\n";
        return 0;
    }
    const std::set<std::string_view> known{"--host",           "--port",         "--samples",
                                           "--config",         "--telemetry-hz", "--seed",
                                           "--queue-capacity", "--schemas",      "--faults"};
    std::map<std::string_view, std::string_view> arguments;
    bool commands = false;
    for (int index = 1; index < argc;) {
        if (std::string_view(argv[index]) == "--enable-commands") {
            if (commands)
                throw protocol::Error("invalid_stream_arguments");
            commands = true;
            ++index;
            continue;
        }
        if (index + 1 >= argc || !known.contains(argv[index]) ||
            !arguments.emplace(argv[index], argv[index + 1]).second) {
            throw protocol::Error("invalid_stream_arguments");
        }
        index += 2;
    }
    Options options;
    options.enable_commands = commands;
    const char *token = std::getenv("AEGIS_SPACECRAFT_TOKEN");
    if (token == nullptr) {
        throw protocol::Error("AEGIS_SPACECRAFT_TOKEN_required");
    }
    options.token = token;
    if (arguments.contains("--config")) {
        std::ifstream file{std::string(arguments.at("--config"))};
        if (!file) {
            throw protocol::Error("invalid_simulation_config");
        }
        options.simulation = simulation::read_config(file);
    }
    for (const auto &[key, value] : arguments) {
        if (key == "--faults") {
            std::ifstream input{std::string(value)};
            if (!input)
                throw protocol::Error("invalid_fault_schedule");
            options.faults = simulation::read_fault_plan(input);
            continue;
        }
        if (key == "--config") {
            continue;
        }
        if (key == "--host") {
            options.host = value;
            continue;
        }
        if (key == "--schemas") {
            options.schema_dir = value;
            continue;
        }
        std::uint64_t number{};
        const auto [end, error] =
            std::from_chars(value.data(), value.data() + value.size(), number);
        if (error != std::errc{} || end != value.data() + value.size() ||
            number > 4'294'967'295ULL) {
            throw protocol::Error("invalid_stream_number");
        }
        if (key == "--port") {
            if (number < 1024 || number > 65535) {
                throw protocol::Error("invalid_port");
            }
            options.port = static_cast<unsigned short>(number);
        } else if (key == "--samples") {
            options.samples = number;
        } else if (key == "--telemetry-hz") {
            options.simulation.telemetry_hz = static_cast<std::uint32_t>(number);
        } else if (key == "--seed") {
            options.simulation.seed = static_cast<std::uint32_t>(number);
        } else if (key == "--queue-capacity") {
            options.queue_capacity = static_cast<std::size_t>(number);
        }
    }
    return stream(options);
}
} // namespace aegis::networking
