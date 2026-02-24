#include "aegis/protocol/protocol.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <ctime>
#include <fstream>
#include <functional>
#include <iomanip>
#include <set>
#include <sstream>
#include <sys/random.h>

namespace aegis::protocol {
namespace {
void tree(const Json &value, int depth = 0) {
    if (value.is_structured()) {
        if (depth >= 8) {
            throw Error("excessive_depth");
        }
        for (const auto &item : value) {
            tree(item, depth + 1);
        }
    } else if (value.is_number_unsigned()) {
        if (value.get<std::uint64_t>() > max_integer) {
            throw Error("invalid_number");
        }
    } else if (value.is_number_integer()) {
        const auto number = value.get<std::int64_t>();
        if (number > static_cast<std::int64_t>(max_integer) ||
            number < -static_cast<std::int64_t>(max_integer)) {
            throw Error("invalid_number");
        }
    } else if (value.is_number_float() && !std::isfinite(value.get<double>())) {
        throw Error("invalid_number");
    }
}

void utc_valid(const std::string &text) {
    // Syntax has already passed the shared schema. Validate the actual calendar date.
    const int year = std::stoi(text.substr(0, 4));
    const auto month = static_cast<unsigned>(std::stoi(text.substr(5, 2)));
    const auto day = static_cast<unsigned>(std::stoi(text.substr(8, 2)));
    if (year == 0 || !std::chrono::year_month_day{std::chrono::year{year},
                                                  std::chrono::month{month}, std::chrono::day{day}}
                          .ok()) {
        throw Error("invalid_timestamp");
    }
}
} // namespace

Json strict_json(std::string_view raw) {
    if (raw.empty() || raw.size() > max_payload) {
        throw Error("invalid_length");
    }
    if (raw.starts_with("\xEF\xBB\xBF")) {
        throw Error("invalid_json");
    }
    std::vector<std::set<std::string>> keys;
    const auto callback = [&](int depth, Json::parse_event_t event, Json &parsed) {
        if (event == Json::parse_event_t::object_start ||
            event == Json::parse_event_t::array_start) {
            if (depth >= 8) {
                throw Error("excessive_depth");
            }
        }
        if (event == Json::parse_event_t::object_start) {
            keys.emplace_back();
        } else if (event == Json::parse_event_t::key) {
            if (!keys.back().insert(parsed.get<std::string>()).second) {
                throw Error("duplicate_key");
            }
        } else if (event == Json::parse_event_t::object_end) {
            keys.pop_back();
        }
        return true;
    };
    try {
        auto value = Json::parse(raw, callback);
        tree(value);
        if (!value.is_object()) {
            throw Error("invalid_envelope");
        }
        return value;
    } catch (const Json::exception &) {
        throw Error("invalid_json");
    }
}

Protocol::Protocol(const std::filesystem::path &directory) {
    std::function<void(const Json &)> collect = [&](const Json &value) {
        if (value.is_object() && value.contains("pattern")) {
            const auto pattern = value.at("pattern").get<std::string>();
            patterns_.try_emplace(pattern, pattern, std::regex::ECMAScript | std::regex::optimize);
        }
        if (value.is_structured()) {
            for (const auto &child : value) {
                collect(child);
            }
        }
    };
    for (const auto &entry : std::filesystem::directory_iterator(directory)) {
        if (!entry.path().filename().string().ends_with(".v1.json")) {
            continue;
        }
        if (schemas_.size() >= 32 || std::filesystem::file_size(entry.path()) > 65'536) {
            throw Error("invalid_schema_directory");
        }
        std::ifstream file(entry.path());
        auto schema = Json::parse(file);
        collect(schema);
        schemas_.emplace(entry.path().filename().string(), std::move(schema));
    }
    if (schemas_.size() != 9) {
        throw Error("invalid_schema_directory");
    }
    const std::set<std::string> supported{"$schema",
                                          "$id",
                                          "$ref",
                                          "title",
                                          "description",
                                          "type",
                                          "const",
                                          "enum",
                                          "properties",
                                          "required",
                                          "additionalProperties",
                                          "minimum",
                                          "maximum",
                                          "exclusiveMaximum",
                                          "minLength",
                                          "maxLength",
                                          "pattern",
                                          "items",
                                          "minItems",
                                          "maxItems",
                                          "uniqueItems",
                                          "allOf",
                                          "oneOf",
                                          "contains"};
    std::function<void(const Json &)> audit = [&](const Json &schema) {
        if (!schema.is_object()) {
            throw Error("unsupported_schema_feature");
        }
        for (const auto &[key, value] : schema.items()) {
            if (!supported.contains(key)) {
                throw Error("unsupported_schema_feature");
            }
            if (key == "$ref" && !schemas_.contains(value.get<std::string>())) {
                throw Error("unsupported_schema_reference");
            }
            if (key == "properties") {
                for (const auto &child : value) {
                    audit(child);
                }
            } else if (key == "items" || key == "contains") {
                audit(value);
            } else if (key == "allOf" || key == "oneOf") {
                for (const auto &child : value) {
                    audit(child);
                }
            }
        }
    };
    for (const auto &[name, schema] : schemas_) {
        static_cast<void>(name);
        audit(schema);
    }
}

void Protocol::validate(const Json &value, const Json &schema) const {
    const auto fail = [] { throw Error("invalid_schema"); };
    if (schema.contains("$ref")) {
        validate(value, schemas_.at(schema.at("$ref").get<std::string>()));
    }
    if (schema.contains("allOf")) {
        for (const auto &part : schema.at("allOf")) {
            validate(value, part);
        }
    }
    if (schema.contains("oneOf")) {
        int matches = 0;
        for (const auto &part : schema.at("oneOf")) {
            try {
                validate(value, part);
                ++matches;
            } catch (const Error &) {
            }
        }
        if (matches != 1) {
            fail();
        }
    }
    if (schema.contains("type")) {
        const auto type = schema.at("type").get<std::string>();
        const bool valid =
            (type == "object" && value.is_object()) || (type == "array" && value.is_array()) ||
            (type == "string" && value.is_string()) ||
            (type == "integer" && value.is_number_integer()) ||
            (type == "number" && value.is_number()) || (type == "boolean" && value.is_boolean()) ||
            (type == "null" && value.is_null());
        if (!valid) {
            fail();
        }
    }
    if (schema.contains("const") && value != schema.at("const")) {
        fail();
    }
    if (schema.contains("enum") && std::find(schema.at("enum").begin(), schema.at("enum").end(),
                                             value) == schema.at("enum").end()) {
        fail();
    }
    if (value.is_number()) {
        const auto number = value.get<double>();
        if ((schema.contains("minimum") && number < schema.at("minimum").get<double>()) ||
            (schema.contains("maximum") && number > schema.at("maximum").get<double>()) ||
            (schema.contains("exclusiveMaximum") &&
             number >= schema.at("exclusiveMaximum").get<double>())) {
            fail();
        }
    }
    if (value.is_string()) {
        const auto &text = value.get_ref<const std::string &>();
        if ((schema.contains("minLength") &&
             text.size() < schema.at("minLength").get<std::size_t>()) ||
            (schema.contains("maxLength") &&
             text.size() > schema.at("maxLength").get<std::size_t>()) ||
            (schema.contains("pattern") &&
             !std::regex_match(text, patterns_.at(schema.at("pattern").get<std::string>())))) {
            fail();
        }
    }
    if (value.is_object()) {
        if (schema.contains("required")) {
            for (const auto &key : schema.at("required")) {
                if (!value.contains(key.get<std::string>())) {
                    fail();
                }
            }
        }
        for (const auto &[key, item] : value.items()) {
            if (schema.contains("properties") && schema.at("properties").contains(key)) {
                validate(item, schema.at("properties").at(key));
            } else if (schema.value("additionalProperties", true) == false) {
                fail();
            }
        }
    }
    if (value.is_array()) {
        if (schema.contains("contains")) {
            bool found = false;
            for (const auto &item : value) {
                try {
                    validate(item, schema.at("contains"));
                    found = true;
                    break;
                } catch (const Error &) {
                }
            }
            if (!found) {
                fail();
            }
        }
        if ((schema.contains("minItems") &&
             value.size() < schema.at("minItems").get<std::size_t>()) ||
            (schema.contains("maxItems") &&
             value.size() > schema.at("maxItems").get<std::size_t>())) {
            fail();
        }
        for (std::size_t index = 0; index < value.size(); ++index) {
            if (schema.contains("items")) {
                validate(value[index], schema.at("items"));
            }
            if (schema.value("uniqueItems", false)) {
                for (std::size_t other = 0; other < index; ++other) {
                    if (value[index] == value[other]) {
                        fail();
                    }
                }
            }
        }
    }
}

Json Protocol::decode(std::string_view raw) const {
    auto message = strict_json(raw);
    if (!message.contains("message_type") || !message.at("message_type").is_string()) {
        throw Error("unsupported_type");
    }
    const auto kind = message.at("message_type").get<std::string>();
    const auto schema = schemas_.find(kind + ".v1.json");
    if (schema == schemas_.end() || kind == "envelope" || kind == "telemetry-payload") {
        throw Error("unsupported_type");
    }
    validate(message, schema->second);
    utc_valid(message.at("sent_at").get<std::string>());
    const auto &payload = message.at("payload");
    if (kind == "command") {
        utc_valid(payload.at("expires_at").get<std::string>());
        if (payload.contains("created_at"))
            utc_valid(payload.at("created_at").get<std::string>());
    }
    if (kind == "telemetry") {
        double norm_squared = 0;
        for (const auto &component : payload.at("attitude")) {
            const double number = component.get<double>();
            norm_squared += number * number;
        }
        if (std::abs(std::sqrt(norm_squared) - 1.0) > 1e-9 ||
            payload.at("simulation_time_us").get<std::uint64_t>() %
                    (1'000'000 / payload.at("telemetry_rate_hz").get<std::uint64_t>()) !=
                0) {
            throw Error("invalid_telemetry");
        }
    }
    return message;
}

std::string Protocol::encode(const Json &message) const {
    tree(message);
    try {
        auto raw = message.dump();
        static_cast<void>(decode(raw));
        return raw;
    } catch (const Json::exception &) {
        throw Error("invalid_json");
    }
}

Json Protocol::envelope(std::string_view type, std::string_view id, std::string_view source,
                        std::string_view boot, std::uint64_t sequence, Json payload) const {
    Json result{{"protocol_version", 1}, {"message_type", type},
                {"spacecraft_id", id},   {"source", source},
                {"boot_id", boot},       {"sequence", sequence},
                {"sent_at", utc_now()},  {"payload", std::move(payload)}};
    static_cast<void>(encode(result));
    return result;
}

std::vector<std::uint8_t> frame(std::string_view raw) {
    if (raw.empty() || raw.size() > max_payload) {
        throw Error("invalid_length");
    }
    const auto size = static_cast<std::uint32_t>(raw.size());
    std::vector<std::uint8_t> result;
    result.reserve(raw.size() + 4);
    for (const int shift : {24, 16, 8, 0}) {
        result.push_back(static_cast<std::uint8_t>((size >> shift) & 0xffU));
    }
    result.insert(result.end(), raw.begin(), raw.end());
    return result;
}

std::vector<std::string> FrameDecoder::feed(std::span<const std::uint8_t> chunk) {
    if (chunk.size() > 65'536) {
        throw Error("oversized_read_chunk");
    }
    buffer_.insert(buffer_.end(), chunk.begin(), chunk.end());
    std::vector<std::string> result;
    while (buffer_.size() >= 4) {
        std::uint32_t size = 0;
        for (std::size_t index = 0; index < 4; ++index) {
            size = (size << 8U) | buffer_[index];
        }
        if (size == 0 || size > max_payload) {
            throw Error("invalid_length");
        }
        if (buffer_.size() < size + 4) {
            break;
        }
        result.emplace_back(buffer_.begin() + 4, buffer_.begin() + 4 + size);
        buffer_.erase(buffer_.begin(), buffer_.begin() + 4 + size);
    }
    return result;
}

std::string boot_uuid() {
    std::array<unsigned char, 16> bytes{};
    std::size_t offset = 0;
    while (offset < bytes.size()) {
        const auto count = ::getrandom(bytes.data() + offset, bytes.size() - offset, 0);
        if (count < 0 && errno == EINTR) {
            continue;
        }
        if (count <= 0) {
            throw Error("random_source_failed");
        }
        offset += static_cast<std::size_t>(count);
    }
    bytes[6] = static_cast<unsigned char>((bytes[6] & 0x0fU) | 0x40U);
    bytes[8] = static_cast<unsigned char>((bytes[8] & 0x3fU) | 0x80U);
    std::ostringstream out;
    out << std::hex << std::setfill('0');
    for (std::size_t index = 0; index < bytes.size(); ++index) {
        if (index == 4 || index == 6 || index == 8 || index == 10) {
            out << '-';
        }
        out << std::setw(2) << static_cast<unsigned>(bytes[index]);
    }
    return out.str();
}

std::string utc_now() {
    const auto now = std::chrono::system_clock::now();
    const auto seconds = std::chrono::time_point_cast<std::chrono::seconds>(now);
    const auto micros =
        std::chrono::duration_cast<std::chrono::microseconds>(now - seconds).count();
    const auto time = std::chrono::system_clock::to_time_t(seconds);
    std::tm utc{};
    if (::gmtime_r(&time, &utc) == nullptr) {
        throw Error("clock_failed");
    }
    std::ostringstream out;
    out << std::put_time(&utc, "%Y-%m-%dT%H:%M:%S") << '.' << std::setfill('0') << std::setw(6)
        << micros << 'Z';
    return out.str();
}
} // namespace aegis::protocol
