/*
 * Water Flow Monitor — ESP32 + YF-S201
 * ------------------------------------
 * Counts pulses from a YF-S201 hall-effect flow sensor and streams
 * flow rate / cumulative volume to a FastAPI server over a WebSocket
 * connection, once per second. Connects to /ws/esp32/{LOCATION_SLUG}
 * so the server can track multiple apartments/properties separately.
 *
 * Wiring (YF-S201):
 *   Red    -> 5V   (the hall sensor needs 5V; signal is still 3.3V-safe)
 *   Black  -> GND
 *   Yellow -> GPIO 27 (signal). The sensor has its own pull-up; if you
 *             see noisy/jumpy readings, add a 10k external pull-up to
 *             3.3V on this line.
 *
 * Required library (Arduino IDE -> Tools -> Manage Libraries):
 *   "WebSockets" by Markus Sattler  (github: links2004/arduinoWebSockets)
 * (ArduinoOTA ships with the ESP32 board core, nothing extra to install.)
 *
 * Board settings:
 *   Board: your specific ESP32 dev board (e.g. "ESP32 Dev Module")
 *   Upload Speed: 921600 (drop to 115200 if uploads fail)
 *
 * OTA updates: after this version is flashed once over USB, the board
 * advertises itself on the network as "water-flow-monitor". In Arduino
 * IDE, Tools -> Port will then show it under "Network ports" — pick
 * that instead of the USB COM port and Upload works over WiFi, no
 * cable required. You'll be prompted for OTA_PASSWORD below.
 */

#include <WiFi.h>
#include <WebSocketsClient.h>
#include <ArduinoOTA.h>

// ---------------- USER CONFIG: fill these in ----------------
const char* WIFI_SSID     = "DIGI-tj9J";
const char* WIFI_PASSWORD = "EgJqfpM4tY";

// IP of the PC running the FastAPI server (its local WiFi address,
// e.g. from `ipconfig` on Windows -> IPv4 Address). Keep it on the
// same WiFi network as the ESP32.
const char* WS_HOST     = "192.168.1.142"; // this PC's current Wi-Fi IP (confirm with `ipconfig`; set a DHCP reservation so it doesn't change)
const uint16_t WS_PORT  = 8000;

// Unique per apartment/property. Must match the "location slug" you use
// when booking a stay on the dashboard. Letters, numbers, hyphens only —
// no spaces (it goes straight into a URL path, unescaped).
const char* LOCATION_SLUG = "timisoara-101n";

const char* OTA_HOSTNAME = "water-flow-monitor";
const char* OTA_PASSWORD = "Kp9-FlowTap-24x";   // required when uploading over WiFi
// --------------------------------------------------------------

constexpr uint8_t FLOW_SENSOR_PIN      = 27;
constexpr float   CALIBRATION_FACTOR   = 8.24f;  // YF-S201 nominal is 7.5, but calibrated against a 0.5L bottle test (measured 0.549L -> 7.5 * 0.549/0.5 = 8.24). Recalibrate if you change the sensor or fittings.
constexpr unsigned long REPORT_INTERVAL_MS = 1000;

WebSocketsClient webSocket;

volatile uint32_t pulseCount = 0;   // incremented in ISR, drained in loop()
uint32_t totalPulses = 0;
double   totalLiters = 0.0;
unsigned long lastReportMs = 0;
bool wsConnected = false;
bool otaInProgress = false;

void IRAM_ATTR onPulse() {
  pulseCount++;
}

void onWsEvent(WStype_t type, uint8_t* payload, size_t length) {
  switch (type) {
    case WStype_DISCONNECTED:
      wsConnected = false;
      Serial.println("[WS] Disconnected");
      break;
    case WStype_CONNECTED:
      wsConnected = true;
      Serial.printf("[WS] Connected: %s\n", (char*)payload);
      break;
    case WStype_TEXT: {
      Serial.printf("[WS] Server: %s\n", (char*)payload);
      String msg((char*)payload);
      if (msg.indexOf("reset") >= 0) {
        noInterrupts();
        pulseCount = 0;
        interrupts();
        totalPulses = 0;
        totalLiters = 0.0;
        Serial.println("[WS] Measurement reset by server");
      }
      break;
    }
    case WStype_ERROR:
      Serial.println("[WS] Error");
      break;
    default:
      break;
  }
}

void connectWifi() {
  Serial.printf("Connecting to WiFi '%s'", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  while (WiFi.status() != WL_CONNECTED) {
    delay(300);
    Serial.print(".");
  }
  WiFi.setSleep(false); // disable WiFi modem sleep — its latency breaks OTA mid-transfer ("No response from device")
  Serial.printf("\nWiFi connected, IP: %s\n", WiFi.localIP().toString().c_str());
}

void setup() {
  Serial.begin(115200);
  delay(200);

  pinMode(FLOW_SENSOR_PIN, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(FLOW_SENSOR_PIN), onPulse, FALLING);

  connectWifi();

  String wsPath = String("/ws/esp32/") + LOCATION_SLUG;
  webSocket.begin(WS_HOST, WS_PORT, wsPath.c_str());
  webSocket.onEvent(onWsEvent);
  webSocket.setReconnectInterval(3000);

  ArduinoOTA.setHostname(OTA_HOSTNAME);
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.onStart([]() {
    otaInProgress = true;
    webSocket.disconnect(); // free up the radio/CPU for the upload
    Serial.println("[OTA] Update starting...");
  });
  ArduinoOTA.onEnd([]() {
    Serial.println("[OTA] Update complete, rebooting.");
  });
  ArduinoOTA.onError([](ota_error_t error) {
    otaInProgress = false;
    Serial.printf("[OTA] Error %u\n", error);
  });
  ArduinoOTA.begin();
  Serial.printf("[OTA] Ready as '%s.local'\n", OTA_HOSTNAME);

  lastReportMs = millis();
}

void loop() {
  ArduinoOTA.handle();

  if (otaInProgress) {
    return; // don't touch WiFi/sensors/Serial while a firmware upload is in flight
  }

  webSocket.loop();

  if (WiFi.status() != WL_CONNECTED) {
    connectWifi();
  }

  unsigned long now = millis();
  if (now - lastReportMs >= REPORT_INTERVAL_MS) {
    unsigned long elapsedMs = now - lastReportMs;
    lastReportMs = now;

    noInterrupts();
    uint32_t pulsesSinceLast = pulseCount;
    pulseCount = 0;
    interrupts();

    totalPulses += pulsesSinceLast;

    float frequencyHz = pulsesSinceLast * 1000.0f / elapsedMs;
    float flowRateLpm = frequencyHz / CALIBRATION_FACTOR;
    float tickLiters = flowRateLpm * (elapsedMs / 60000.0f);
    totalLiters += tickLiters;

    char json[224];
    snprintf(json, sizeof(json),
      "{\"flow_rate_lpm\":%.2f,\"total_liters\":%.3f,\"pulses\":%lu,\"tick_liters\":%.5f}",
      flowRateLpm, totalLiters, (unsigned long)totalPulses, tickLiters);

    if (wsConnected) {
      webSocket.sendTXT(json);
    }

    Serial.println(json);
  }
}
