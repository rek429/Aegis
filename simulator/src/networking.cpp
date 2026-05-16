#include "aegis/commands/engine.hpp"
#include "aegis/networking/client.hpp"
#include "aegis/networking/pacing_clock.hpp"
#include "aegis/simulation/spacecraft.hpp"
#include "aegis/simulation/telemetry.hpp"

#include <algorithm>
#include <arpa/inet.h>
#include <atomic>
#include <cerrno>
#include <csignal>
#include <deque>
#include <fcntl.h>
#include <iostream>
#include <memory>
#include <mutex>
#include <netinet/in.h>
#include <poll.h>
#include <random>
#include <sys/socket.h>
#include <thread>
#include <unistd.h>

namespace aegis::networking {
namespace {
using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
using protocol::Error;
using protocol::Json;
std::atomic_bool interrupted{false};
static_assert(std::atomic_bool::is_always_lock_free);

class Socket {
  public:
    explicit Socket(int fd) : fd_(fd) {}
    ~Socket() {
        if (fd_ >= 0) {
            ::close(fd_);
        }
    }
    Socket(const Socket &) = delete;
    Socket &operator=(const Socket &) = delete;
    [[nodiscard]] int fd() const { return fd_; }

  private:
    int fd_;
};

void ready(int fd, short events, Deadline deadline, const Cancelled &cancelled) {
    while (true) {
        if (cancelled()) {
            throw Error("cancelled");
        }
        const auto remaining =
            std::chrono::duration_cast<std::chrono::milliseconds>(deadline - Clock::now());
        if (remaining <= 0ms) {
            throw Error("io_timeout");
        }
        pollfd descriptor{fd, events, 0};
        const int wait = static_cast<int>(std::min(remaining, 100ms).count());
        const auto result = ::poll(&descriptor, 1, wait);
        if (result < 0 && errno == EINTR) {
            continue;
        }
        if (result < 0) {
            throw Error("poll_failed");
        }
        if (result > 0) {
            return;
        } // recv/send/SO_ERROR resolves HUP/ERR without spinning.
    }
}

std::vector<std::uint8_t> read_exact(int fd, std::size_t size, Deadline deadline,
                                     const Cancelled &cancelled) {
    std::vector<std::uint8_t> bytes(size);
    std::size_t offset = 0;
    while (offset < size) {
        ready(fd, POLLIN, deadline, cancelled);
        const auto count = ::recv(fd, bytes.data() + offset, size - offset, 0);
        if (count < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) {
            continue;
        }
        if (count <= 0) {
            throw Error("connection_closed");
        }
        offset += static_cast<std::size_t>(count);
    }
    return bytes;
}

int connect_fd(const Options &options, Deadline deadline, const Cancelled &cancelled) {
    sockaddr_storage address{};
    socklen_t length{};
    int family{};
    auto *v4 = reinterpret_cast<sockaddr_in *>(&address);
    auto *v6 = reinterpret_cast<sockaddr_in6 *>(&address);
    if (::inet_pton(AF_INET, options.host.c_str(), &v4->sin_addr) == 1 &&
        (ntohl(v4->sin_addr.s_addr) >> 24U) == 127U) {
        family = AF_INET;
        v4->sin_family = AF_INET;
        v4->sin_port = htons(options.port);
        length = sizeof(sockaddr_in);
    } else if (::inet_pton(AF_INET6, options.host.c_str(), &v6->sin6_addr) == 1 &&
               IN6_IS_ADDR_LOOPBACK(&v6->sin6_addr)) {
        family = AF_INET6;
        v6->sin6_family = AF_INET6;
        v6->sin6_port = htons(options.port);
        length = sizeof(sockaddr_in6);
    } else {
        throw Error("client_requires_numeric_loopback");
    }
    const int fd = ::socket(family, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        throw Error("socket_failed");
    }
    try {
        const int buffer = 32'768;
        if (::setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &buffer, sizeof(buffer)) < 0 ||
            ::setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &buffer, sizeof(buffer)) < 0) {
            throw Error("socket_buffer_failed");
        }
        if (::connect(fd, reinterpret_cast<sockaddr *>(&address), length) < 0 &&
            errno != EINPROGRESS) {
            throw Error("connect_failed");
        }
        ready(fd, POLLOUT, deadline, cancelled);
        int error{};
        socklen_t size = sizeof(error);
        if (::getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &size) < 0 || error != 0) {
            throw Error("connect_failed");
        }
        return fd;
    } catch (...) {
        ::close(fd);
        throw;
    }
}

struct Queue {
    std::mutex mutex;
    std::deque<simulation::Telemetry> data;
    std::atomic<std::uint64_t> generated{};
    std::atomic<std::uint64_t> dropped{};
    std::atomic<std::uint64_t> generation_suppressed{};
    std::uint64_t queue_high_water{};
    std::uint64_t late_samples_over_10ms{};
    std::int64_t max_sample_lateness_us{};
    std::int64_t generation_elapsed_us{};
    std::atomic_bool done{false};
    std::atomic_bool failed{false};
    std::exception_ptr error;
    Deadline finished{};
};

void diagnostic(const Json &value) { std::cerr << value.dump() << '\n'; }
} // namespace

void write_all(int fd, std::span<const std::uint8_t> bytes, Deadline deadline,
               const Cancelled &cancelled) {
    std::size_t offset = 0;
    while (offset < bytes.size()) {
        ready(fd, POLLOUT, deadline, cancelled);
        const auto count = ::send(fd, bytes.data() + offset, bytes.size() - offset, MSG_NOSIGNAL);
        if (count < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) {
            continue;
        }
        if (count <= 0) {
            throw Error("connection_closed");
        }
        offset += static_cast<std::size_t>(count);
    }
}

std::string read_frame(int fd, Deadline deadline, const Cancelled &cancelled) {
    const auto header = read_exact(fd, 4, deadline, cancelled);
    std::uint32_t size = 0;
    for (const auto byte : header) {
        size = (size << 8U) | byte;
    }
    if (size == 0 || size > protocol::max_payload) {
        throw Error("invalid_length");
    }
    const auto bytes = read_exact(fd, size, deadline, cancelled);
    return {bytes.begin(), bytes.end()};
}

int stream(const Options &options) {
    options.simulation.validate();
    if (options.port < 1024 || options.queue_capacity == 0 || options.queue_capacity > 256 ||
        options.samples > 1'000'000) {
        throw Error("invalid_stream_options");
    }
    // Reject invalid destinations and credentials before starting physics or retries.
    in_addr a4{};
    in6_addr a6{};
    const bool local =
        (::inet_pton(AF_INET, options.host.c_str(), &a4) == 1 &&
         (ntohl(a4.s_addr) >> 24U) == 127U) ||
        (::inet_pton(AF_INET6, options.host.c_str(), &a6) == 1 && IN6_IS_ADDR_LOOPBACK(&a6));
    if (!local) {
        throw Error("client_requires_numeric_loopback");
    }
    const protocol::Protocol protocol(options.schema_dir);
    const auto boot = protocol::boot_uuid();
    auto capabilities = Json::array({"telemetry-v1", "heartbeat-v1"});
    if (options.enable_commands)
        capabilities.push_back("commands-v1");
    const auto hello_payload = Json{{"token", options.token}, {"capabilities", capabilities}};
    static_cast<void>(protocol.envelope("hello", options.simulation.spacecraft_id, "spacecraft",
                                        boot, 1, hello_payload));
    simulation::Spacecraft craft(options.simulation, options.faults);
    std::atomic<std::int64_t> simulation_time_us{0};
    interrupted.store(false);
    const auto old_int = std::signal(SIGINT, [](int) { interrupted.store(true); });
    const auto old_term = std::signal(SIGTERM, [](int) { interrupted.store(true); });
    struct SignalRestore {
        decltype(old_int) first;
        decltype(old_term) second;
        ~SignalRestore() {
            std::signal(SIGINT, first);
            std::signal(SIGTERM, second);
        }
    } restore{old_int, old_term};
    Queue queue;
    const auto command_engine =
        options.enable_commands
            ? std::make_unique<commands::Engine>(protocol, options.simulation.spacecraft_id, boot)
            : nullptr;
    std::jthread producer([&](std::stop_token stop) {
        try {
            const auto beginning = PacingClock::now();
            while (!stop.stop_requested() && !interrupted.load()) {
                const auto next =
                    beginning + std::chrono::microseconds(craft.state().simulation_time_us +
                                                          options.simulation.step_us);
                // Never hold the queue lock while pacing or calculating physics.
                while (PacingClock::now() < next && !stop.stop_requested() && !interrupted.load()) {
                    std::this_thread::sleep_for(
                        std::min(next - PacingClock::now(), PacingClock::duration(10ms)));
                }
                if (stop.stop_requested() || interrupted.load()) {
                    break;
                }
                if (command_engine) {
                    std::size_t depth{};
                    {
                        std::lock_guard lock(queue.mutex);
                        depth = queue.data.size();
                    }
                    command_engine->step(craft, queue.dropped.load(), depth);
                }
                auto sample = craft.advance();
                simulation_time_us.store(craft.state().simulation_time_us);
                const bool report_due =
                    craft.state().simulation_time_us % (1'000'000 / craft.config().telemetry_hz) ==
                    0;
                if (report_due && !sample) {
                    ++queue.generated;
                    ++queue.generation_suppressed;
                }
                if (sample) {
                    std::lock_guard lock(queue.mutex);
                    const auto lateness = std::chrono::duration_cast<std::chrono::microseconds>(
                                              PacingClock::now() - next)
                                              .count();
                    queue.max_sample_lateness_us = std::max(queue.max_sample_lateness_us, lateness);
                    if (lateness > 10'000) {
                        ++queue.late_samples_over_10ms;
                    }
                    queue.generated.store(sample->telemetry_sequence);
                    if (queue.data.size() == options.queue_capacity) {
                        queue.data.pop_front();
                        ++queue.dropped;
                    }
                    queue.data.push_back(std::move(*sample));
                    queue.queue_high_water = std::max(
                        queue.queue_high_water, static_cast<std::uint64_t>(queue.data.size()));
                }
                if (options.samples != 0 && queue.generated.load() >= options.samples) {
                    break;
                }
            }
            queue.generation_elapsed_us = std::chrono::duration_cast<std::chrono::microseconds>(
                                              PacingClock::now() - beginning)
                                              .count();
        } catch (...) {
            std::lock_guard lock(queue.mutex);
            queue.error = std::current_exception();
            queue.failed.store(true);
        }
        {
            std::lock_guard lock(queue.mutex);
            queue.finished = Clock::now();
        }
        queue.done.store(true);
    });
    const auto cancelled = [&] {
        if (interrupted.load() || queue.failed.load()) {
            return true;
        }
        if (queue.done.load()) {
            std::lock_guard lock(queue.mutex);
            return Clock::now() > queue.finished + 10s;
        }
        return false;
    };
    std::uint64_t wire_sequence = 0;
    std::uint64_t sent = 0;
    std::uint64_t reconnects = 0;
    std::uint64_t heartbeats = 0;
    std::mt19937 jitter(std::random_device{}()); // Transport jitter never enters physics state.
    int backoff_ms = 250;
    bool completed = false;
    std::deque<std::pair<std::int64_t, Json>> delayed_acks;
    const auto fault_active = [&](simulation::FaultKind kind) {
        return options.faults.active(kind, simulation_time_us.load());
    };
    while (!cancelled()) {
        try {
            if (fault_active(simulation::FaultKind::communication_loss)) {
                std::this_thread::sleep_for(10ms);
                continue;
            }
            Socket socket(connect_fd(options, Clock::now() + 5s, cancelled));
            const auto send = [&](std::string_view type, Json payload) {
                if (wire_sequence == protocol::max_integer) {
                    throw Error("sequence_exhausted");
                }
                const auto message =
                    protocol.envelope(type, options.simulation.spacecraft_id, "spacecraft", boot,
                                      ++wire_sequence, std::move(payload));
                const auto bytes = protocol::frame(protocol.encode(message));
                write_all(socket.fd(), bytes, Clock::now() + 5s, cancelled);
            };
            const auto send_ack = [&](Json payload) {
                if (fault_active(simulation::FaultKind::ack_loss))
                    return;
                const auto now_us = simulation_time_us.load();
                const double delay = options.faults.value(simulation::FaultKind::ack_delay, now_us);
                if (delay > 0) {
                    if (delayed_acks.size() < 64)
                        delayed_acks.emplace_back(now_us +
                                                      static_cast<std::int64_t>(delay * 1'000'000),
                                                  std::move(payload));
                    return;
                }
                send("command_ack", std::move(payload));
            };
            send("hello", hello_payload);
            const auto ack = protocol.decode(read_frame(socket.fd(), Clock::now() + 5s, cancelled));
            if (ack.at("message_type") != "hello_ack" || ack.at("source") != "ground" ||
                ack.at("spacecraft_id") != options.simulation.spacecraft_id ||
                ack.at("payload").at("spacecraft_boot_id") != boot) {
                throw Error("invalid_handshake");
            }
            const auto ground_boot = ack.at("boot_id");
            const auto &ground_capabilities = ack.at("payload").at("capabilities");
            const bool commands_negotiated =
                options.enable_commands &&
                std::find(ground_capabilities.begin(), ground_capabilities.end(), "commands-v1") !=
                    ground_capabilities.end();
            auto ground_sequence = ack.at("sequence").get<std::uint64_t>();
            auto last_ground = Clock::now();
            auto last_sent = Clock::now();
            const auto connected_at = Clock::now();
            diagnostic({{"event", "connected"}, {"boot_id", boot}});
            while (!cancelled()) {
                if (fault_active(simulation::FaultKind::communication_loss))
                    throw Error("injected_communication_loss");
                while (!delayed_acks.empty() &&
                       delayed_acks.front().first <= simulation_time_us.load()) {
                    auto result = std::move(delayed_acks.front().second);
                    delayed_acks.pop_front();
                    if (commands_negotiated)
                        send("command_ack", std::move(result));
                }
                if (Clock::now() - last_ground >= 5s) {
                    throw Error("peer_stale");
                }
                pollfd incoming{socket.fd(), POLLIN, 0};
                const auto poll_result = ::poll(&incoming, 1, 0);
                if (poll_result < 0 && errno != EINTR) {
                    throw Error("poll_failed");
                }
                if (poll_result > 0) {
                    const auto response =
                        protocol.decode(read_frame(socket.fd(), last_ground + 5s, cancelled));
                    const auto sequence = response.at("sequence").get<std::uint64_t>();
                    if (response.at("source") != "ground" ||
                        response.at("spacecraft_id") != options.simulation.spacecraft_id ||
                        response.at("boot_id") != ground_boot || sequence <= ground_sequence) {
                        throw Error("unexpected_ground_message");
                    }
                    ground_sequence = sequence;
                    last_ground = Clock::now();
                    if (response.at("message_type") == "command" && commands_negotiated) {
                        send_ack(command_engine->submit(response));
                    } else if (response.at("message_type") != "heartbeat") {
                        throw Error("unexpected_ground_message");
                    }
                }
                if (command_engine) {
                    for (auto &result : command_engine->take_results()) {
                        if (commands_negotiated)
                            send_ack(std::move(result));
                    }
                }
                std::optional<simulation::Telemetry> pending;
                {
                    std::lock_guard lock(queue.mutex);
                    if (!queue.data.empty()) {
                        pending = std::move(queue.data.front());
                        queue.data.pop_front();
                    } else if (queue.done.load()) {
                        completed = true;
                        break;
                    }
                }
                if (pending && fault_active(simulation::FaultKind::telemetry_delivery)) {
                    ++queue.dropped;
                    pending.reset();
                }
                if (pending) {
                    auto payload = protocol::strict_json(simulation::telemetry_json(*pending));
                    payload.erase("spacecraft_id");
                    try {
                        send("telemetry", std::move(payload));
                    } catch (...) {
                        ++queue.dropped;
                        throw;
                    }
                    ++sent;
                    last_sent = Clock::now();
                } else {
                    std::this_thread::sleep_for(10ms);
                }
                if (Clock::now() - last_sent >= 1s) {
                    send("heartbeat", {{"last_telemetry_sequence", queue.generated.load()},
                                       {"dropped_telemetry", queue.dropped.load()}});
                    ++heartbeats;
                    last_sent = Clock::now();
                }
                if (Clock::now() - connected_at >= 2s) {
                    backoff_ms = 250;
                }
            }
            if (completed) {
                break;
            }
        } catch (const Error &error) {
            if (cancelled()) {
                break;
            }
            ++reconnects;
            diagnostic({{"event", "reconnecting"}, {"reason", error.what()}, {"boot_id", boot}});
            const int random_part = static_cast<int>(jitter() % 101U);
            const auto until =
                Clock::now() + std::chrono::milliseconds(std::min(2000, backoff_ms + random_part));
            while (!cancelled() && Clock::now() < until) {
                std::this_thread::sleep_for(10ms);
            }
            backoff_ms = std::min(2000, backoff_ms * 2);
        }
    }
    producer.request_stop();
    producer.join();
    if (queue.error) {
        std::rethrow_exception(queue.error);
    }
    diagnostic({{"event", "stream_complete"},
                {"boot_id", boot},
                {"generated", queue.generated.load()},
                {"frames_sent", sent},
                {"dropped_telemetry", queue.dropped.load()},
                {"generation_suppressed", queue.generation_suppressed.load()},
                {"queue_high_water", queue.queue_high_water},
                {"late_samples_over_10ms", queue.late_samples_over_10ms},
                {"max_sample_lateness_us", queue.max_sample_lateness_us},
                {"pacing_clock", "CLOCK_MONOTONIC_RAW"},
                {"generation_elapsed_us", queue.generation_elapsed_us},
                {"reconnects", reconnects},
                {"heartbeats_sent", heartbeats}});
    return completed || interrupted.load() ? 0 : 2;
}
} // namespace aegis::networking
