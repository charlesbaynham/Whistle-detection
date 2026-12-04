// HTTP-pull OTA (docs/mqtt.md, `ota`) and the rollback bookkeeping around it.
#pragma once
#include <atomic>
#include <cstdint>

#include "ota_cmd.h"

namespace ota {

// Who is writing the other app slot. ArduinoOTA and the HTTP pull refuse to start while the other runs.
enum Owner : uint8_t { NONE, HTTP, ESPOTA };
extern std::atomic<uint8_t> owner;
bool acquire(Owner o);
void release();

// Network task: download, verify and flash `c`. Reboots on success; on failure reports it, frees the owner, returns.
void run(const wd_ota::Cmd& c);

// After an HTTP OTA the bootloader runs the new image on trial and goes back to the old one if it resets before
// mark_healthy(). boot_rolled_back() is true on the boot that follows such a rollback.
bool boot_rolled_back();
void mark_healthy();

}  // namespace ota
