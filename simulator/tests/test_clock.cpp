#include "aegis/simulation/clock.hpp"

#include <gtest/gtest.h>
#include <limits>
#include <stdexcept>

using aegis::simulation::Clock;

TEST(Clock, StartsAtZeroWithConfiguredStep) {
    const Clock clock(10);
    EXPECT_EQ(clock.elapsed_us(), 0);
    EXPECT_EQ(clock.step_us(), 10);
}

TEST(Clock, RejectsNonpositiveStep) {
    EXPECT_THROW(Clock(0), std::invalid_argument);
    EXPECT_THROW(Clock(-1), std::invalid_argument);
}

TEST(Clock, RepeatedStepsEqualBatchAdvance) {
    Clock repeated(100'000);
    Clock batched(100'000);
    for (int i = 0; i < 600; ++i) {
        repeated.advance();
    }
    batched.advance(600);
    EXPECT_EQ(repeated.elapsed_us(), 60'000'000);
    EXPECT_EQ(repeated.elapsed_us(), batched.elapsed_us());
}

TEST(Clock, ZeroAdvancePreservesState) {
    Clock clock(1);
    clock.advance(12);
    clock.advance(0);
    EXPECT_EQ(clock.elapsed_us(), 12);
}

TEST(Clock, NegativeAdvancePreservesState) {
    Clock clock(1);
    clock.advance(12);
    EXPECT_THROW(clock.advance(-1), std::invalid_argument);
    EXPECT_EQ(clock.elapsed_us(), 12);
}

TEST(Clock, RejectsMultiplicationOverflowBeforeMutation) {
    Clock clock(std::numeric_limits<std::int64_t>::max());
    EXPECT_THROW(clock.advance(2), std::overflow_error);
    EXPECT_EQ(clock.elapsed_us(), 0);
}

TEST(Clock, AcceptsExactMaximumAndRejectsNextStep) {
    Clock clock(1);
    clock.advance(std::numeric_limits<std::int64_t>::max());
    EXPECT_THROW(clock.advance(), std::overflow_error);
    EXPECT_EQ(clock.elapsed_us(), std::numeric_limits<std::int64_t>::max());
}

TEST(Clock, ResetRetainsConfigurationAndReproducesRun) {
    Clock clock(7);
    clock.advance(3);
    clock.reset();
    EXPECT_EQ(clock.elapsed_us(), 0);
    EXPECT_EQ(clock.step_us(), 7);
    clock.advance(3);
    EXPECT_EQ(clock.elapsed_us(), 21);
}
