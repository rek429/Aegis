#pragma once

#include "aegis/protocol/protocol.hpp"
#include "aegis/simulation/config.hpp"
#include "aegis/simulation/faults.hpp"

#include <chrono>
#include <functional>
#include <span>
#include <string>

namespace aegis::networking {
using Deadline = std::chrono::steady_clock::time_point;
using Cancelled = std::function<bool()>;
void write_all(int fd, std::span<const std::uint8_t> bytes, Deadline deadline,
               const Cancelled &cancelled);
[[nodiscard]] std::string read_frame(int fd, Deadline deadline, const Cancelled &cancelled);

struct Options {
    simulation::Config simulation;
    simulation::FaultPlan faults;
    std::string host{"127.0.0.1"};
    unsigned short port{9100};
    std::size_t queue_capacity{256};
    std::uint64_t samples{}; // Zero: continue until stopped or a model limit is reached.
    std::filesystem::path schema_dir{"protocols/schemas"};
    std::string token;
    bool enable_commands{false};
};

int stream(const Options &options);
int run_stream_cli(int argc, char *argv[]);
} // namespace aegis::networking
