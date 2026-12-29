#include <Adafruit_NeoPixel.h>
/* Use below for full-size ESP32
#define LED_PIN    4
#define LED_COUNT  300
#define BRIGHTNESS 60
*/

#define LED_PIN 10      // D10 on XIAO
#define LED_COUNT 100
#define BRIGHTNESS 60
#define RX_PIN 20       // D7 on XIAO  
#define TX_PIN 21       // D6 on XIAO

// Reported in answer to "V". The Raspberry Pi uses it to decide which
// commands it may send: 2 added "S:" (solid colour) and "V" itself.
#define PROTOCOL_VERSION 2

// Longest command is "C:" plus five colours and four commas (36 characters).
// Anything longer is line noise and is dropped whole.
#define MAX_LINE 64

// Serial1 pins for Raspberry Pi communication (XIAO ESP32C3)
// D7 = GPIO20 = RX, D6 = GPIO21 = TX

Adafruit_NeoPixel strip(LED_COUNT, LED_PIN, NEO_GRB + NEO_KHZ800);

// Celebration state
bool isCelebrating = false;
unsigned long celebrationStartTime = 0;
uint32_t activeColors[5]; 
int activeColorCount = 0;
int chaseOffset = 0;

// One partly received line per serial port
char usbLine[MAX_LINE + 1];
size_t usbLen = 0;
bool usbOverflow = false;
char piLine[MAX_LINE + 1];
size_t piLen = 0;
bool piOverflow = false;

void setup() {
  // Give USB time to initialize
  delay(2000);
  
  // USB Serial for debugging (don't wait for it - blocks without USB connected)
  Serial.begin(115200);
  // Note: Removed "while (!Serial)" - it blocks forever if USB isn't connected
  
  Serial.println("Starting up...");
  
  // Serial1 for Raspberry Pi communication
  // XIAO ESP32C3: D6=GPIO21=TX, D7=GPIO20=RX
  Serial1.begin(115200, SERIAL_8N1, RX_PIN, TX_PIN);
  
  strip.begin();
  strip.setBrightness(BRIGHTNESS);
  strip.show();
  Serial.println("Universal LED Controller Online.");
}

void loop() {
  // Listen for commands from USB Serial OR Raspberry Pi Serial1.
  // Lines are collected a byte at a time: nothing here waits for the rest of
  // a line, so a half-sent command cannot stall the animation.
  String input = "";
  
  if (readLine(Serial, usbLine, usbLen, usbOverflow, input)) {
    Serial.print("USB received: ");
    Serial.println(input);
  } else if (readLine(Serial1, piLine, piLen, piOverflow, input)) {
    Serial.print("Serial1 received: ");
    Serial.println(input);
  }
  
  if (input.length() > 0) {
    if (input.startsWith("C:")) {
      Serial.println("Received celebration command");
      parseCelebration(input.substring(2));
    } else if (input.startsWith("S:")) {
      Serial.println("Received solid colour command");
      showSolid(input.substring(2));
    } else if (input == "V") {
      // Protocol version - respond with "GS:<n>"
      Serial1.print("GS:");
      Serial1.println(PROTOCOL_VERSION);
      Serial.print("GS:");
      Serial.println(PROTOCOL_VERSION);
    } else if (input == "I") {
      Serial.println("Received idle command");
      stopCelebration();
    } else if (input == "P") {
      // Ping/health check - respond with "PONG"
      Serial.println("Received ping");
      Serial1.println("PONG");
      Serial.println("PONG");
    } else {
      // Unknown command - log it
      Serial.print("Unknown command: '");
      Serial.print(input);
      Serial.println("'");
    }
  }

  if (isCelebrating) {
    updateCelebration();
  }
}

// Moves whatever has arrived on `port` into `buf`. Returns true, with the
// trimmed line in `out`, once a newline has been seen. Never waits.
bool readLine(Stream &port, char *buf, size_t &len, bool &overflow, String &out) {
  while (port.available() > 0) {
    char c = (char)port.read();
    if (c == '\n') {
      bool usable = !overflow;
      buf[len] = '\0';
      len = 0;
      overflow = false;
      if (usable) {
        out = String(buf);
        out.trim();
        return true;
      }
      continue;
    }
    if (len < MAX_LINE) {
      buf[len++] = c;
    } else {
      overflow = true;
    }
  }
  return false;
}

// Lights the whole strip in one colour ("FF0000") until the next command.
// Used for status indication.
void showSolid(String hex) {
  if (hex.length() != 6) {
    Serial.println("Error: solid colour needs 6 hex digits");
    return;
  }
  isCelebrating = false;
  uint32_t color = strtoul(hex.c_str(), NULL, 16);
  for (int i = 0; i < strip.numPixels(); i++) {
    strip.setPixelColor(i, color);
  }
  strip.show();
}

// Parses a string like "FFFFFF,002D62,E51937"
void parseCelebration(String data) {
  activeColorCount = 0;
  int startIdx = 0;
  int nextComma = data.indexOf(',');

  while (nextComma != -1 && activeColorCount < 5) {
    String hex = data.substring(startIdx, nextComma);
    activeColors[activeColorCount++] = strtoul(hex.c_str(), NULL, 16);
    startIdx = nextComma + 1;
    nextComma = data.indexOf(',', startIdx);
  }
  // Catch the last color
  if (activeColorCount < 5) {
    String hex = data.substring(startIdx);
    activeColors[activeColorCount++] = strtoul(hex.c_str(), NULL, 16);
  }

  triggerGoal();
}

void triggerGoal() {
  // Safety check - need at least one color
  if (activeColorCount == 0) {
    Serial.println("Error: No colors set for celebration");
    return;
  }
  
  isCelebrating = true;
  celebrationStartTime = millis();
  // Blink all LEDs 3 times, divided by team colors
  int ledsPerColor = strip.numPixels() / activeColorCount;
  for (int b = 0; b < 3; b++) {
    for(int i=0; i<strip.numPixels(); i++) {
      int colorIndex = i / ledsPerColor;
      if (colorIndex >= activeColorCount) colorIndex = activeColorCount - 1;
      strip.setPixelColor(i, activeColors[colorIndex]);
    }
    strip.show(); delay(300);
    strip.clear(); strip.show(); delay(300);
  }
}

void updateCelebration() {
  if (millis() - celebrationStartTime > 10000) {
    stopCelebration();
    return;
  }

  // For 3 colors: 33 LEDs each, for 2 colors: 50 LEDs each
  int unitSize = strip.numPixels() / activeColorCount;
  int patternLength = activeColorCount * unitSize;

  for (int i = 0; i < strip.numPixels(); i++) {
    int pos = (i + chaseOffset) % patternLength;
    strip.setPixelColor(i, activeColors[pos / unitSize]);
  }
  strip.show();
  chaseOffset++;
  delay(20);
}

void stopCelebration() {
  isCelebrating = false;
  strip.clear();
  strip.show();
}