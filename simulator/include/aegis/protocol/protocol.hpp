#pragma once

#include <cstdint>
#include <filesystem>
#include <map>
#include <nlohmann/json.hpp>
#include <regex>
#include <span>
#include <stdexcept>
#include <string>
#include <vector>

namespace aegis::protocol {
using Json = nlohmann::json;
inline constexpr std::size_t max_payload = 16'384;
inline constexpr std::uint64_t max_integer = 9'007'199'254'740'991ULL;

class Error : public std::runtime_error {
  public:
    using std::runtime_error::runtime_error;
};

[[nodiscard]] Json strict_json(std::string_view raw);
[[nodiscard]] std::vector<std::uint8_t> frame(std::string_view raw);
[[nodiscard]] std::string boot_uuid();
[[nodiscard]] std::string utc_now();

class Protocol {
  public:
    explicit Protocol(const std::filesystem::path &schema_dir);
    [[nodiscard]] Json decode(std::string_view raw) const;
    [[nodiscard]] std::string encode(const Json &message) const;
    [[nodiscard]] Json envelope(std::string_view type, std::string_view id, std::string_view source,
                                std::string_view boot, std::uint64_t sequence, Json payload) const;

  private:
    std::map<std::string, Json> schemas_;
    std::map<std::string, std::regex> patterns_;
    void validate(const Json &value, const Json &schema) const;
};

class FrameDecoder {
  public:
    [[nodiscard]] std::vector<std::string> feed(std::span<const std::uint8_t> chunk);

  private:
    std::vector<std::uint8_t> buffer_;
};
} // namespace aegis::protocol
