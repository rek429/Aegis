#pragma once

#include "aegis/protocol/protocol.hpp"
#include "aegis/simulation/spacecraft.hpp"
#include <chrono>
#include <deque>
#include <map>
#include <mutex>

namespace aegis::commands {
using System = std::chrono::system_clock;
using Steady = std::chrono::steady_clock;
[[nodiscard]] System::time_point utc_time(const std::string &text);

// Network owner submits validated requests; only the physics owner applies them.
class Engine {
  public:
    Engine(const protocol::Protocol &protocol, std::string identity, std::string boot,
           std::size_t capacity = 4096);
    [[nodiscard]] protocol::Json submit(const protocol::Json &message,
                                        System::time_point now = System::now(),
                                        Steady::time_point monotonic = Steady::now());
    void step(simulation::Spacecraft &craft, std::uint64_t dropped, std::size_t queue_depth,
              System::time_point now = System::now(), Steady::time_point monotonic = Steady::now());
    [[nodiscard]] std::vector<protocol::Json> take_results();

  private:
    struct Record {
        protocol::Json payload;
        protocol::Json ack;
        System::time_point expires;
        Steady::time_point deadline;
        Steady::time_point retain_until;
    };
    const protocol::Protocol &protocol_;
    std::string identity_, boot_;
    std::size_t capacity_;
    std::mutex mutex_;
    std::map<std::string, Record> records_;
    std::deque<std::string> pending_;
    std::deque<protocol::Json> results_;
    std::uint64_t applied_{};
    std::uint64_t observed_drops_{};
    bool overflow_latched_{};
    [[nodiscard]] protocol::Json ack(const std::string &id, std::string_view status,
                                     protocol::Json reason = nullptr,
                                     protocol::Json result = nullptr) const;
};
} // namespace aegis::commands
