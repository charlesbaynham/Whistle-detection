// Host harness for lib/whistle_ota: one MQTT cmd payload per stdin line -> one JSON result line.
#include <iostream>
#include <string>

#include "ota_cmd.h"

int main() {
  std::string line;
  while (std::getline(std::cin, line)) {
    wd_ota::Cmd c{};
    if (cmd::parse(line.c_str()).kind != cmd::OTA) {
      std::cout << "{\"ota\":false}\n";
      continue;
    }
    if (const char* err = wd_ota::parse(line.c_str(), c)) {
      std::cout << "{\"ota\":true,\"error\":\"" << err << "\"}\n";
      continue;
    }
    char hex[65];
    for (int i = 0; i < 32; i++) snprintf(hex + 2 * i, 3, "%02x", c.sha256[i]);
    std::cout << "{\"ota\":true,\"url\":\"" << c.url << "\",\"sha256\":\"" << hex << "\",\"size\":" << c.size
              << ",\"rev\":\"" << c.rev << "\"}\n";
  }
}
