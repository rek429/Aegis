#include "aegis/commands/engine.hpp"
#include <algorithm>
#include <stdexcept>

namespace aegis::commands {
using protocol::Json;
using namespace std::chrono_literals;

System::time_point utc_time(const std::string &text) {
    // Called only after the common strict UTC/schema validator.
    using namespace std::chrono;
    const auto day =
        sys_days{year{std::stoi(text.substr(0, 4))} /
                 month{static_cast<unsigned>(std::stoul(text.substr(5, 2)))} /
                 std::chrono::day{static_cast<unsigned>(std::stoul(text.substr(8, 2)))}};
    std::string fraction;
    if (text.size() > 20) {
        fraction = text.substr(20, text.size() - 21);
    }
    fraction.resize(6, '0');
    return day + hours{std::stoi(text.substr(11, 2))} + minutes{std::stoi(text.substr(14, 2))} +
           seconds{std::stoi(text.substr(17, 2))} + microseconds{std::stoll(fraction)};
}

Engine::Engine(const protocol::Protocol &protocol, std::string identity, std::string boot,
               std::size_t capacity)
    : protocol_(protocol), identity_(std::move(identity)), boot_(std::move(boot)),
      capacity_(capacity) {
    if (capacity == 0 || capacity > 4096)
        throw std::invalid_argument("invalid_command_capacity");
}

Json Engine::ack(const std::string &id, std::string_view status, Json reason, Json result) const {
    return {{"command_id", id},
            {"spacecraft_boot_id", boot_},
            {"status", status},
            {"reason_code", std::move(reason)},
            {"result", std::move(result)}};
}

Json Engine::submit(const Json &message, System::time_point now, Steady::time_point monotonic) {
    static_cast<void>(protocol_.encode(message));
    if (message.at("message_type") != "command" || message.at("spacecraft_id") != identity_)
        throw protocol::Error("invalid_command_identity");
    const auto &payload = message.at("payload");
    const auto id = payload.at("command_id").get<std::string>();
    std::lock_guard lock(mutex_);
    for (auto it = records_.begin(); it != records_.end();) {
        if (it->second.retain_until <= monotonic && it->second.ack.at("status") != "accepted")
            it = records_.erase(it);
        else
            ++it;
    }
    if (const auto it = records_.find(id); it != records_.end()) {
        return it->second.payload == payload ? it->second.ack
                                             : ack(id, "rejected", "invalid_arguments");
    }
    if (payload.at("target_boot_id") != boot_)
        return ack(id, "rejected", "wrong_boot");
    const auto expires = utc_time(payload.at("expires_at").get<std::string>());
    const auto created =
        utc_time(payload.value("created_at", message.at("sent_at").get<std::string>()));
    if (expires <= now)
        return ack(id, "rejected", "expired");
    if (expires <= created || expires - created > 60s || created > now + 2s)
        return ack(id, "rejected", "invalid_arguments");
    if (records_.size() >= capacity_ || pending_.size() >= 32 || results_.size() >= 64)
        return ack(id, "rejected", "busy");
    auto accepted = ack(id, "accepted");
    const auto remaining = std::min(expires - now, System::duration(60s));
    records_.emplace(id, Record{payload, accepted, expires, monotonic + remaining,
                                monotonic + remaining + 600s});
    pending_.push_back(id);
    return accepted;
}

void Engine::step(simulation::Spacecraft &craft, std::uint64_t dropped, std::size_t queue_depth,
                  System::time_point now, Steady::time_point monotonic) {
    std::lock_guard lock(mutex_);
    if (dropped > observed_drops_)
        overflow_latched_ = true;
    observed_drops_ = dropped;
    while (!pending_.empty() && results_.size() < 64) {
        const auto id = pending_.front();
        pending_.pop_front();
        auto &record = records_.at(id);
        if (now >= record.expires || monotonic >= record.deadline) {
            record.ack = ack(id, "rejected", "expired");
        } else {
            const auto name = record.payload.at("name").get<std::string>();
            const auto &arguments = record.payload.at("arguments");
            try {
                Json result;
                if (name == "set_mode") {
                    craft.set_mode(simulation::parse_mode(arguments.at("mode").get<std::string>()));
                    result = {{"mode", simulation::mode_name(craft.state().mode)}};
                } else if (name == "set_telemetry_rate") {
                    craft.set_telemetry_rate(arguments.at("hz").get<std::uint32_t>());
                    result = {{"telemetry_rate_hz", craft.config().telemetry_hz}};
                } else if (name == "clear_fault") {
                    if (arguments.at("fault_id") != "telemetry_overflow") {
                        record.ack = ack(id, "rejected", "unsupported");
                        results_.push_back(record.ack);
                        continue;
                    }
                    overflow_latched_ = false;
                    result = {{"fault_id", "telemetry_overflow"}, {"fault_active", false}};
                } else if (name == "request_status") {
                    result = {{"mode", simulation::mode_name(craft.state().mode)},
                              {"telemetry_rate_hz", craft.config().telemetry_hz},
                              {"battery_percent", craft.state().electrical.battery_percent},
                              {"temperature_c", craft.state().temperature_k - 273.15}};
                } else if (name == "request_diagnostics") {
                    result = {{"queue_depth", queue_depth},
                              {"telemetry_drops", dropped},
                              {"pending_commands", pending_.size()},
                              {"telemetry_overflow_latched", overflow_latched_},
                              {"supported_faults", Json::array({"telemetry_overflow"})}};
                } else {
                    record.ack = ack(id, "rejected", "unsupported");
                    results_.push_back(record.ack);
                    continue;
                }
                ++applied_;
                result["simulation_time_us"] = craft.state().simulation_time_us;
                result["applied_at_simulation_time_us"] = craft.state().simulation_time_us;
                result["physics_step_us"] = craft.config().step_us;
                result["applied_commands"] = applied_;
                record.ack = ack(id, "applied", nullptr, std::move(result));
            } catch (const std::invalid_argument &) {
                record.ack = ack(id, "rejected", "invalid_arguments");
            }
        }
        results_.push_back(record.ack);
    }
}

std::vector<Json> Engine::take_results() {
    std::lock_guard lock(mutex_);
    std::vector<Json> result;
    while (!results_.empty()) {
        result.push_back(std::move(results_.front()));
        results_.pop_front();
    }
    return result;
}
} // namespace aegis::commands
