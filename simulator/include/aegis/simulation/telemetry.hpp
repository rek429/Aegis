#pragma once

#include "aegis/simulation/spacecraft.hpp"

#include <string>

namespace aegis::simulation {
// Local JSONL payload, not yet a network envelope. Rejects invalid/nonfinite fields.
[[nodiscard]] std::string telemetry_json(const Telemetry &sample);
int run_spacecraft_cli(int argc, char *argv[]);
} // namespace aegis::simulation
