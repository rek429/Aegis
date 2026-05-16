#include "aegis/networking/client.hpp"
#include "aegis/networking/pacing_clock.hpp"

#include <array>
#include <atomic>
#include <cerrno>
#include <gtest/gtest.h>
#include <sys/socket.h>
#include <thread>
#include <unistd.h>

using namespace aegis::networking;
using namespace std::chrono_literals;

TEST(PacingClock, MatchesUnslewedKernelTime) {
    timespec before{}, after{};
    ASSERT_EQ(::clock_gettime(CLOCK_MONOTONIC_RAW, &before), 0);
    const auto observed = PacingClock::now().time_since_epoch();
    ASSERT_EQ(::clock_gettime(CLOCK_MONOTONIC_RAW, &after), 0);
    const auto lower =
        std::chrono::seconds{before.tv_sec} + std::chrono::nanoseconds{before.tv_nsec};
    const auto upper = std::chrono::seconds{after.tv_sec} + std::chrono::nanoseconds{after.tv_nsec};
    EXPECT_GE(observed, lower);
    EXPECT_LE(observed, upper);
}

TEST(PacingClock, ConsecutiveReadsNeverGoBackwards) {
    const auto before = PacingClock::now();
    EXPECT_GE(PacingClock::now(), before);
}

namespace {
struct Pair {
    std::array<int, 2> descriptors{-1, -1};
    Pair() {
        if (::socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0,
                         descriptors.data()) != 0) {
            throw std::runtime_error("socketpair_failed");
        }
    }
    ~Pair() {
        for (const int fd : descriptors) {
            if (fd >= 0) {
                ::close(fd);
            }
        }
    }
};
} // namespace

TEST(NetworkIO, CompletesPartialWritesWithoutChangingFrameBytes) {
    Pair pair;
    const int small_buffer = 512;
    ASSERT_EQ(::setsockopt(pair.descriptors[0], SOL_SOCKET, SO_SNDBUF, &small_buffer,
                           sizeof(small_buffer)),
              0);
    const auto expected = aegis::protocol::frame(std::string(aegis::protocol::max_payload, 'x'));
    std::vector<std::uint8_t> observed;
    std::atomic_bool failed{false};
    std::jthread reader([&] {
        const auto deadline = std::chrono::steady_clock::now() + 3s;
        std::array<std::uint8_t, 137> buffer{};
        while (observed.size() < expected.size() && std::chrono::steady_clock::now() < deadline) {
            const auto count = ::recv(pair.descriptors[1], buffer.data(), buffer.size(), 0);
            if (count > 0) {
                observed.insert(observed.end(), buffer.begin(), buffer.begin() + count);
            } else if (count == 0 || (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                failed.store(true);
                return;
            }
            std::this_thread::sleep_for(1ms);
        }
    });
    EXPECT_NO_THROW(write_all(pair.descriptors[0], expected, std::chrono::steady_clock::now() + 3s,
                              [] { return false; }));
    reader.join();
    EXPECT_FALSE(failed.load());
    EXPECT_EQ(observed, expected);
}

TEST(NetworkIO, PartialHeaderTimesOutAndClosedPeerDoesNotCrashWriter) {
    Pair pair;
    const std::array<std::uint8_t, 2> partial{0, 0};
    ASSERT_EQ(::send(pair.descriptors[1], partial.data(), partial.size(), MSG_NOSIGNAL), 2);
    EXPECT_THROW(
        static_cast<void>(read_frame(pair.descriptors[0], std::chrono::steady_clock::now() + 20ms,
                                     [] { return false; })),
        aegis::protocol::Error);
    ::close(pair.descriptors[1]);
    pair.descriptors[1] = -1;
    EXPECT_THROW(write_all(pair.descriptors[0], partial, std::chrono::steady_clock::now() + 100ms,
                           [] { return false; }),
                 aegis::protocol::Error);
}

TEST(NetworkIO, RejectsOversizedHeaderBeforeReadingBodyAndHonorsCancellation) {
    Pair pair;
    const std::array<std::uint8_t, 4> oversized{0, 0, 64, 1};
    ASSERT_EQ(::send(pair.descriptors[1], oversized.data(), oversized.size(), MSG_NOSIGNAL), 4);
    EXPECT_THROW(
        static_cast<void>(read_frame(pair.descriptors[0], std::chrono::steady_clock::now() + 1s,
                                     [] { return false; })),
        aegis::protocol::Error);
    EXPECT_THROW(write_all(pair.descriptors[0], oversized, std::chrono::steady_clock::now() + 1s,
                           [] { return true; }),
                 aegis::protocol::Error);
}
