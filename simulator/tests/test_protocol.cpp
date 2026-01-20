#include "aegis/protocol/protocol.hpp"

#include <fstream>
#include <gtest/gtest.h>
#include <limits>

using namespace aegis::protocol;

namespace {
Json examples() {
    std::ifstream input(std::filesystem::path(AEGIS_SCHEMA_DIR).parent_path() / "fixtures" /
                        "valid-messages.json");
    return Json::parse(input);
}
} // namespace

TEST(Protocol, AllSharedMessageExamplesRoundTrip) {
    Protocol protocol(AEGIS_SCHEMA_DIR);
    for (const auto &message : examples()) {
        EXPECT_EQ(protocol.decode(protocol.encode(message)), message);
    }
}

TEST(Protocol, RejectsVersionTypeIdentityAndUnknownFields) {
    Protocol protocol(AEGIS_SCHEMA_DIR);
    const auto hello = examples()[0];
    for (const auto &bad : {Json(false), Json(1.0), Json(2), Json("1")}) {
        auto message = hello;
        message["protocol_version"] = bad;
        EXPECT_THROW(static_cast<void>(protocol.decode(message.dump())), Error);
    }
    auto message = hello;
    message["extra"] = true;
    EXPECT_THROW(static_cast<void>(protocol.decode(message.dump())), Error);
    message = hello;
    message["spacecraft_id"] = "wrong identity with spaces";
    EXPECT_THROW(static_cast<void>(protocol.decode(message.dump())), Error);
}

TEST(Protocol, RejectsDuplicateKeysInvalidJsonDepthAndNonfiniteValues) {
    for (const std::string raw : {"{\"x\":1,\"x\":2}", "{\"x\":NaN}", "{\"x\":1e400}",
                                  "{\"x\":\"\\ud800\"}", "[]", "{\"x\":9007199254740992}"}) {
        EXPECT_THROW(static_cast<void>(strict_json(raw)), Error);
    }
    std::string deep = "{}";
    for (int index = 0; index < 9; ++index) {
        deep = "{\"x\":" + deep + "}";
    }
    EXPECT_THROW(static_cast<void>(strict_json(deep)), Error);
    Protocol protocol(AEGIS_SCHEMA_DIR);
    auto message = examples()[2];
    message["payload"]["temperature_c"] = std::numeric_limits<double>::infinity();
    EXPECT_THROW(static_cast<void>(protocol.encode(message)), Error);
}

TEST(Protocol, ValidatesActualDatesAndNormalizedAttitude) {
    Protocol protocol(AEGIS_SCHEMA_DIR);
    auto message = examples()[0];
    message["sent_at"] = "2026-02-31T00:00:00Z";
    EXPECT_THROW(static_cast<void>(protocol.decode(message.dump())), Error);
    message["sent_at"] = "2028-02-29T00:00:00Z";
    EXPECT_NO_THROW(static_cast<void>(protocol.decode(message.dump())));
    message = examples()[2];
    message["payload"]["attitude"]["w"] = 0.5;
    EXPECT_THROW(static_cast<void>(protocol.decode(message.dump())), Error);
}

TEST(Framing, HandlesEverySplitBoundaryAndCombinedMessages) {
    const auto first = frame("first");
    const auto second = frame("second");
    auto combined = first;
    combined.insert(combined.end(), second.begin(), second.end());
    for (std::size_t split = 0; split <= combined.size(); ++split) {
        FrameDecoder decoder;
        auto output = decoder.feed(std::span(combined).first(split));
        auto rest = decoder.feed(std::span(combined).subspan(split));
        output.insert(output.end(), rest.begin(), rest.end());
        ASSERT_EQ(output, (std::vector<std::string>{"first", "second"}));
    }
}

TEST(Framing, EnforcesZeroOversizedAndExactMaximumLength) {
    EXPECT_THROW(static_cast<void>(frame("")), Error);
    EXPECT_THROW(static_cast<void>(frame(std::string(max_payload + 1, 'a'))), Error);
    FrameDecoder decoder;
    const auto bytes = frame(std::string(max_payload, 'a'));
    EXPECT_EQ(decoder.feed(bytes).at(0).size(), max_payload);
    for (const auto &bytes_bad :
         {std::vector<std::uint8_t>{0, 0, 0, 0}, std::vector<std::uint8_t>{0, 0, 64, 1}}) {
        FrameDecoder rejected;
        EXPECT_THROW(static_cast<void>(rejected.feed(bytes_bad)), Error);
    }
}

TEST(Protocol, GeneratesFreshCanonicalBootIdentityAndUtcTimestamp) {
    const auto first = boot_uuid();
    const auto second = boot_uuid();
    EXPECT_NE(first, second);
    EXPECT_EQ(first.size(), 36);
    EXPECT_EQ(first[14], '4');
    Protocol protocol(AEGIS_SCHEMA_DIR);
    const auto message =
        protocol.envelope("heartbeat", "AEGIS-SAT-001", "spacecraft", first, 1,
                          {{"last_telemetry_sequence", 0}, {"dropped_telemetry", 0}});
    EXPECT_NO_THROW(static_cast<void>(protocol.decode(message.dump())));
}
