// Native checks for lib/whistle_cmd; built and run by tests/test_firmware_cmd.py.
#include <cstdio>
#include <cstdlib>

#include "cmd.h"

#define CHECK(x) ((x) ? void() : (std::printf("FAILED line %d: %s\n", __LINE__, #x), std::exit(1)))

int main() {
  using namespace cmd;
  CHECK(parse("{\"cmd\":\"identify\"}").kind == IDENTIFY);
  CHECK(parse("identify").kind == IDENTIFY);
  CHECK(parse("reboot").kind == REBOOT);
  CHECK(parse("{\"cmd\": \"debug_on\"}").kind == DEBUG_ON);
  CHECK(parse("{\"cmd\":\"debug_off\"}").kind == DEBUG_OFF);
  CHECK(parse("{\"cmd\":\"learn_stop\"}").kind == LEARN_STOP);
  CHECK(parse("{\"cmd\":\"nonsense\"}").kind == UNKNOWN);
  CHECK(parse("{\"cmd\":\"identify_not\"}").kind == UNKNOWN);
  CHECK(parse("").kind == UNKNOWN);

  Cmd c = parse("{\"cmd\":\"learn_start\",\"session\":\"s-1f\",\"takes\":4,\"timeout_s\":120}");
  CHECK(c.kind == LEARN_START && !strcmp(c.session, "s-1f") && c.takes == 4 && c.timeout_s == 120);
  c = parse("{\"cmd\":\"learn_start\"}");
  CHECK(c.kind == LEARN_START && !*c.session && c.takes == 3 && c.timeout_s == 90);
  c = parse("{\"cmd\":\"learn_start\",\"takes\":0,\"timeout_s\":100000}");
  CHECK(c.takes == 1 && c.timeout_s == 600);
  c = parse("{\"cmd\":\"learn_start\",\"session\":\"unterminated");
  CHECK(c.kind == LEARN_START && !*c.session);

  LearnReply r = parse_learn_reply("{\"detected\": false, \"learn\": {\"session\": \"s-1f\", \"n\": 2, \"ok\": true}}");
  CHECK(r.present && r.n == 2 && r.ok);
  r = parse_learn_reply("{\"detected\":false,\"learn\":{\"session\":\"x\",\"n\":1,\"ok\":false}}");
  CHECK(r.present && r.n == 1 && !r.ok);
  r = parse_learn_reply("{\"detected\":true,\"rho\":41.2}");
  CHECK(!r.present);
  r = parse_learn_reply("{\"detected\":true,\"label\":\"x\",\"ok\":true,\"n\":5}");
  CHECK(!r.present);
  std::puts("ok");
}
