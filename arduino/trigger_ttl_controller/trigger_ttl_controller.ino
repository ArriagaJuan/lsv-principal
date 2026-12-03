/*
  Trigger TTL controlado por Python - Arduino UNO

  Salidas:
    D12 -> Trigger 1
    D10 -> Trigger 2
    D13 -> Buzzer

  Protocolo serial: 9600 baud, comandos terminados en \n

    PING
      Respuesta: PONG

    PULSE,<duracion_D12_us>,<duracion_D10_us>,<buzzer_0_1>,<duracion_buzzer_us>
      Ejemplo: PULSE,10000,5000,1,5000
      Inicia D12 y D10 en el MISMO instante cuando ambos estan habilitados.
      Una duracion de 0 deshabilita ese canal para ese disparo.

    PULSE_SEQ,<duracion_D12_us>,<duracion_D10_us>,<retardo_D10_us>,<buzzer_0_1>,<duracion_buzzer_us>
      Inicia D12 de inmediato y D10 despues del retardo indicado. Cada salida
      permanece HIGH el tiempo de su duracion y luego vuelve a LOW.

    PULSE_TWICE,<ancho_us>,<intervalo_us>,<buzzer_0_1>,<duracion_buzzer_us>
      Activa D12 y D10 juntos dos veces, con el intervalo en LOW entre pulsos.
      El ancho de cada pulso y el intervalo admiten hasta 600 s; buzzer hasta 1 s.

    PULSE_TWICE_MASK,<mascara>,<ancho_us>,<intervalo_us>,<buzzer_0_1>,<duracion_buzzer_us>
      Igual que PULSE_TWICE pero selecciona salidas: máscara 1=D12, 2=D10, 3=ambas.

    PULSE_MASK_AUX,<mascara>,<pin_aux>,<ancho_us>,<buzzer_0_1>,<duracion_buzzer_us>
      Activa las salidas D12/D10 seleccionadas y un pin auxiliar D2-D9 en un disparo.

    PULSE_TWICE_MASK_AUX,<mascara>,<pin_aux>,<ancho_us>,<intervalo_us>,<buzzer_0_1>,<duracion_buzzer_us>
      Repite juntas las salidas seleccionadas y el pin auxiliar D2-D9.

    PULSE_HOLD,<duracion_us>,<buzzer_0_1>,<duracion_buzzer_us>
      Mantiene D12 y D10 juntos en HIGH durante la duracion indicada (máximo 600 s).

    OUT,<pin>,<estado>
      Ejemplo: OUT,12,1
      Control manual para D10 o D12.

    AUX_OUT,<pin>,<estado>
      Control auxiliar manual para D2-D9 (D10/D12 y D13 reservados).

    AUX_PULSE,<pin>,<duracion_us>
      Pulso temporizado no bloqueante en una salida auxiliar D2-D9 (máx. 600 s).

    BEEP,<duracion_us>
      Ejemplo: BEEP,100000

    RESET
      Apaga D12, D10 y D13 y cancela pulsos pendientes.

    STATUS
      Devuelve los estados actuales.

  Notas:
  - La salida TTL del Arduino UNO es aproximadamente 0/5 V.
  - La amplitud NO es ajustable por software en un pin digital.
  - micros() tiene resolucion de unos pocos microsegundos en el UNO.
  - Para pulsos extremadamente cortos/precisos se recomienda usar timers de hardware.
*/

#include <Arduino.h>
#include <string.h>
#include <stdlib.h>

const uint8_t PIN_TRIGGER_12 = 12; // PB4
const uint8_t PIN_TRIGGER_10 = 10; // PB2
const uint8_t PIN_BUZZER     = 13; // PB5
const uint32_t MAX_PULSE_INTERVAL_US = 600000000UL;

bool pulse12Active = false;
bool pulse10Active = false;
bool pulse10Pending = false;
bool pairPulsePending = false;
bool beepActive = false;
bool beepWhenPulseEnds = false;

uint32_t pulse12EndUs = 0;
uint32_t pulse10EndUs = 0;
uint32_t pulse10StartUs = 0;
uint32_t pairPulseStartUs = 0;
uint32_t pairPulseWidthUs = 0;
uint32_t beepEndUs = 0;
uint32_t beepStartUs = 0;
uint32_t pendingBeepDurationUs = 5000;
bool auxPulseActive[14] = {};
uint32_t auxPulseEndUs[14] = {};
uint8_t pairPulsePortMask = _BV(PB4) | _BV(PB2);
uint8_t pairAuxPin = 0;


bool isAuxPin(int pin) {
  return pin >= 2 && pin <= 9;
}

static inline bool timeReached(uint32_t now, uint32_t target) {
  return (uint32_t)(now - target) < 0x80000000UL;
}

void allOutputsOff() {
  digitalWrite(PIN_TRIGGER_12, LOW);
  digitalWrite(PIN_TRIGGER_10, LOW);
  digitalWrite(PIN_BUZZER, LOW);
  pulse12Active = false;
  pulse10Active = false;
  pulse10Pending = false;
  pairPulsePending = false;
  pairAuxPin = 0;
  beepActive = false;
  beepWhenPulseEnds = false;
  for (uint8_t pin = 2; pin <= 9; ++pin) {
    digitalWrite(pin, LOW);
    auxPulseActive[pin] = false;
  }
}

void startBeep(uint32_t durationUs) {
  if (durationUs == 0) return;
  digitalWrite(PIN_BUZZER, HIGH);
  beepActive = true;
  beepStartUs = micros();
  beepEndUs = durationUs;
}

void startPulse(uint32_t duration12Us,
                uint32_t duration10Us,
                uint32_t delay10Us,
                bool enableBuzzer,
                uint32_t buzzerDurationUs) {

  // Cancela cualquier disparo anterior y deja nivel inactivo LOW.
  digitalWrite(PIN_TRIGGER_12, LOW);
  digitalWrite(PIN_TRIGGER_10, LOW);
  pulse12Active = false;
  pulse10Active = false;
  pulse10Pending = false;
  pairPulsePending = false;

  uint32_t now = micros();

  // D10 = PB2 y D12 = PB4. Si ambos van a arrancar, se levantan
  // en una unica operacion sobre PORTB para minimizar el skew.
  uint8_t setMask = 0;
  if (duration12Us > 0) setMask |= _BV(PB4);
  bool delayD10 = duration10Us > 0 && delay10Us > 0;
  if (duration10Us > 0 && !delayD10) setMask |= _BV(PB2);
  PORTB |= setMask;

  if (duration12Us > 0) {
    pulse12Active = true;
    pulse12EndUs = now + duration12Us;
  }

  if (duration10Us > 0) {
    pulse10StartUs = now + delay10Us;
    pulse10Pending = delayD10;
    pulse10Active = !delayD10;
    pulse10EndUs = pulse10StartUs + duration10Us;
  }

  beepWhenPulseEnds = enableBuzzer && (duration12Us > 0 || duration10Us > 0);
  pendingBeepDurationUs = buzzerDurationUs;
}

void startPairPulse(uint32_t widthUs, uint32_t intervalUs, bool repeat,
                    bool enableBuzzer, uint32_t buzzerDurationUs,
                    uint8_t outputMask = 3, uint8_t auxPin = 0) {
  allOutputsOff();
  uint32_t now = micros();
  pairPulsePortMask = 0;
  pulse12Active = (outputMask & 1) != 0;
  pulse10Active = (outputMask & 2) != 0;
  if (pulse12Active) pairPulsePortMask |= _BV(PB4);
  if (pulse10Active) pairPulsePortMask |= _BV(PB2);
  PORTB |= pairPulsePortMask;
  pairAuxPin = auxPin;
  if (pairAuxPin > 0) {
    digitalWrite(pairAuxPin, HIGH);
    auxPulseActive[pairAuxPin] = true;
    auxPulseEndUs[pairAuxPin] = now + widthUs;
  }
  pulse12EndUs = pulse12Active ? now + widthUs : 0;
  pulse10EndUs = pulse10Active ? now + widthUs : 0;
  pairPulsePending = repeat;
  pairPulseStartUs = now + widthUs + intervalUs;
  pairPulseWidthUs = widthUs;
  beepWhenPulseEnds = enableBuzzer;
  pendingBeepDurationUs = buzzerDurationUs;
}

void sendStatus() {
  Serial.print(F("STATUS,D12="));
  Serial.print(digitalRead(PIN_TRIGGER_12));
  Serial.print(F(",D10="));
  Serial.print(digitalRead(PIN_TRIGGER_10));
  Serial.print(F(",BUZZER="));
  Serial.print(digitalRead(PIN_BUZZER));
  Serial.print(F(",P12_ACTIVE="));
  Serial.print(pulse12Active ? 1 : 0);
  Serial.print(F(",P10_ACTIVE="));
  Serial.println(pulse10Active ? 1 : 0);
}

void processCommand(String line) {
  line.trim();
  if (line.length() == 0) return;

  if (line == "PING") {
    Serial.println(F("PONG"));
    return;
  }

  if (line == "RESET") {
    allOutputsOff();
    Serial.println(F("OK,RESET"));
    return;
  }

  if (line == "STATUS") {
    sendStatus();
    return;
  }

  char buffer[96];
  line.toCharArray(buffer, sizeof(buffer));

  char *cmd = strtok(buffer, ",");
  if (!cmd) {
    Serial.println(F("ERR,CMD"));
    return;
  }

  if (strcmp(cmd, "PULSE") == 0) {
    char *s12 = strtok(NULL, ",");
    char *s10 = strtok(NULL, ",");
    char *sbz = strtok(NULL, ",");
    char *sbd = strtok(NULL, ",");

    if (!s12 || !s10 || !sbz || !sbd) {
      Serial.println(F("ERR,PULSE_ARGS"));
      return;
    }

    uint32_t d12 = strtoul(s12, NULL, 10);
    uint32_t d10 = strtoul(s10, NULL, 10);
    bool buzzer = atoi(sbz) != 0;
    uint32_t buzzerUs = strtoul(sbd, NULL, 10);

    if (d12 > 600000000UL || d10 > 600000000UL || buzzerUs > 1000000UL) {
      Serial.println(F("ERR,PULSE_RANGE"));
      return;
    }

    startPulse(d12, d10, 0, buzzer, buzzerUs);
    Serial.println(F("OK,PULSE"));
    return;
  }

  if (strcmp(cmd, "PULSE_SEQ") == 0) {
    char *s12 = strtok(NULL, ",");
    char *s10 = strtok(NULL, ",");
    char *sdelay = strtok(NULL, ",");
    char *sbz = strtok(NULL, ",");
    char *sbd = strtok(NULL, ",");

    if (!s12 || !s10 || !sdelay || !sbz || !sbd) {
      Serial.println(F("ERR,PULSE_SEQ_ARGS"));
      return;
    }

    uint32_t d12 = strtoul(s12, NULL, 10);
    uint32_t d10 = strtoul(s10, NULL, 10);
    uint32_t delayD10 = strtoul(sdelay, NULL, 10);
    bool buzzer = atoi(sbz) != 0;
    uint32_t buzzerUs = strtoul(sbd, NULL, 10);
    if (d12 == 0 || d10 == 0 || d12 > 1000000UL || d10 > 1000000UL ||
        delayD10 > 1000000UL || buzzerUs > 1000000UL) {
      Serial.println(F("ERR,PULSE_SEQ_RANGE"));
      return;
    }

    startPulse(d12, d10, delayD10, buzzer, buzzerUs);
    Serial.println(F("OK,PULSE_SEQ"));
    return;
  }

  if (strcmp(cmd, "PULSE_TWICE") == 0) {
    char *swidth = strtok(NULL, ",");
    char *sinterval = strtok(NULL, ",");
    char *sbz = strtok(NULL, ",");
    char *sbd = strtok(NULL, ",");
    if (!swidth || !sinterval || !sbz || !sbd) {
      Serial.println(F("ERR,PULSE_TWICE_ARGS"));
      return;
    }
    uint32_t widthUs = strtoul(swidth, NULL, 10);
    uint32_t intervalUs = strtoul(sinterval, NULL, 10);
    bool buzzer = atoi(sbz) != 0;
    uint32_t buzzerUs = strtoul(sbd, NULL, 10);
    if (widthUs == 0 || widthUs > 600000000UL || intervalUs == 0 ||
        intervalUs > MAX_PULSE_INTERVAL_US || buzzerUs > 1000000UL) {
      Serial.println(F("ERR,PULSE_TWICE_RANGE"));
      return;
    }
    startPairPulse(widthUs, intervalUs, true, buzzer, buzzerUs, 3);
    Serial.println(F("OK,PULSE_TWICE"));
    return;
  }

  if (strcmp(cmd, "PULSE_TWICE_MASK") == 0) {
    char *smask = strtok(NULL, ",");
    char *swidth = strtok(NULL, ",");
    char *sinterval = strtok(NULL, ",");
    char *sbz = strtok(NULL, ",");
    char *sbd = strtok(NULL, ",");
    if (!smask || !swidth || !sinterval || !sbz || !sbd) {
      Serial.println(F("ERR,PULSE_TWICE_MASK_ARGS"));
      return;
    }
    uint8_t outputMask = (uint8_t)atoi(smask);
    uint32_t widthUs = strtoul(swidth, NULL, 10);
    uint32_t intervalUs = strtoul(sinterval, NULL, 10);
    bool buzzer = atoi(sbz) != 0;
    uint32_t buzzerUs = strtoul(sbd, NULL, 10);
    if (outputMask < 1 || outputMask > 3 || widthUs == 0 ||
        widthUs > 600000000UL || intervalUs == 0 ||
        intervalUs > MAX_PULSE_INTERVAL_US ||
        buzzerUs > 1000000UL) {
      Serial.println(F("ERR,PULSE_TWICE_MASK_RANGE"));
      return;
    }
    startPairPulse(widthUs, intervalUs, true, buzzer, buzzerUs, outputMask);
    Serial.println(F("OK,PULSE_TWICE_MASK"));
    return;
  }

  if (strcmp(cmd, "PULSE_MASK_AUX") == 0) {
    char *smask = strtok(NULL, ",");
    char *spin = strtok(NULL, ",");
    char *swidth = strtok(NULL, ",");
    char *sbz = strtok(NULL, ",");
    char *sbd = strtok(NULL, ",");
    if (!smask || !spin || !swidth || !sbz || !sbd) {
      Serial.println(F("ERR,PULSE_MASK_AUX_ARGS"));
      return;
    }
    uint8_t outputMask = (uint8_t)atoi(smask);
    int auxPin = atoi(spin);
    uint32_t widthUs = strtoul(swidth, NULL, 10);
    bool buzzer = atoi(sbz) != 0;
    uint32_t buzzerUs = strtoul(sbd, NULL, 10);
    if (outputMask > 3 || !isAuxPin(auxPin) || widthUs == 0 ||
        widthUs > 600000000UL || buzzerUs > 1000000UL) {
      Serial.println(F("ERR,PULSE_MASK_AUX_RANGE"));
      return;
    }
    startPairPulse(widthUs, 0, false, buzzer, buzzerUs, outputMask, auxPin);
    Serial.println(F("OK,PULSE_MASK_AUX"));
    return;
  }

  if (strcmp(cmd, "PULSE_TWICE_MASK_AUX") == 0) {
    char *smask = strtok(NULL, ",");
    char *spin = strtok(NULL, ",");
    char *swidth = strtok(NULL, ",");
    char *sinterval = strtok(NULL, ",");
    char *sbz = strtok(NULL, ",");
    char *sbd = strtok(NULL, ",");
    if (!smask || !spin || !swidth || !sinterval || !sbz || !sbd) {
      Serial.println(F("ERR,PULSE_TWICE_MASK_AUX_ARGS"));
      return;
    }
    uint8_t outputMask = (uint8_t)atoi(smask);
    int auxPin = atoi(spin);
    uint32_t widthUs = strtoul(swidth, NULL, 10);
    uint32_t intervalUs = strtoul(sinterval, NULL, 10);
    bool buzzer = atoi(sbz) != 0;
    uint32_t buzzerUs = strtoul(sbd, NULL, 10);
    if (outputMask > 3 || !isAuxPin(auxPin) || widthUs == 0 ||
        widthUs > 600000000UL || intervalUs == 0 ||
        intervalUs > MAX_PULSE_INTERVAL_US ||
        buzzerUs > 1000000UL) {
      Serial.println(F("ERR,PULSE_TWICE_MASK_AUX_RANGE"));
      return;
    }
    startPairPulse(widthUs, intervalUs, true, buzzer, buzzerUs, outputMask, auxPin);
    Serial.println(F("OK,PULSE_TWICE_MASK_AUX"));
    return;
  }

  if (strcmp(cmd, "PULSE_HOLD") == 0) {
    char *swidth = strtok(NULL, ",");
    char *sbz = strtok(NULL, ",");
    char *sbd = strtok(NULL, ",");
    if (!swidth || !sbz || !sbd) {
      Serial.println(F("ERR,PULSE_HOLD_ARGS"));
      return;
    }
    uint32_t widthUs = strtoul(swidth, NULL, 10);
    bool buzzer = atoi(sbz) != 0;
    uint32_t buzzerUs = strtoul(sbd, NULL, 10);
    if (widthUs == 0 || widthUs > 600000000UL || buzzerUs > 1000000UL) {
      Serial.println(F("ERR,PULSE_HOLD_RANGE"));
      return;
    }
    startPairPulse(widthUs, 0, false, buzzer, buzzerUs, 3);
    Serial.println(F("OK,PULSE_HOLD"));
    return;
  }

  if (strcmp(cmd, "OUT") == 0) {
    char *spin = strtok(NULL, ",");
    char *sstate = strtok(NULL, ",");

    if (!spin || !sstate) {
      Serial.println(F("ERR,OUT_ARGS"));
      return;
    }

    int pin = atoi(spin);
    int state = atoi(sstate) ? HIGH : LOW;

    if (pin != PIN_TRIGGER_12 && pin != PIN_TRIGGER_10) {
      Serial.println(F("ERR,OUT_PIN"));
      return;
    }

    digitalWrite(pin, state);
    pairPulsePending = false;
    if (pin == PIN_TRIGGER_12) pulse12Active = false;
    if (pin == PIN_TRIGGER_10) {
      pulse10Active = false;
      pulse10Pending = false;
    }
    Serial.println(F("OK,OUT"));
    return;
  }

  if (strcmp(cmd, "AUX_OUT") == 0) {
    char *spin = strtok(NULL, ",");
    char *sstate = strtok(NULL, ",");
    if (!spin || !sstate) {
      Serial.println(F("ERR,AUX_OUT_ARGS"));
      return;
    }
    int pin = atoi(spin);
    if (!isAuxPin(pin) || (strcmp(sstate, "0") != 0 && strcmp(sstate, "1") != 0)) {
      Serial.println(F("ERR,AUX_OUT_RANGE"));
      return;
    }
    auxPulseActive[pin] = false;
    digitalWrite(pin, atoi(sstate) ? HIGH : LOW);
    Serial.println(F("OK,AUX_OUT"));
    return;
  }

  if (strcmp(cmd, "AUX_PULSE") == 0) {
    char *spin = strtok(NULL, ",");
    char *sduration = strtok(NULL, ",");
    if (!spin || !sduration) {
      Serial.println(F("ERR,AUX_PULSE_ARGS"));
      return;
    }
    int pin = atoi(spin);
    uint32_t durationUs = strtoul(sduration, NULL, 10);
    if (!isAuxPin(pin) || durationUs == 0 || durationUs > 600000000UL) {
      Serial.println(F("ERR,AUX_PULSE_RANGE"));
      return;
    }
    digitalWrite(pin, HIGH);
    auxPulseActive[pin] = true;
    auxPulseEndUs[pin] = micros() + durationUs;
    Serial.println(F("OK,AUX_PULSE"));
    return;
  }

  if (strcmp(cmd, "BEEP") == 0) {
    char *sdur = strtok(NULL, ",");
    if (!sdur) {
      Serial.println(F("ERR,BEEP_ARGS"));
      return;
    }

    uint32_t durationUs = strtoul(sdur, NULL, 10);
    startBeep(durationUs);
    Serial.println(F("OK,BEEP"));
    return;
  }

  Serial.println(F("ERR,UNKNOWN_CMD"));
}

void setup() {
  Serial.begin(9600);


  pinMode(PIN_TRIGGER_12, OUTPUT);
  pinMode(PIN_TRIGGER_10, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);
  for (uint8_t pin = 2; pin <= 9; ++pin) pinMode(pin, OUTPUT);

  allOutputsOff();

  // Aviso corto de arranque similar al comportamiento original.
  digitalWrite(PIN_BUZZER, HIGH);
  delay(100);
  digitalWrite(PIN_BUZZER, LOW);

  Serial.println(F("READY,TRIGGER_TTL_V1"));
}

void loop() {
  // Consume un byte por vuelta para atender los plazos incluso con una orden parcial.
  static char command[96];
  static uint8_t used = 0;
  static bool overflow = false;
  if (Serial.available() > 0) {
    char c = Serial.read();
    if (c == '\n') {
      command[used] = 0;
      if (overflow) Serial.println(F("ERR,CMD"));
      else processCommand(command);
      used = 0;
      overflow = false;
    } else if (used < sizeof(command) - 1) {
      command[used++] = c;
    } else {
      overflow = true;
    }
  }

  uint32_t now = micros();

  // Si ambos terminan en el mismo instante, limpiarlos juntos en PORTB.
  if (pulse10Pending && timeReached(now, pulse10StartUs)) {
    digitalWrite(PIN_TRIGGER_10, HIGH);
    pulse10Pending = false;
    pulse10Active = true;
  }

  if (pairPulsePending && timeReached(now, pairPulseStartUs)) {
    PORTB |= pairPulsePortMask;
    pulse12Active = (pairPulsePortMask & _BV(PB4)) != 0;
    pulse10Active = (pairPulsePortMask & _BV(PB2)) != 0;
    if (pulse12Active) pulse12EndUs = now + pairPulseWidthUs;
    if (pulse10Active) pulse10EndUs = now + pairPulseWidthUs;
    if (pairAuxPin > 0) {
      digitalWrite(pairAuxPin, HIGH);
      auxPulseActive[pairAuxPin] = true;
      auxPulseEndUs[pairAuxPin] = now + pairPulseWidthUs;
    }
    pairPulsePending = false;
  }

  if (pulse12Active && pulse10Active && pulse12EndUs == pulse10EndUs &&
      timeReached(now, pulse12EndUs)) {
    PORTB &= ~(_BV(PB4) | _BV(PB2));
    pulse12Active = false;
    pulse10Active = false;
  } else {
    if (pulse12Active && timeReached(now, pulse12EndUs)) {
      digitalWrite(PIN_TRIGGER_12, LOW);
      pulse12Active = false;
    }
    if (pulse10Active && timeReached(now, pulse10EndUs)) {
      digitalWrite(PIN_TRIGGER_10, LOW);
      pulse10Active = false;
    }
  }

  if (beepActive && (uint32_t)(micros() - beepStartUs) >= beepEndUs) {
    digitalWrite(PIN_BUZZER, LOW);
    beepActive = false;
  }

  for (uint8_t pin = 2; pin <= 9; ++pin) {
    if (auxPulseActive[pin] && timeReached(now, auxPulseEndUs[pin])) {
      digitalWrite(pin, LOW);
      auxPulseActive[pin] = false;
    }
  }

  bool auxStillActive = false;
  for (uint8_t pin = 2; pin <= 9; ++pin) {
    if (auxPulseActive[pin]) auxStillActive = true;
  }
  if (beepWhenPulseEnds && !pulse12Active && !pulse10Active && !pulse10Pending &&
      !pairPulsePending && !auxStillActive) {
    beepWhenPulseEnds = false;
    startBeep(pendingBeepDurationUs);
    Serial.println(F("DONE,PULSE"));
  }
}
