#include "aegis/protocol/protocol.hpp"

#include <iostream>
#include <string>

int main(int argc, char *argv[]) {
    try {
        const aegis::protocol::Protocol protocol(argc == 2 ? argv[1] : "protocols/schemas");
        std::string line;
        bool oversized = false;
        char c{};
        const auto report = [&] {
            try {
                if (oversized) {
                    throw aegis::protocol::Error("invalid_length");
                }
                static_cast<void>(protocol.decode(line));
                std::cout << "true\n";
            } catch (const std::exception &) {
                std::cout << "false\n";
            }
            line.clear();
            oversized = false;
        };
        while (std::cin.get(c)) {
            if (c == '\n') {
                report();
            } else if (line.size() < aegis::protocol::max_payload) {
                line.push_back(c);
            } else {
                oversized = true;
            }
        }
        if (!line.empty() || oversized) {
            report();
        }
        return 0;
    } catch (const std::exception &) {
        std::cerr << "protocol_tool_startup_failed\n";
        return 2;
    }
}
