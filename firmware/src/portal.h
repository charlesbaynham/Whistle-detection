// Setup mode: an access point with a captive web form for the settings in settings.h. Never returns; leaves by
// rebooting (after a save, or after an idle timeout when a normal boot can sensibly be tried again).
#pragma once
#include <Arduino.h>

namespace portal {

enum Reason {
  NO_WIFI,      // nothing configured
  UNREACHABLE,  // saved Wi-Fi did not come up on several boots in a row
  VERIFY_FAILED,  // just-saved settings failed verification; the failed fields are marked
  MANUAL,       // button held at power-up
};

[[noreturn]] void run(Reason reason, uint8_t failed_fields, void (*cue)());

}  // namespace portal
