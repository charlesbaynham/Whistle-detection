// Host harness for lib/whistle_ota: one MQTT cmd payload per stdin line -> one JSON result line.
// argv[1] is the node's server setting (default "10.0.1.2:8000").
#include <iostream>
#include <string>

#include "ota_cmd.h"

int main(int argc, char** argv) {
  const char* server = argc > 1 ? argv[1] : "10.0.1.2:8000";
  std::string line;
  while (std::getline(std::cin, line)) {
    wd_ota::Cmd c{};
    if (cmd::parse(line.c_str()).kind != cmd::OTA) {
      std::cout << "{\"ota\":false}\n";
      continue;
    }
    if (const char* err = wd_ota::parse(line.c_str(), server, c)) {
      std::cout << "{\"ota\":true,\"error\":\"" << err << "\"}\n";
      continue;
    }
    char hex[65];
    for (int i = 0; i < 32; i++) snprintf(hex + 2 * i, 3, "%02x", c.sha256[i]);
    std::cout << "{\"ota\":true,\"url\":\"" << c.url << "\",\"sha256\":\"" << hex << "\",\"size\":" << c.size
              << ",\"rev\":\"" << c.rev << "\"}\n";
  }
}
