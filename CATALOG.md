# Quantar ASCII Command & Telemetry Catalog (safety-tagged)

> Deliverable #5 of the Quantar Fleet project. Machine-readable companion:
> [`catalog/quantar_catalog.yaml`](catalog/quantar_catalog.yaml). Runtime verb
> allowlist: [`catalog/verbs.yaml`](catalog/verbs.yaml).

This catalog was extracted from the **WinRSS R14.13.00 decompile** — primarily the
ASCII command table in `AsciiCmdsRulesTable.java` (the big table at line 323),
cross-referenced against the WinRSS service GUI screens (`QuantarStatusPanel`,
`QuantarExciterPA`, `QuantarPowerOutputScreen`, `QuantarPowerSupply`,
`QuantarReceiverPanel`, `QuantarUhso`, `QuantarStationControl`, `QuantarSquelchAdjust`,
`QuantarRefOscillatorFreq`, `QuantarTxDeviation`, `QuantarTXWireline`,
`QuantarRXWireline`, `StationEnableDisable`, `SwdlOperationHandler`, …). Extraction
was done by a **fan-out of parallel readers** that each sliced the protocol by
function, then every send string / ID was cross-checked against an authoritative
flat reference derived from the same table. (The underlying WinRSS decompile is
**not** distributed with this repository — see the note in `SPEC.md`.)
Finally, the risky classifications were re-checked by an **adversarial verification
pass**: an independent reader re-derived each safety class from the source and either
confirmed it or corrected it. Where a verdict disagreed, the corrected class was
applied and the `keys_tx` / `off_air` / `persists` flags reconciled to match — those
rows are flagged "CORRECTED BY ADVERSARIAL VERDICT" in their notes. Two commands
(`SET RPTR ON` / `SET RPTR OFF`) are **not** in the WinRSS table at all; they are
firmware-grammar commands carried as id `(fw)` and were bench-verified.

Counts: **240 commands** — read-only 98, metering 17, config 28, rf-affecting 30,
reset-causing 16, alignment 51.

---

## Safety classification

Six classes order roughly by blast radius. The **fleet policy** column states how (or
whether) the unattended fleet may issue a command of that class.

| Class | Definition | Fleet policy |
|-------|------------|--------------|
| **read-only** | Pure read or CLI/mode navigation. No station-state change, no EEPROM write, no TX key, no reset. | **Pollable** on a timer (viewer role). Safe. |
| **metering** | Commands the DSP to take a measurement, or opens a realtime RAP telemetry session. Loads the DSP but does not key TX, write config, or reset. Streaming meters must be STOPped; readings are radio-coupled. | One-shot meters (`GET DSP RSSI/BER`) pollable. Streaming `MTR*`/`FPM` are start-once/stop-once, one session at a time, only by the serial owner. |
| **config** | Persistent or volatile **non-RF** settings write (network/clock/identity, fan, wireline squelch/test pattern, session echo). No TX key, no reset. | **NOT exposed as a fleet verb. Bench-only.** Several (IP/MAC/SETPASS) can lock the agent out of the station. |
| **rf-affecting** | Keys the TX or alters **live RF emission** (power, frequency, reference source, repeat/access path) **without** a reset. HIGH RISK. | Operator role + **single confirm**. Only the soft repeat toggles + `SET TX PWR` are exposed (`repeater_on/off`, `set_power`). Keying commands (KEYUP, PTT, PA TEST) are **never** auto-invoked and require a guaranteed DEKEY/OFF follow-up. |
| **reset-causing** | Takes the station off-air via reset / disable / reboot / codeplug-firmware commit. HIGHEST RISK. | Admin role + **double-confirm** + **deferred-reset recovery** (see callout). Only `station_disable` and `reset` are exposed. Codeplug/firmware writes (NEW/WR/MOVE CP/WC, CLEAR MCS, CHECK ID, SWDL) are **NOT** fleet verbs, bench-only. |
| **alignment** | Calibration of TX deviation, reference oscillator, squelch, wireline, RSSI, power. Many **KEY THE TX** and/or **write EEPROM**. | **NEVER exposed as a fleet verb. Bench-only**, with a technician present. |

Two cross-cutting rules used throughout: (1) when evidence was ambiguous between two
classes, the **more dangerous** class was chosen (e.g. `SET CHN CUR`, `SET REF *`,
`AL LTO TEST_ON` → rf-affecting; `CHECK ID`, codeplug-write steps → reset-causing);
(2) any command that writes EEPROM/codeplug/NVM carries `persists: true`.

---

## Fleet verbs

The 8 verbs in `verbs.yaml` map to this subset of the catalog. Everything else is
bench-only and has **no** fleet verb.

| Verb | Backing command(s) | Catalog id | Class | Danger / role |
|------|--------------------|-----------|-------|---------------|
| `status` | `GET STATION_STATUS 4` | 22250 | read-only | none / viewer |
| `rssi` | `GET DSP RSSI {samples} {dwell} SHORT` | 21253 | metering* | none / viewer |
| `alarms` | `ALARM RD` | 21158 | read-only | none / viewer |
| `repeater_on` | `SET RPTR ON` | (fw) | rf-affecting | confirm / operator |
| `repeater_off` | `SET RPTR OFF` | (fw) | rf-affecting | confirm / operator |
| `set_power` | `SET TX PWR {watts}` (readback `GET PA ON` 21353) | 21602 | rf-affecting | confirm / operator |
| `station_disable` | `SET STATION_DISABLE {state}` (ON 22252 / OFF 22251) | 22252 / 22251 | reset-causing | double-confirm / admin |
| `reset` | `RESET` | 21352 | reset-causing | double-confirm / admin |

\* `verbs.yaml` labels `rssi` read-only for role/policy purposes (viewer, danger
none). In this catalog the backing command `GET DSP RSSI` is tagged **metering**
because it commands the DSP to perform a measurement rather than reading a static
register; it is still freely pollable. The distinction is documentary, not a policy
change.

The `station_disable` and `reset` verbs MUST honor the deferred-reset recovery
sequence in SPEC.md §5 (reproduced in the callout at the end of this document).

---

## Telemetry catalog

How each SPEC.md `telemetry` field is sourced. Fields marked **RAP/MTR (radio-coupled,
bench-verify)** come from a realtime `MTR*` streaming meter session in RAP mode: they
load the DSP, the exact field offsets/scaling are derived from the WinRSS GUI screens
(not from a documented register map), and the decode **must be verified on the bench**
before the fleet trusts the numbers. The radio is a mockable interface during
development (SPEC §intro), so none of these are exercised against real hardware in this
repo.

| SPEC field | Source command(s) | Catalog id | Class | Notes |
|------------|-------------------|-----------|-------|-------|
| `station.enabled` | `GET STATION_STATUS 4` (char[17]) | 22250 | read-only | One-shot RSS read; canonical heartbeat. |
| `station.repeater` | `GET STATION_STATUS 4` (char[18] bit 0x1) | 22250 | read-only | Same poll as enabled. |
| `station.pa_on` | `GET PA ON` | 21353 | read-only | Pure PA-enable read; also the `set_power` readback. |
| `station.status_raw` | `GET STATION_STATUS 4` (raw) | 22250 | read-only | Raw status string. |
| `rf.rssi_dbm` | `GET DSP RSSI` | 21253 | metering | DSP measurement (radio-coupled, bench-verify dBm decode). Backs `rssi`. |
| `rf.ber` | `GET DSP BER` | 21252 | metering | DSP BER measurement (radio-coupled, bench-verify). |
| `rf.tx_freq_hz` / `rf.rx_freq_hz` | `GET TX FREQ` / `GET RX FREQ` | 21600 / (rx) | read-only | RF-config readout (not in this slice's tables; live freq pair also changes with `SET CHN CUR`). |
| `rf.tx_power_w` / `rf.tx_power_pct` | `MTR TX_PA_P1` (TX FORWARD power) | 21552 | **metering — RAP/MTR (radio-coupled, bench-verify)** | Reads meaningfully only while the station is already keyed; ext wattmeter otherwise. |
| `power.v28` | `MTR PS_P1` (28V supply) | 21556 | **metering — RAP/MTR (radio-coupled, bench-verify)** | Power-supply streaming meter. |
| `power.v14` | `MTR PS_P1` (14V supply) | 21556 | **metering — RAP/MTR (radio-coupled, bench-verify)** | |
| `power.v5` | `MTR PS_P1` (5V supply) | 21556 | **metering — RAP/MTR (radio-coupled, bench-verify)** | |
| `power.batt_v` | `MTR PS_P1` (battery charger voltage/state) | 21556 | **metering — RAP/MTR (radio-coupled, bench-verify)** | Battery type/rating context via `GET PS BATT_TYPE` 21284 / `GET PS RATED_PWR` 21283 (read-only). |
| `power.charger_v` | `MTR PS_P1` (charger voltage) | 21556 | **metering — RAP/MTR (radio-coupled, bench-verify)** | Equalize state via `GET PS EQUAL` 21400 (read-only). |
| `temp.heatsink_c` | `MTR PS_P1` heatsink temp / `MTR TX_PA_P1` thermistor voltage | 21556 / 21552 | **metering — RAP/MTR (radio-coupled, bench-verify)** | Two sources; PS_P1 is the primary heatsink temp. |
| `temp.battery_c` | `MTR PS_P1` (battery temperature) | 21556 | **metering — RAP/MTR (radio-coupled, bench-verify)** | |
| `alarms.active` / `alarms.count` / `alarms.raw` | `ALARM RD` (+ `ALARM_EXT RD` 21159) | 21158 | read-only | Internal + external latched-fault bitmaps. Backs `alarms`. |
| `in_use` | derived from `GET STATION_STATUS 4` / RX-busy | 22250 | read-only | Derived (rx busy / repeating now). |

Supporting frequency-reference / receiver health (not direct SPEC fields, but useful
context) come from `MTR UHSO` (21558), `MTR RX_P1` (21554), `MTR RX2_P1` (21563) and
`MTR WL_P1` (21550) — all **metering, RAP/MTR, radio-coupled, bench-verify**, all
start-once/stop-once.

---

## Command tables by safety class

Every command in the merged dataset appears in exactly one class table below, sorted by
ID. **Flags** column lists only the flags that are set (`keys_tx`, `persists`,
`off_air`); `—` means none are set. All commands are `\r`-terminated; `[%s]` are
client-filled arguments. Leading/trailing/double spaces in `Send` are significant and
reproduced verbatim from the table.

### read-only
`pollable: true` for all rows below (mode-exit `EXIT` rows are issued once on context
change, not polled). No flags are ever set in this class.

| ID | Send | Prompt | Effect | Flags | Notes |
|----|------|--------|--------|-------|-------|
| 20209 | `GET STN SYS` | RSS: | Reads station system type identifier. | — | Pure identity read. Cur==Next prompt, no side effects. |
| 20210 | `GET FP VER` | RSS: | Reads front-panel firmware version. | — |  |
| 20218 | `GET CHN MAX` | RSS: | Reads maximum number of channels supported by the codeplug. | — | Inventory read; static value. |
| 21002 | `DOCSS` | ]-O | Enter CSS (Customer Service Software) mode from ]-O; CLI context only. | — | Mode-entry verb. Required before SET ADDR NETMASK/GATEWAY and SET BOX NUM. |
| 21003 | `EXIT` | CSS: | Leave CSS mode back to root ]-O. | — | Mode-exit verb (CSS->]-O). |
| 21006 | `DORSS` | ]-O | Enter RSS service mode from root prompt ]-O; CLI context only, no station state change. | — | Mode-entry verb. Prerequisite for all RSS-mode commands. Idempotent re: hardware. |
| 21007 | `EXIT` | RSS: | Leave RSS mode back to root ]-O. | — | Mode-exit verb (RSS->]-O). |
| 21008 | `DORAP` | ]-O | Enter RAP (Radio Access Port) mode from ]-O; CLI context only. | — | Mode-entry verb. RAP mode hosts PTT/PA-TEST/metering verbs. |
| 21009 | `EXIT` | RAP: | Leave RAP mode back to root ]-O. | — | Mode-exit verb (RAP->]-O). |
| 21016 | `DOLS` | ]-O | Enter LS (loader/system) mode from ]-O; CLI context only. | — | Mode-entry verb. LS mode is loader/firmware-version-profile context. |
| 21017 | `EXIT` | LS: | Leave LS mode back to root ]-O. | — | Mode-exit verb (LS->]-O). |
| 21020 | `GET ADDR IP` | RSS: | Reads the station IP address. | — | Duplicate-function pair with 21508 (leading-space variant); both read-only. |
| 21021 | `GET ADDR PHYS` | RSS: | Reads the physical (MAC) address. | — | Duplicate-function pair with 21509 (leading-space variant); both read-only. |
| 21025 | ` GET ADDR NETMASK` | CSS: | Reads the subnet mask. | — | CSS mode. |
| 21026 | ` GET ADDR GATEWAY` | CSS: | Reads the default gateway. | — | CSS mode. |
| 21029 | `GET BOX NUM` | CSS: | Reads the box number (chassis/logical-station identifier). | — | CSS mode. Read-only; paired SET BOX NUM (21030) is config. |
| 21033 | `GET BOX APP` | ]-O | Reads the box application string (which app image is loaded). | — | Issued from root prompt; transitions to CSS: as a side effect of entering CSS, no station state change. Confirms app vs loader mode. |
| 21150 | `GET BPN ` | RSS: | Reads board/bundle part number (trailing space significant). | — | Duplicate-function pair with 21507 (leading-space variant). |
| 21151 | `GET STN NAME ` | RSS: | Reads the configured station name. | — | Trailing space significant. Used in the agent birth message (station_name). |
| 21152 | `GET STN SN ` | RSS: | Reads the station serial number. | — | Trailing space significant; response has two spaces before '='. |
| 21153 | `GET TIME ` | RSS: | Reads the station date/time (trailing-space variant). | — | Trailing space significant. No-trailing-space variant is 21300. |
| 21154 | `GET FW_VER SC ` | RSS: | Reads Station Control firmware version. | — | Trailing space significant. Used in agent birth message (fw_ver). |
| 21155 | `GET FW_VER EX` | RSS: | Reads Exciter firmware version. | — |  |
| 21156 | `GET FW_VER WL` | RSS: | Reads Wireline firmware version. | — |  |
| 21157 | `GET CP VER` | RSS: | Reads codeplug version. | — |  |
| 21158 | `ALARM RD` | RSS: | Reads the station's internal alarm / status-report bitmap (latched internal faults). | — | Does NOT clear alarms (ALARM CLEAR is config, not catalogued here). Pair with ALARM_EXT RD for full fault picture. Backs the fleet `alarms` verb. |
| 21159 | ` ALARM_EXT RD` | RSS: | Reads the station's EXTERNAL alarm / status-report bitmap (external/auxiliary input faults). | — | Clearing is via ALARM_EXT CLEAR (config). Safe to poll. |
| 21162 | `GET HW_VER ` | RSS: | Reads hardware version string. | — | Trailing space significant. |
| 21163 | `ALARM RD [%s]` | RSS: | Legacy/indexed internal status report read; [%s] selects a specific report index/page. | — | Read-only legacy variant (ASCII_GET_INTERNAL_STATUS_REPORT_LEGACY_KEY). |
| 21282 | `GET WL PORT_STAT` | RSS: | Reads the wireline (V.24/modem) daughter-card port status. | — | Useful for monitoring the wireline link in remote-link deployments. |
| 21283 | `GET PS RATED_PWR` | RSS: | Reads the power supply rated power configuration value. | — | Static inventory/config read. Pollable but rarely changes. |
| 21284 | `GET PS BATT_TYPE` | RSS: | Reads the configured battery type for the power supply / battery backup. | — | Static config read. A duplicate of the same send string exists at id 21403; both are pure reads. |
| 21300 | `GET TIME` | RSS: | Reads the station date/time. | — | No-trailing-space variant of 21153. |
| 21353 | ` GET PA ON` | RSS: | Reads whether the power amplifier is enabled/on. | — | Pure read of PA enable state; does NOT turn the PA on/off. Provides telemetry station.pa_on and is the set_power readback. |
| 21400 | ` GET PS EQUAL` | RSS: | Reads the battery equalization (charge equalize) state of the power supply. | — | SET PS EQUAL ON/OFF (21401/21402) are config and not catalogued here. |
| 21500 | ` RD CP [%s] [%s]` | RSS: | Read a codeplug byte range; returns S-record/data block. | — | Read-only codeplug fetch. Safe but heavy; used to back up the codeplug. No state change. |
| 21501 | ` RD WC [%s] [%s]` | RSS: | Read a wireline-codeplug byte range; returns data block. | — | Read-only WC fetch (ASCII_WC_READ). |
| 21502 | ` GET CP SIZE` | RSS: | Reads codeplug size in bytes. | — | Inventory/sizing read used before RD/WR CP; the GET itself does not transfer or modify the codeplug. |
| 21503 | ` GET MCS SIZE` | RSS: | Reads MCS (memory/configuration store) size in bytes. | — | Bounds RD MCS transfers. |
| 21504 | ` GET WC SIZE` | RSS: | Reads wireline-codeplug (WC) image size in bytes. | — | Bounds RD WC / WR WC transfers. |
| 21505 | ` GET FW_VER BOOT.O` | RSS: | Reads primary bootloader firmware version and timestamp. | — |  |
| 21506 | ` GET FW_VER BOOT2.O` | RSS: | Reads secondary bootloader firmware version and timestamp. | — |  |
| 21507 | ` GET BPN` | RSS: | Reads board/bundle part number (leading-space variant). | — | Duplicate-function variant of 21150 with leading space and no trailing space. |
| 21508 | ` GET ADDR IP` | RSS: | Reads the station IP address (leading-space / codeplug-read variant). | — | Duplicate-function variant of 21020. |
| 21509 | ` GET ADDR PHYS` | RSS: | Reads the physical (MAC) address (leading-space variant). | — | Duplicate-function variant of 21021. |
| 21510 | ` GET CP ISV` | RSS: | Reads codeplug ISV (image/version stamp) — date and time. | — | Header readback (ASCII_GET_CP_ISV); two capture fields. |
| 21522 | ` RD MCS [%s] [%s]` | RSS: | Read an MCS byte range; returns data block. | — | Read-only MCS fetch (ASCII_MCS_READ). |
| 21565 | `GET PA TEST` | RSS: | Reads back PA test mode state. Pure status read; does not key or change anything. | — | The only safely pollable command in the RF slice. Useful as a guard read to detect a station left in PA test mode. |
| 21610 | ` AL PEND RD` | RSS: | Reads the pending (reference netting / warp) value. | — | Pure read; shares the QuantarRefOscillatorFreq screen with KEYUP — bench context. |
| 21612 | ` AL PEND STATUS` | RSS: | Reads pending-alignment status. | — | Status read; pure read. |
| 21623 | ` AL UHSO RD` | RSS: | Reads the high-stability oscillator (UHSO) warp value. | — | Pure read of the UHSO calibration value. |
| 21630 | ` GET ADDR ISV` | RSS: | Reads the ISV (inter-station voice) multicast address. | — |  |
| 21631 | ` GET ADDR SCM` | RSS: | Reads the station-control multicast address. | — |  |
| 21700 | ` GET MGR1 IP` | RSS: | Reads the primary site/network-manager IP address. | — |  |
| 21701 | ` GET MGR2 IP` | RSS: | Reads the secondary site/network-manager IP address. | — |  |
| 21750 | ` AL TXDEV RD` | RSS: | Reads the four TX deviation-balance calibration values. | — | Pure read; shares the QuantarTxDeviation screen with keyup/save controls. |
| 21801 | ` AL REFMOD RD` | RSS: | Reads the current reference-modulation compensation value. | — | Pure read; shares QuantarRefModCompensation screen with DEKEY/SAVE. |
| 21850 | ` GET ASTRO_TONE` | RSS: | Reads the current ASTRO test-tone selection. | — | Pure read; safe to poll. |
| 21853 | ` GET V52` | RSS: | Reads the V.52 wireline test-pattern enable state. | — | Pure read; safe to poll. |
| 21902 | ` GET FW_VER SC.O` | RSS: | Reads Station Control firmware version with build timestamp. | — | The .O object-image variant adds a build timestamp. |
| 21903 | ` GET FW_VER WL.O` | RSS: | Reads Wireline firmware version with build timestamp. | — |  |
| 21950 | ` GET STATE PASS` | RSS: | Reads the station password/protection state. | — | Read-only status of password gating; does not set or clear the password. |
| 22000 | ` GET REF_CAL` | CSS: | Reads the reference-oscillator calibration (warp) value. | — | CSS-mode read of the reference warp value. Safe to poll. |
| 22001 | ` AL SQ RD` | RSS: | Reads current receiver squelch threshold value (0-127). | — | RSS-mode read. NOTE: ID 22001 is reused in CSS mode as 'SET REF_CAL [%s]' (rf-affecting); disambiguated by prompt. |
| 22004 | ` GET WL SQL` | RSS: | Reads the wireline squelch mode (NORMAL/CSQ). | — | Pure read of wireline squelch mode; safe to poll. |
| 22050 | ` GET FW_VER [%s]` | RSS: | Generic read of any named firmware module version and timestamp. | — | Read-only regardless of module argument. |
| 22053 | ` GET OC_VER [%s]` | RSS: | Reads an Operational Code (OC) module firmware version and timestamp. | — |  |
| 22060 | `AL RXWL C1 RD 1KHZ` | RSS: | Reads RX wireline line-1 1 kHz gain calibration value. | — | RX-side wireline audio cal read. Pure read. |
| 22061 | `AL RXWL C2 RD 1KHZ` | RSS: | Reads RX wireline line-2 1 kHz gain calibration value. | — | RX-side read; pure read. |
| 22062 | `AL RXWL C1 RD LB` | RSS: | Reads RX wireline line-1 low-boost cal value. | — | RX-side read; pure read. |
| 22063 | `AL RXWL C1 RD HB` | RSS: | Reads RX wireline line-1 high-boost cal value. | — | RX-side read; pure read. |
| 22064 | `AL RXWL C1 RD HBF` | RSS: | Reads RX wireline line-1 high-boost-frequency cal value. | — | RX-side read; pure read. |
| 22065 | `AL RXWL C1 RD ST` | RSS: | Reads RX wireline line-1 status/setting cal value. | — | RX-side read; pure read. |
| 22079 | `AL RXWL C1 RD AT` | RSS: | Reads RX wireline line-1 attenuation cal value. | — | RX-side read; pure read. |
| 22120 | `AL LTO RD` | RSS: | Reads the line transmit offset / launch-time-offset (LTO) calibration value. | — | Wireline/simulcast level cal read. Pure read; no TX. |
| 22201 | `AL TXWL RD_REF C1 5` | RSS: | Reads the TX wireline reference value for line C1 at the 5-level point. | — | Pure read; shares QuantarTXWireline screen with KEYUP/DEKEY. |
| 22202 | `AL TXWL RD_REF C2 5` | RSS: | Reads the TX wireline reference value for line C2 at the 5-level point. | — | Pure read of TX wireline line-2 reference. |
| 22250 | ` GET STATION_STATUS 4` | RSS: | Primary station health/enable readout. Full station status string (enable/disable state, repeater bit, hardware faults). | — | GROUND TRUTH primary health/enable readout (QuantarStatusPanel cmd 27). Decoded by the agent into station.enabled (char[17]) and station.repeater (char[18] bit 0x1). Backs the fleet `status` verb and is the readback for repeater_on/off and station_disable. |
| 22253 | ` GET STATION_STATUS 3` | RSS: | Secondary/legacy station status report (status level 3). | — | Complementary/legacy view; prefer STATION_STATUS 4 as the canonical health poll. |
| 22350 | `GET OC NUM` | RSS: | Reads the number of Operational Code (OC) modules present. | — | Inventory enumeration anchor for the per-OC GET family. |
| 22351 | `GET OC [%s] SW VER` | RSS: | Reads software version of a specific OC (legacy form). | — |  |
| 22352 | `GET OC [%s] SW PART` | RSS: | Reads software part number of a specific OC (legacy form). | — |  |
| 22353 | `GET OC [%s] SW VER OC` | RSS: | Reads OC software version (new/OC-image form). | — |  |
| 22354 | `GET OC [%s] SW PART OC` | RSS: | Reads OC software part number (new/OC-image form). | — |  |
| 22355 | `GET OC [%s] SW VER B1` | RSS: | Reads OC bank-1 software version. | — |  |
| 22356 | `GET OC [%s] SW VER B2` | RSS: | Reads OC bank-2 software version. | — |  |
| 22357 | `GET OC [%s] SW PART B1` | RSS: | Reads OC bank-1 software part number. | — |  |
| 22358 | `GET OC [%s] SW PART B2` | RSS: | Reads OC bank-2 software part number. | — |  |
| 22359 | `GET OC [%s] WL [%s] SW VER WL` | RSS: | Reads wireline software version for an OC's WL channel (new form). | — |  |
| 22360 | `GET OC [%s] WL [%s] SW VER` | RSS: | Reads wireline software version for an OC's WL channel (legacy form). | — |  |
| 22361 | `GET OC [%s] WL [%s] SW PART WL` | RSS: | Reads wireline software part number for an OC's WL channel (new form). | — |  |
| 22362 | `GET OC [%s] WL [%s] SW PART` | RSS: | Reads wireline software part number for an OC's WL channel (legacy form). | — |  |
| 22363 | `GET OC [%s] WL [%s] SW VER WB` | RSS: | Reads wireline software version for an OC's WL channel (WB form). | — |  |
| 22364 | `GET OC [%s] WL [%s] SW PART WB` | RSS: | Reads wireline software part number for an OC's WL channel (WB form). | — |  |
| 22450 | `GET CM_MODE` | RSS: | Reads comparator/control-mode setting. | — |  |
| 22451 | `GET CM_NUM` | RSS: | Reads comparator number/identifier. | — |  |
| 25001 | `DODEBUG` | ]-O | Enter DEBUG> mode from ]-O; CLI context only. | — | Mode-entry verb. Avoid in fleet automation; exposes raw alert dump (LIST_ALL_ALERTS). |
| 25002 | `EXIT` | DEBUG> | Leave DEBUG mode back to root ]-O. | — | Mode-exit verb (DEBUG->]-O). |

### metering
Streaming `MTR*`/`FPM` rows are `pollable: false` (start-once/stop-once); the one-shot `GET DSP RSSI/BER` are pollable. All run with no TX key, no config write, no reset.

| ID | Send | Prompt | Effect | Flags | Notes |
|----|------|--------|--------|-------|-------|
| 21200 | `FPM` | RAP: | Starts the Front Panel Meter realtime telemetry session in RAP mode. Streams front-panel meter readings until stopped. | — | MUST be STOPped (21201). Requires RAP: mode (DORAP). Start-once/stop-once. No TX/config/reset. |
| 21201 | `STOP` | RAP: | Stops the FPM front-panel meter realtime session started by FPM (21200). | — | Pair to FPM (21200). Generic 'STOP' string; tears down the active RAP realtime session. |
| 21252 | `GET DSP BER [%s] [%s] [%s] [%s] [%s]` | RSS: | One-shot DSP Bit Error Rate measurement on the digital (P25/ASTRO) receive path. | — | RSS-mode read-only metering: loads the DSP for a measurement but writes no config and keys no TX. No STOP required (one-shot). Provides telemetry rf.ber; radio-coupled, needs bench verification of decode. Space out polls. |
| 21253 | `GET DSP RSSI [%s] [%s] [%s]` | RSS: | One-shot DSP receive signal strength (RSSI) measurement. | — | RSS-mode read-only metering, no STOP needed. GROUND TRUTH: RSSI via GET DSP is read-only/metering. Backs the fleet `rssi` verb and provides telemetry rf.rssi_dbm; radio-coupled, needs bench verification of dBm decode. |
| 21550 | `MTR WL_P1` | RAP: | Starts the Station Control / Wireline streaming meter. Telemetry: SC module ID, station ID, wireline module ID, wireline +/- supply voltages. | — | MUST be STOPped (21551). RAP: mode only. Radio/hardware-coupled; needs bench verification. Start-once/stop-once. |
| 21551 | `STOP` | RAP: | Stops the WL_P1 (Station Control / Wireline) streaming meter. | — | Pair to MTR WL_P1 (21550). Generic 'STOP'. |
| 21552 | `MTR TX_PA_P1` | RAP: | Starts the Exciter/PA streaming meter. Telemetry: TX forward/reflected power, VSWR, power-control & VCO steering voltages, 10.2V exciter, 21MHz ref, final PA A/B current, intermediate/driver current, 28V & 14.2V PA voltages, heatsink thermistor voltage, module IDs. | — | MUST be STOPped (21553). RAP: mode only. CRITICAL: the meter emits NO RF, but FORWARD/REFLECTED power & VSWR only read meaningfully while the station is ALREADY keyed (normal traffic or RC SET PA TEST ON). Provides telemetry rf.tx_power_w and temp.heatsink_c (radio-coupled, bench-verify). Start-once/stop-once, one meter at a time. |
| 21553 | `STOP` | RAP: | Stops the TX_PA_P1 (Exciter/PA) streaming meter. | — | Pair to MTR TX_PA_P1 (21552). Generic 'STOP'. |
| 21554 | `MTR RX_P1` | RAP: | Starts the Receiver 1 streaming meter. Telemetry: main PS voltage, regulated 10V, analog 5V, OSC1/OSC2 steering, 21MHz ref, OSC1 lock, RF injection, preamp bias, A/D self-check, module ID. | — | MUST be STOPped (21555). RAP: mode only. Pure receive-path telemetry; radio-coupled, bench-verify. Start-once/stop-once. |
| 21555 | `STOP` | RAP: | Stops the RX_P1 (Receiver 1) streaming meter. | — | Pair to MTR RX_P1 (21554). Generic 'STOP'. |
| 21556 | `MTR PS_P1` | RAP: | Starts the Power Supply streaming meter. Telemetry: 28V, 14V, 5V supplies, battery charger voltage/state, battery temperature, heatsink temperature, per-field range/limit indicators, module ID. | — | MUST be STOPped (21557). RAP: mode only. Key environmental/power telemetry: provides power.v28/v14/v5/batt_v/charger_v and temp.heatsink_c/battery_c. Radio/hardware-coupled, bench-verify. Start-once/stop-once. |
| 21557 | `STOP` | RAP: | Stops the PS_P1 (Power Supply) streaming meter. | — | Pair to MTR PS_P1 (21556). Generic 'STOP'. |
| 21558 | `MTR UHSO` | RAP: | Starts the UHSO (Ultra-High-Stability Oscillator) streaming meter. Telemetry: 14.2V supply-in, 10V regulator, 5V supply-in, 8V osc reference, osc steering line, osc frequency, RT200 temperature voltage, 5MHz reference, range indicators, module ID. | — | MUST be STOPped (21559). RAP: mode only. Frequency-reference health telemetry; radio-coupled, bench-verify. Start-once/stop-once. |
| 21559 | `STOP` | RAP: | Stops the UHSO streaming meter. | — | Pair to MTR UHSO (21558). Generic 'STOP'. |
| 21562 | `STOP` | RAP: | Generic STOP for the current RAP-mode meter session (ASCII_STOP_MTR). | — | Catch-all stop; functionally identical to the per-meter STOP entries. Always issue before leaving RAP mode. |
| 21563 | `MTR RX2_P1` | RAP: | Starts the Receiver 2 streaming meter (second/diversity receiver). Same field set as Receiver 1. | — | MUST be STOPped (21564). RAP: mode only. Only present when the station has a second receiver. Radio-coupled, bench-verify. |
| 21564 | `STOP` | RAP: | Stops the RX2_P1 (Receiver 2) streaming meter. | — | Pair to MTR RX2_P1 (21563). Generic 'STOP'. |

### config
Non-RF settings writes. None are fleet verbs. `persists` flag marks EEPROM/NVM/codeplug writers (the rest are volatile session/control state).

| ID | Send | Prompt | Effect | Flags | Notes |
|----|------|--------|--------|-------|-------|
| 21022 | `SET ADDR IP [%s]` | RSS: | Set the station IP address (codeplug/EEPROM write). | persists | CRITICAL OPERATIONAL HAZARD: changing the station's own IP severs the active SLIP/TCP control session and requires a RESTART to take effect — the agent can lock itself out. Duplicated as 21704. Bench-only; not a fleet verb. |
| 21023 | `SET ADDR PHYS [%s]` | RSS: | Set the station physical/MAC address (codeplug/EEPROM write). | persists | Effective after RESTART; wrong MAC breaks L2 reachability. Duplicated as 21705. Bench-only. |
| 21030 | `SET BOX NUM [%s]` | CSS: | Set the box (logical station) number in codeplug/EEPROM. | persists | Persistent identity write. No RF/reset. May affect comparator/site addressing. Bench-only. |
| 21031 | `SET ECHO OFF` | ]-O | Disable command echo on the ASCII session (session/terminal setting). | — | Affects how responses are parsed; agent must track echo state. Volatile per-session, transitions ]-O->CSS:. Not a station RF/config change. The agent's reset-recovery uses 'PCTL -ECHO OFF'. |
| 21032 | `SET ECHO ON` | ]-O | Enable command echo on the ASCII session. | — | Session/terminal setting. Transitions ]-O->CSS:. |
| 21301 | `SET DATE [%s]` | RSS: | Set the station's real-time-clock date. | persists | Writes RTC/NVM clock. No RF/reset. Time affects alarm timestamps and logs. |
| 21302 | `SET TIME [%s]` | RSS: | Set the station's real-time-clock time. | persists | Writes RTC/NVM clock. No RF/reset. |
| 21519 | ` STOP CP` | RSS: | Abort/cancel an in-progress codeplug write transaction (discards staged NEW CP/WR CP buffer). | — | ASCII_STOP_CP. Recovery/abort verb; does NOT commit, leaves the active codeplug untouched, no reset. Only meaningful mid-transaction. |
| 21520 | ` STOP WC` | RSS: | Abort/cancel an in-progress wireline-codeplug write transaction. | — | ASCII_STOP_WC. Abort counterpart for the WC sequence; no commit, no reset. |
| 21632 | ` SET ADDR ISV [%s]` | RSS: | Set the ISV multicast address (codeplug write). | persists | Persistent network/voice-distribution config. No RF/reset, but mis-set multicast can break the voice path; effective after restart in most builds. |
| 21633 | ` SET ADDR SCM [%s]` | RSS: | Set the station-control multicast address (codeplug write). | persists | Persistent control-plane addressing. Mis-set can break site control. |
| 21702 | `SET MGR1 IP [%s]` | RSS: | Set the primary network-manager IP (codeplug/EEPROM write). | persists | Persistent. No RF/reset. Controls where the station phones home / accepts NM. |
| 21703 | `SET MGR2 IP [%s]` | RSS: | Set the secondary network-manager IP (codeplug/EEPROM write). | persists | Persistent. Same class as 21702. |
| 21704 | ` SET ADDR IP [%s]` | RSS: | Set the station IP address (codeplug/EEPROM write; leading-space variant). | persists | Same effect/hazard as 21022 (ASCII_SET_IP_ADDR). Takes effect after RESTART; drops current session. |
| 21705 | ` SET ADDR PHYS [%s]` | RSS: | Set the station physical/MAC address (leading-space variant). | persists | Same as 21023 (ASCII_SET_PHY_ADDR). |
| 21806 | ` SET TEST_TONE OFF` | RSS: | Turns off the injected wireline test tone. | — | No RF, no persist. Safe-direction cleanup for the SET TEST_TONE WL * commands. |
| 21854 | ` SET V52 ON` | RSS: | Enables the V.52 wireline loopback/test pattern. | — | Affects the wireline data path only, no RF/TX. Volatile. Disrupts normal wireline traffic while on; clear with SET V52 OFF. |
| 21855 | ` SET V52 OFF` | RSS: | Disables the V.52 wireline test pattern. | — | Restores normal wireline operation. No RF/TX. |
| 21951 | ` SETPASS [%s] [%s] [%s]` | ]-O | Set/change the service-access password (writes credential state). | persists | ASCII_SET_NEW_PASS. LOCKOUT RISK: a bad change can lock the fleet agent out of the station. Persists to NVM. Never automate without a recovery path. |
| 22009 | ` SET WL SQL NORMAL` | RSS: | Sets wireline squelch mode to NORMAL (carrier+coded squelch gating of wireline audio). | — | Wireline-side squelch mode; no TX. Changes which receive audio is gated to the wireline. |
| 22010 | ` SET WL SQL CSQ` | RSS: | Sets wireline squelch mode to CSQ (carrier squelch — passes any carrier). | — | Wireline-side squelch mode = carrier squelch; no TX. Loosens what is gated to the wireline. |
| 22066 | `SET TEST_TONE WL C1 1KHZ` | RSS: | Injects a 1 kHz test tone onto wireline line C1. | — | Wireline RX-path test-tone injection used during AL RXWL alignment. No RF/TX, transient. Clear with SET TEST_TONE OFF. |
| 22067 | `SET TEST_TONE WL C2 1KHZ` | RSS: | Injects a 1 kHz test tone onto wireline line C2. | — | Wireline test-tone injection on line C2. No RF; transient. Clear with SET TEST_TONE OFF. |
| 22068 | `SET TEST_TONE WL C1 LB` | RSS: | Injects the low-boost test tone onto wireline line C1. | — | Wireline test injection for low-boost cal. No RF; transient. |
| 22069 | `SET TEST_TONE WL C1 HB` | RSS: | Injects the high-boost test tone onto wireline line C1. | — | Wireline test injection for high-boost cal. No RF; transient. |
| 22070 | `SET TEST_TONE WL C1 ST` | RSS: | Injects the status/setting test tone onto wireline line C1. | — | Wireline test injection. No RF; transient. |
| 22300 | `SET SC_FAN ON` | RSS: | Forces the station-control cooling fan ON. No RF change, no reset. | — | ASCII_FAN_ON_KEY. Overrides thermostatic AUTO. Volatile control state; pair with SET SC_FAN AUTO to restore normal control. |
| 22301 | `SET SC_FAN AUTO` | RSS: | Returns the cooling fan to thermostatic AUTO control. No RF change, no reset. | — | ASCII_FAN_AUTO_KEY. Restores normal automatic fan control after SET SC_FAN ON. |

### rf-affecting
Alter live RF emission with **no** reset. `keys_tx` marks commands that actually put a carrier on the air (must be paired with a guaranteed DEKEY/OFF). Only `SET RPTR ON/OFF` and `SET TX PWR` are fleet verbs.

| ID | Send | Prompt | Effect | Flags | Notes |
|----|------|--------|--------|-------|-------|
| (fw) | `SET RPTR ON` | RSS: | Firmware-grammar command (NOT in the WinRSS table): instantly enables the repeater/TX path with NO station reset. Re-enables RF repeat path. | — | PREFERRED soft enable. Does not key a carrier itself; gates whether received/wireline traffic is repeated to air. Bench-verified firmware grammar; absent from AsciiCmdsRulesTable. Backs the fleet `repeater_on` verb. |
| (fw) | `SET RPTR OFF` | RSS: | Firmware-grammar command (NOT in the WinRSS table): instantly disables the repeater/TX path with NO station reset. PREFERRED soft off. | — | PREFERRED soft disable — avoids the 5-12s deferred reset and RSS-only lockout counter of SET STATION_DISABLE ON. Bench-verified firmware grammar; absent from AsciiCmdsRulesTable. Backs the fleet `repeater_off` verb. |
| 20219 | `FP CHN [%s]` | RAP: | RAP front-panel channel select; can retune the live RX/TX channel. | — | ASCII_SET_CHANNEL. Same live-retune risk as SET CHN CUR. No reset, no confirm, volatile. |
| 21202 | `FP SET IR_RPTR ENABLE` | RAP: | Enables the IntelliRepeater/repeat (channel) function live; no reset. | — | ASCII_CHANNEL_ENABLE_KEY. RAP front-panel toggle, no confirm/reset dialog. Drives channel state to ENABLED. Volatile front-panel state. |
| 21203 | `FP SET IR_RPTR DISABLE` | RAP: | Disables the IntelliRepeater/repeat (channel) function live; no reset. | — | ASCII_CHANNEL_DISABLE_KEY. Sets channel state DISABLED. Instant, no reset/confirm. Quiets the repeat path without rebooting (RAP equivalent of SET RPTR OFF). |
| 21204 | `FP ACC_DIS ON` | RAP: | Access-disable ON: blocks channel access live; channel shows ACCESS DISABLED. No reset. | — | ASCII_ACCESS_DISABLE_KEY. Instant, no reset/confirm, volatile. Screen-variant ' FP ACC_DIS ON' is 21350. (Verdict noted the 21350 variant should carry off_air=true for the disable direction; the 21204 base entry retains off_air=false as classified.) |
| 21205 | `FP ACC_DIS OFF` | RAP: | Access-disable OFF: restores channel access live. No reset. | — | ASCII_ACCESS_ENABLE_KEY. Clears ACCESS DISABLED. Instant, no reset/confirm, volatile. Screen-variant ' FP ACC_DIS OFF' is 21351. |
| 21206 | `RC SET PTT OFF` | RAP: | Remote-control PTT release: drops the transmitter keyed by RC SET PTT XMIT. | — | Safety counterpart to RC SET PTT XMIT (21207). Issue unconditionally after any PTT XMIT and on shutdown/timeout. |
| 21207 | `RC SET PTT XMIT` | RAP: | Remote-control PTT key: forces the station to transmit (RF carrier out) from RAP mode. Equivalent keying path to KEYUP. | keys_tx | HIGH RISK. Response is two blank spaces, not empty. Must be paired with RC SET PTT OFF (21206); a stuck PTT XMIT is a stuck transmitter. |
| 21350 | ` FP ACC_DIS ON` | RAP: | Screen-variant of FP ACC_DIS ON (leading space). Access-disable ON, live, no reset; takes the station out of normal channel service. | off_air | ASCII_SCREEN_SET_ACC_DIS_ON. CORRECTED BY ADVERSARIAL VERDICT (agree=false): off_air reconciled to TRUE — Access DISABLE removes the station from normal channel service ('ACCESS DISABLED' in red). Class stays rf-affecting (no reset hook, only a ~1s settle). Functionally identical to 21204 otherwise. |
| 21351 | ` FP ACC_DIS OFF` | RAP: | Screen-variant of FP ACC_DIS OFF (leading space). Access-disable OFF, live, no reset. | — | ASCII_SCREEN_SET_ACC_DIS_OFF. Functionally identical to 21205 (enable restores service). |
| 21452 | ` SET CHN CUR [%s]` | RSS: | Repoints the current codeplug channel; can retune the live RX/TX freq pair. | — | ASCII_SCREEN_SET_CHN_CUR. Switching the active channel changes the live RX/TX frequency pair -> rf-affecting (more-dangerous choice over config). Volatile pointer, no EEPROM write, no reset. Read-back via GET CHN CUR (21453). |
| 21476 | ` SET TDATA ON` | RSS: | Enables the TDATA transmit-data test pattern and keys the station ('Turn TDATA On and Keyup the Station'). | keys_tx | QuantarTdata KEYUP button keys/drives the transmitter with a low-speed-data test pattern. Must be cleared with SET TDATA OFF (21477). Requires Access Disable mode. |
| 21477 | ` SET TDATA OFF` | RSS: | Disables the TDATA transmit-data test pattern (stops the test modulation). | — | Cleanup that stops the TDATA modulation source; keying itself is via separate KEYUP/DEKEY. rf-affecting for symmetry; pair with SET TDATA ON. |
| 21560 | `RC SET PA TEST ON` | RAP: | Enters PA test mode and keys the PA ('PA TEST MODE ACTIVE'). Drives RF — into the antenna unless a dummy load is fitted. | keys_tx | HIGH RISK. Response is two blank spaces. In a fleet you cannot guarantee a dummy load, so treat as on-air keying. MUST be paired with RC SET PA TEST OFF (21561). |
| 21561 | `RC SET PA TEST OFF` | RAP: | Exits PA test mode and dekeys the PA, ending the RF emission started by RC SET PA TEST ON. | — | Safety counterpart to RC SET PA TEST ON. Issue unconditionally after the test and on error/shutdown. |
| 21602 | ` SET TX PWR [%s]` | RSS: | Changes forward TX power LIVE on the exciter/PA. Does not itself key the carrier but determines emitted power when keyed. | — | HIGH RISK: a bad value can drive the PA over rated/licensed power. Volatile setpoint (AL STNPWR SAVE persists calibration). Classed rf-affecting (more dangerous than config). Backs the fleet `set_power` verb (readback GET PA ON). |
| 21603 | ` KEYUP` | RSS: | Keys the transmitter: station emits RF carrier (used in power-output alignment to read forward power). | keys_tx | HIGH RISK. Puts a carrier on the configured TX frequency at the configured power into the antenna. MUST be paired with a guaranteed DEKEY (21606); a missed DEKEY = stuck transmitter. Never auto-invoke. |
| 21606 | ` DEKEY` | RSS: | Unkeys the transmitter, stopping RF emission started by KEYUP. | — | Safety counterpart to KEYUP. Issue unconditionally after any KEYUP, on error, and on agent shutdown / dead-man timeout. |
| 21607 | ` SET FREQ TX [%s]` | RSS: | Retunes the transmit frequency LIVE (test/override frequency). Governs where the carrier appears when keyed. | — | HIGHEST emission-compliance risk: can move the carrier off the licensed channel / out of band. Volatile override, not a codeplug write. Pair with SET FREQ TX 0 to clear. Never auto-invoke. |
| 21608 | ` SET FREQ TX 0` | RSS: | Clears the TX frequency override set by SET FREQ TX, returning the exciter to the codeplug channel transmit frequency. | — | Recovery/cleanup for SET FREQ TX. Still rf-affecting (changes emitted frequency). Always issue after any SET FREQ TX [hz] test. |
| 21617 | ` SET REF [%s]` | RSS: | Selects/sets the frequency reference source — changes the master frequency reference live. | — | Switching the reference source can break PLL lock and shift emitted frequency; rf-affecting (more dangerous than config). Does not key TX or reset by itself; volatile until a SAVE. |
| 21618 | ` SET REF INT` | RSS: | Selects the INTERNAL reference oscillator as the frequency reference. | — | Can cause a brief relock/frequency disturbance on a live station. rf-affecting. |
| 21619 | ` SET REF 5MHZ` | RSS: | Selects an external 5 MHz reference input. | — | Expects an external 5 MHz reference; if absent the station loses frequency lock. rf-affecting. |
| 21620 | ` SET REF 10MHZ` | RSS: | Selects an external 10 MHz reference input. | — | Expects an external 10 MHz reference; absence loses lock. rf-affecting. |
| 21621 | ` SET REF EXT` | RSS: | Selects EXTERNAL reference mode for the frequency reference. | — | Forces external reference; if no external ref is present the station drifts/unlocks. High-risk on a live unattended station. |
| 21851 | ` SET ASTRO_TONE [%s]` | RSS: | Selects/enables an ASTRO test tone/pattern — drives the transmit modulation path; the ASTRO test pattern is transmitted. | keys_tx | QuantarAstroPattern 'Select Pattern to Transmit' / 'Start Pattern Transmission' actively drives modulated RF out of the PA. Chosen rf-affecting/keys_tx=true. Clear with SET ASTRO_TONE OFF. |
| 21852 | ` SET ASTRO_TONE OFF` | RSS: | Turns off the ASTRO test tone/pattern (stops the test transmission). | — | 'Stop Pattern Transmission' -> 'No Test Patterns Active.' Safe-direction cleanup; rf-affecting for symmetry. |
| 22001-css | `SET REF_CAL [%s]` | CSS: | Sets the reference-oscillator calibration (warp) value live — shifts the master frequency reference. | — | CSS-mode REF_CAL set (table ID 22001, ASCII_SET_REF_CAL). Adjusts the frequency reference live; rf-affecting. Volatile until SET REF_CAL_SAVE (22002). ID 22001 is reused for AL SQ RD in RSS mode — disambiguated by CSS prompt (catalog id suffixed '-css' to keep ids unique). |
| 22123 | `AL LTO TEST_ON` | RSS: | Turns on the LTO (simulcast launch-time-offset) test pattern — transmits a launch-time test pattern over the air. | keys_tx | CORRECTED BY ADVERSARIAL VERDICT (agree=false): reclassified from config (no-RF) to rf-affecting with keys_tx=true. LTO is the simulcast Launch Time Offset; the only LTO-bearing screen (QuantarAstroSimulcastTestPattern) shows a live 'Current Transmit Frequency' and emits a simulcast test pattern. Default-to-more-dangerous. persists=false (SAVE persists). Clear with AL LTO TEST_OFF. |

### reset-causing
Take the station off-air. `off_air` is set on every row. `persists` marks the codeplug/firmware/disable-state writers. Only `RESET` and `SET STATION_DISABLE ON/OFF` are fleet verbs (admin + double-confirm + deferred-reset recovery).

| ID | Send | Prompt | Effect | Flags | Notes |
|----|------|--------|--------|-------|-------|
| 21024 | `RESTART` | RSS: | Reboot the station (warm restart) to apply stored changes; off-air during reboot. | off_air | Used by SetIpAddress.java after SET ADDR IP/PHYS ('This Operation Resets the Device', confirm 'Do you want to reset the device for the stored changes to take effect?'). RESTART itself writes no EEPROM. Counts toward the 10-resets-in-10-min RSS-only lockout. |
| 21352 | ` RESET` | RSS: | Reboots the station immediately; takes it off-air during boot. | off_air | ASCII_SCREEN_STATION_RESET. QuantarStatusPanel RESET button gated by confirm popup. Off-air for the full boot cycle (RESET_WAIT_TIME ~40s). Counts toward the 10-resets-in-10-min RSS-only lockout. Backs the fleet `reset` verb (double-confirm + reset-recovery, deferred_reset_s=40). |
| 21511 | ` NEW CP [%s]` | RSS: | Allocate/stage a fresh codeplug buffer for a subsequent WR CP + MOVE CP programming sequence. | persists,off_air | ASCII_NEW_CP. First step of codeplug reprogramming (NEW CP -> WR CP... -> MOVE CP). Begins a write transaction against NVM; the commit (MOVE CP) re-initializes the station. Treat the whole sequence as off-air/reset-causing; never fleet-automate. Abort with STOP CP. |
| 21512 | ` NEW WC [%s]` | RSS: | Allocate/stage a fresh wireline-codeplug buffer for a WR WC + MOVE WC sequence. | persists,off_air | ASCII_NEW_WC. Commit (MOVE WC) re-initializes wireline config. Off-air/reset-causing in aggregate; abort with STOP WC. |
| 21513 | ` WR CP [%s]` | RSS: | Write one S-record of codeplug data into the staged buffer created by NEW CP. | persists,off_air | ASCII_CP_WRITE. Part of NEW->WR->MOVE; mid-transaction the codeplug is inconsistent. Never automate piecemeal. |
| 21514 | ` WR WC [%s]` | RSS: | Write one S-record of wireline-codeplug data into the staged WC buffer. | persists,off_air | ASCII_WC_WRITE. Part of NEW WC -> WR WC -> MOVE WC. |
| 21515 | ` MOVE CP` | RSS: | Commit the staged codeplug image into active NVM, forcing the station to re-read/re-initialize from the new codeplug. | persists,off_air | ASCII_MOVE_CP. COMMIT step; triggers a station re-initialization (effectively a reset). HIGHEST RISK — a bad codeplug bricks RF service until reprogrammed. |
| 21516 | ` MOVE CP_XL [%s] [%s]` | RSS: | Commit an extended/large codeplug image (with date/time stamp args) and re-initialize the station. | persists,off_air | ASCII_MOVE_CP_XL. Same reset/off-air risk as MOVE CP. |
| 21517 | ` MOVE WC` | RSS: | Commit the staged wireline-codeplug into active NVM and re-initialize wireline config. | persists,off_air | ASCII_MOVE_WC. COMMIT step for wireline codeplug; off-air for the wireline service. |
| 21518 | ` RESET SITE` | RSS: | Reset the entire site (station + comparator/site context); off-air during reboot. | off_air | ASCII_SITE_RESET. Broader blast radius than single-station RESTART. Same off-air/lockout risk as RESET. Human-authorized only. |
| 21521 | ` MOVE WC_XL [%s] [%s]` | RSS: | Commit an extended/large wireline-codeplug image (date/time args) and re-initialize. | persists,off_air | ASCII_MOVE_WC_XL. Same risk as MOVE WC. |
| 21523 | ` CLEAR MCS` | RSS: | Clear/erase the MCS (memory configuration store). | persists,off_air | ASCII_CLEAR_MCS. Destructive NVM erase; the station must re-derive/re-init state afterward. Never automate. |
| 22051 | ` CHECK ID [%s]` | RSS: | Validate a firmware/software package ID against the device as the immediate precursor to SWDL flashing. | off_air | ASCII_CHECK_ID. In isolation a read-only ID compatibility check (writes nothing), BUT SwdlOperationHandler only ever issues it immediately before SWDL (22052). Classified with the firmware-download flow per default-to-more-dangerous; the off_air/reset risk comes from the SWDL it precedes. Do not invoke outside a controlled flash. |
| 22052 | ` SWDL [%s] [%s] SLIP [%s]` | RSS: | Enter software/firmware download (flash) mode: returns FLASH ME, puts the station into flash programming mode and reboots it. | persists,off_air | ASCII_SET_SWDL_MODE. After FLASH ME the handler waits up to 60s (checkSlipConnectionAfterReset) for the SLIP link to return. HIGHEST RISK — full firmware flash; bricks RF service for the duration and on failure. Never fleet-automate. |
| 22251 | ` SET STATION_DISABLE OFF` | RSS: | Re-enables the station AND triggers a full station reset; off-air during reset. | persists,off_air | ASCII_ENABLE_STATION_KEY. StationEnableDisable.java confirm 'You Have Chosen to Enable The Station. This Will Reset The Station.' — the ENABLE path ALSO resets. BENCH-VERIFIED deferred reset ~5-12s after the RSS: prompt; commands in that window are swallowed; treat link dead >=12s. Also the recovery command from RSS-only lockout. Backs the fleet `station_disable` verb (state=off). |
| 22252 | ` SET STATION_DISABLE ON` | RSS: | Disables the station AND triggers a full station reset; off-air. Disable state is persistent across the reset. | persists,off_air | ASCII_DISABLE_STATION_KEY. StationEnableDisable.java confirm 'You Have Chosen to Disable The Station. This Will Reset The Station.' BENCH-VERIFIED deferred reset ~5-12s after the RSS: prompt; swallow window; treat link dead >=12s. Counts toward the 10-resets-in-10-min RSS-only lockout. Backs the fleet `station_disable` verb (state=on); use repeater_off for routine quieting. |

### alignment
Calibration surface. **None are fleet verbs — bench-only.** `keys_tx` marks steps that key the transmitter; `persists` marks EEPROM/codeplug writers (the *_SAVE / SET EEP * / one-shot GO commits).

| ID | Send | Prompt | Effect | Flags | Notes |
|----|------|--------|--------|-------|-------|
| 21451 | ` AL RSSI [%s]` | RSS: | Performs RSSI calibration at the given unmodulated-RF input level (RX-side; requires an injected signal, does not key TX). Writes RSSI calibration. | persists | QuantarRssiCalibration. Calibrates the receiver's RSSI meter against an injected signal — no transmit. persists=true (writes cal). Never automate. |
| 21475 | ` AL TDATA GO` | RSS: | Performs/saves the TDATA (transmit data deviation) alignment. | persists | ASCII_SCREEN_AL_TDATA_SAVE; 'TDATA Calibration has been successfully saved'. Keying is done separately via SET TDATA ON; this GO finalizes/persists the cal. persists=true. |
| 21611 | ` AL PEND NOREF` | RSS: | Runs pending reference-netting alignment with NO external reference — KEYS THE TX and reports the measured TX frequency. | keys_tx | QuantarRefOscillatorFreq explicitly KEYUPs the station for this; produces RF. keys_tx=true. Never automate. |
| 21613 | ` AL PEND DN [%s]` | RSS: | Decrements the reference-oscillator warp/pending value by [n] (live frequency change). | — | Moves the frequency reference live while keyed (rf effect); the command itself does not key (KEYUP is separate). Volatile until AL PEND SAVE. |
| 21614 | ` AL PEND UP [%s]` | RSS: | Increments the reference-oscillator warp/pending value by [n] (live frequency change). | — | Moves the frequency reference live while keyed; command itself does not key. Volatile until AL PEND SAVE. |
| 21615 | ` AL PEND AUTO` | RSS: | AUTO-NET: automatically nets the reference oscillator against an external 5/10 MHz reference — KEYS THE TX during the measurement. | keys_tx | AUTO-NET (QuantarRefOscillatorFreq). Keys the station and adjusts the frequency reference. Volatile until AL PEND SAVE. |
| 21616 | ` AL PEND SAVE` | RSS: | Writes the netted reference/warp value to EEPROM. | persists | EEPROM write of the frequency-reference calibration. Never automate. |
| 21622 | ` AL PEND ABORT` | RSS: | Aborts the pending alignment and reverts to the saved warp value. | — | Cleanup/abort for the PEND session. Restores prior reference; does not key or persist. |
| 21624 | ` AL UHSO DN [%s]` | RSS: | Decrements the UHSO (reference oscillator) warp value by [n] — live frequency reference change. | — | Adjusts the master frequency reference live while keyed; command itself does not key. Volatile until AL UHSO SAVE. |
| 21625 | ` AL UHSO UP [%s]` | RSS: | Increments the UHSO warp value by [n] — live frequency reference change. | — | Adjusts the master frequency reference live while keyed. Volatile until AL UHSO SAVE. |
| 21626 | ` AL UHSO WARM` | RSS: | Puts UHSO into warm-up/stabilization for calibration (overrides the 7.5-min warm-up timer). | — | Oscillator warm-up step preceding warp adjustment. No key/persist. |
| 21627 | ` AL UHSO SAVE` | RSS: | Writes the UHSO warp value to EEPROM. | persists | EEPROM write of master oscillator calibration. Never automate. |
| 21751 | ` AL TXDEV WR [%s] [%s] [%s] [%s]` | RSS: | Writes four TX deviation-balance values (volatile working copy). | — | Alters TX deviation/modulation balance; affects emitted modulation when keyed. Volatile until AL TXDEV SAVE. |
| 21752 | ` AL TXDEV GO F1` | RSS: | Runs TX deviation alignment on Frequency 1 — KEYS THE TX, reports TX1 frequency. | keys_tx | 'Keyup the Station using Frequency 1.' Produces RF. keys_tx=true. |
| 21753 | ` AL TXDEV GO F2` | RSS: | Runs TX deviation alignment on Frequency 2 — KEYS THE TX, reports TX2 frequency. | keys_tx | Keys TX on Freq 2. |
| 21754 | ` AL TXDEV GO F3` | RSS: | Runs TX deviation alignment on Frequency 3 — KEYS THE TX, reports TX3 frequency. | keys_tx | Keys TX on Freq 3. |
| 21755 | ` AL TXDEV GO F4` | RSS: | Runs TX deviation alignment on Frequency 4 — KEYS THE TX, reports TX4 frequency. | keys_tx | Keys TX on Freq 4. |
| 21758 | ` SET EEP TXDEV -1` | RSS: | Directly decrements the TXDEV value stored in EEPROM by 1. | persists | Direct EEPROM write (no separate SAVE). Persistence-mutating; never automate. |
| 21760 | ` AL TXDEV SAVE` | RSS: | Writes the four TX deviation-balance values to EEPROM. | persists | EEPROM write of TX modulation calibration. Never automate. |
| 21800 | ` AL REFMOD UP [%s]` | RSS: | Increments reference-modulation (deviation balance) compensation by [n]. | — | Adjusted live while keyed (REFMOD F5/F6); command itself does not key. Volatile until AL REFMOD SAVE. |
| 21802 | ` AL REFMOD DN [%s]` | RSS: | Decrements reference-modulation compensation by [n]. | — | Volatile deviation-balance adjust; needs AL REFMOD SAVE to persist. |
| 21803 | ` AL REFMOD F5` | RSS: | REF MOD1 alignment at VCO1 — KEYS THE TX (10 Hz square wave) and reports VCO1 frequency. | keys_tx | 'Keyup the station and observe the recovered audio waveform.' Keys TX. keys_tx=true. |
| 21804 | ` AL REFMOD F6` | RSS: | REF MOD2 alignment at VCO2 (ASTRO Simulcast) — KEYS THE TX with 10 Hz square wave, reports VCO2 frequency. | keys_tx | REF MOD2 aligns ASTRO Simulcast; must use the 10 Hz square wave. Keys TX. keys_tx=true. |
| 21805 | ` AL REFMOD SAVE` | RSS: | Writes the reference-modulation compensation to EEPROM. | persists | EEPROM write. Never automate. |
| 21807 | ` SET EEP REFMOD -1` | RSS: | Directly decrements the REFMOD value stored in EEPROM by 1. | persists | Direct EEPROM write (no separate SAVE). Persistence-mutating; never automate. |
| 22002 | `SET REF_CAL_SAVE` | CSS: | Writes the reference-oscillator calibration (warp) value to EEPROM. | persists | CSS-mode (ASCII_AL_REF_SAVE). EEPROM write of the frequency-reference cal. Never automate. |
| 22003 | `SET REF_CAL_ABORT ` | CSS: | Aborts the reference-cal session and reverts to the saved warp value. | — | CSS-mode (ASCII_AL_REF_ABORT). Cleanup/revert. No persist, no TX. Trailing space in send string per the table. |
| 22005 | ` AL SQ WR 0` | RSS: | Forces receiver squelch fully OPEN (threshold 0) — receiver passes all noise/signal. | — | RX-side, does not key TX. Volatile until AL SQ SAVE. Opening squelch can pass noise into the live repeat path. |
| 22006 | ` AL SQ DN [%s]` | RSS: | Decrements receiver squelch threshold by [n] (looser). | — | Volatile; needs AL SQ SAVE to persist. Alters live RX squelch. |
| 22007 | ` AL SQ UP [%s]` | RSS: | Increments receiver squelch threshold by [n] (tighter). | — | Volatile; needs AL SQ SAVE to persist. Alters live RX squelch. |
| 22008 | ` AL SQ WR 127` | RSS: | Forces receiver squelch fully TIGHT (threshold 127) — receiver effectively muted. | — | RX-side. Volatile until AL SQ SAVE. Max-tight squelch can make the station deaf to weak signals. |
| 22011 | ` AL SQ SAVE` | RSS: | Writes the current squelch threshold to EEPROM/codeplug. | persists | EEPROM write (handleSquelchSave 'Squelch Alignment Has Been Successfully Saved'). Never automate. |
| 22060-go | `AL TXWL GO C1 5` | RSS: | Runs TX wireline line-1 alignment at level 5 — KEYS THE TX, performs and SAVES the calibration. | keys_tx,persists | Table id 22207. 'Press to save calibration values to the station.' Keys TX and writes EEPROM in one shot. keys_tx=true AND persists=true. (Catalog id suffixed '-go' to avoid colliding with AL RXWL C1 RD 1KHZ at table id 22060.) Never automate. |
| 22071 | `AL RXWL C1 WR 1KHZ [%s]` | RSS: | Writes RX wireline line-1 1 kHz gain cal value. | — | RX-side wireline audio gain cal; volatile until AL RXWL C1 SAVE. No TX. |
| 22072 | `AL RXWL C2 WR 1KHZ [%s]` | RSS: | Writes RX wireline line-2 1 kHz gain cal value. | — | RX-side; volatile until AL RXWL C2 SAVE. |
| 22073 | `AL RXWL C1 WR LB [%s]` | RSS: | Writes RX wireline line-1 low-boost cal value. | — | RX-side; volatile until SAVE. |
| 22074 | `AL RXWL C1 WR HB [%s]` | RSS: | Writes RX wireline line-1 high-boost cal value. | — | RX-side; volatile until SAVE. |
| 22075 | `AL RXWL C1 WR HBF [%s]` | RSS: | Writes RX wireline line-1 high-boost-frequency cal value. | — | RX-side; volatile until SAVE. |
| 22076 | `AL RXWL C1 WR ST [%s]` | RSS: | Writes RX wireline line-1 status/setting cal value. | — | RX-side; volatile until SAVE. |
| 22077 | `AL RXWL C1 SAVE` | RSS: | Writes RX wireline line-1 calibration set to EEPROM. | persists | EEPROM/codeplug write of RX wireline line-1 cal. Never automate. |
| 22078 | `AL RXWL C2 SAVE` | RSS: | Writes RX wireline line-2 calibration set to EEPROM. | persists | EEPROM/codeplug write of RX wireline line-2 cal. Never automate. |
| 22080 | `AL RXWL C1 WR AT [%s]` | RSS: | Writes RX wireline line-1 attenuation cal value. | — | RX-side; volatile until SAVE. |
| 22121 | `AL LTO WR  [%s]` | RSS: | Writes the line transmit / launch-time offset (LTO) working calibration value. | — | Volatile until AL LTO SAVE. No TX. Note the double space in the send string per the command table. |
| 22122 | `AL LTO TEST_OFF` | RSS: | Turns off the LTO test tone/measurement mode. | — | Cleanup/stop counterpart to AL LTO TEST_ON; no EEPROM write. |
| 22124 | `AL LTO SAVE` | RSS: | Writes the LTO calibration value to EEPROM. | persists | EEPROM write of line/launch-time-offset cal. Never automate. |
| 22125 | `AL LTO RESET` | RSS: | Resets the LTO calibration working value to default (NOT a station reset). | — | Despite the name, an alignment-value reset only — no reboot, no TX. To persist the default you would still need AL LTO SAVE. |
| 22203 | `AL TXWL WR_REF C1 [%s]` | RSS: | Stages TX wireline line-1 deviation reference value (volatile working copy). | — | Affects emitted deviation when later keyed by the GO step. Volatile; no TX and no EEPROM write at this step. |
| 22204 | `AL TXWL WR_REF C2 [%s]` | RSS: | Stages TX wireline line-2 deviation reference value (volatile working copy). | — | Volatile; affects deviation when later keyed by the GO step. |
| 22205 | `AL TXWL KEYUP 10` | RSS: | KEYS THE TX at the 10-level for TX wireline alignment (10s keyup duration). | keys_tx | QuantarTXWireline explicit KeyUp button. Produces RF. Pair with AL TXWL DEKEY (22206). |
| 22206 | `AL TXWL DEKEY` | RSS: | Unkeys the TX after wireline alignment. | — | Dekey for the TXWL keyup. Required cleanup after AL TXWL KEYUP 10. |
| 22208 | `AL TXWL GO C2 5` | RSS: | Runs TX wireline line-2 alignment at level 5 — KEYS THE TX, performs and SAVES the calibration. | keys_tx,persists | Table id 22208. Keys TX and writes EEPROM in one shot. keys_tx=true AND persists=true. Never automate. |

---

## Deferred reset (HARD REQUIREMENT — reproduces SPEC §5)

> **`SET STATION_DISABLE ON|OFF` (22252 / 22251) and `RESET` (21352) return their
> `RSS:` prompt FIRST, then the station reboots LATER.**
>
> * `SET STATION_DISABLE ON|OFF`: the reset is **deferred ~5–12 s** after the `RSS:`
>   prompt comes back (`deferred_reset_s: 12` in verbs.yaml). **Both** directions reset
>   — enabling the station resets it just like disabling it
>   (`StationEnableDisable.java`: "This Will Reset The Station" for *both* the Enable
>   and Disable confirmations). The disabled/enabled state survives the reset
>   (`persists: true`).
> * `RESET`: off-air for the full boot cycle, **up to ~40 s** (`deferred_reset_s: 40`,
>   the `RESET_WAIT_TIME` from `AsciiCmdsRulesTable`).
> * **Any command sent inside the deferred-reset window is silently swallowed** — the
>   station answers the prompt, then disappears. The agent must treat the link as dead
>   for `>= deferred_reset_s`.
> * **Lockout:** the firmware counts resets. **10 resets within 10 minutes** drops the
>   station into **RSS-only mode**, recoverable only by another **Station Enable**
>   (`SET STATION_DISABLE OFF`). `RESET`, `RESET SITE`, `RESTART`, and every
>   `STATION_DISABLE` toggle count toward this. Prefer the soft `SET RPTR OFF`
>   (rf-affecting, instant, **no** reset, **no** lockout count) for routine "stop
>   transmitting".
>
> **Agent reset-recovery sequence (`reset_recovery: true` verbs):**
> 1. Publish `event{kind:reset_begin}`; mark station `RESETTING`.
> 2. Send the verb's command; capture the `RSS:` reply.
> 3. Suppress the offline alert for `deferred_reset_s + grace`.
> 4. Sleep `deferred_reset_s`.
> 5. Poll for a **stable** prompt — it must answer twice ~3 s apart (the station
>    answers briefly, reboots, then comes back).
> 6. Re-enter RSS (`goto_root` → `PCTL -ECHO OFF` → `DORSS`).
> 7. `GET STATION_STATUS 4`, verify expected state; publish `event{kind:reset_complete}`
>    and a fresh `telemetry`.
> 8. Return `cmd/result{status:ok}` only after the station is verified back; all other
>    queued commands get `status:busy` while `RESETTING`.
