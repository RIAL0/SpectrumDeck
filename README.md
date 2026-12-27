![SpectrumDeck: shortwave, FM radio, airband, ships, sensors, aircraft and Wi-Fi](banner.png)

# SpectrumDeck

Preset-channel receiver for the ClockworkPi uConsole (CM4 or CM5), the Raspberry Pi 5, Linux computers with Debian's or Arch's packages, and the Mac, using an RTL-SDR or a HackRF One. That can be the SDR on the HackerGadgets AIO v2 board or one on USB. Pick a channel from a list and it plays. The spectrum, waterfall and meters need no setup. The tabs along the top find Wi-Fi, Bluetooth, LoRa mesh, APRS and sub-GHz devices, aircraft (ADS-B, voice and ACARS), ships (AIS) and satellites overhead, with maps that work offline. The Int.Rdo tab plays internet radio stations and tunes shared receivers around the world. Receive only: nothing in it transmits, except the ordinary Wi-Fi and Bluetooth scan requests the system sends.

**New here? Read the [user guide (PDF, 43 pages)](SpectrumDeck-user-guide.pdf).** It covers installing, the main screen, every tab, fixing problems and all the keys. The [wiki](https://github.com/RIAL0/SpectrumDeck/wiki) has the same, a page for each tab. What changed in each version is under [Releases](https://github.com/RIAL0/SpectrumDeck/releases).

## Why SpectrumDeck?

Most SDR apps are powerful, but they open with a wall of settings. If you're a curious listener rather than a radio engineer, it's easy to spend the evening adjusting options and chasing signals that lead nowhere.

SpectrumDeck starts from the other end: **what do you want to hear?**

- **Your lists come first.** Build lists of the channels that matter to you, pick one, and it plays.
- **Few settings.** The app chooses sensible ones for you, and the rest stay out of the way.
- **Less guessing.** Names on the spectrum tell you what a signal is likely to be.
- **One place for it all.** Planes, ships, satellites, sensors and more each have their own tab, in plain words.

It isn't meant to replace the big SDR programs. It's for spending less time setting up and more time listening.

![The main screen, with made-up signals](screenshot.png)

## SpectrumDeck Lite, for your pocket

[SpectrumDeck Lite](https://github.com/RIAL0/SpectrumDeckLite) is a separate, smaller app for the M5Stack CardputerZero, a pocket computer with its own keyboard and a small screen, with an RTL-SDR in its USB port. It plays the same kind of channel lists, and has a small spectrum and waterfall, scanning, recordings, planes and satellites on offline maps, APRS, sensors, Wi-Fi, Bluetooth, and LoRa with the Cap LoRa-1262. Like SpectrumDeck, it only receives.

| You have | Use |
|---|---|
| A uConsole, a Raspberry Pi 5, a Linux computer or a Mac | SpectrumDeck, on this page |
| A CardputerZero | [SpectrumDeck Lite](https://github.com/RIAL0/SpectrumDeckLite) |

Only SpectrumDeck has the HackRF One, ships (AIS), ACARS, pictures from satellites, band sweep, the Finder and internet radio.

## Install

On a Mac, go to [On a Mac](#on-a-mac). On the uConsole, a Pi or another Linux computer, in a terminal, as your normal user:

```bash
git clone https://github.com/RIAL0/SpectrumDeck.git
```
```bash
cd SpectrumDeck
```
```bash
./install.sh
```

Then start SpectrumDeck from the desktop menu, or run `~/.local/bin/spectrumdeck`. SpectrumDeck itself goes in your home folder, without sudo. Only missing programs need your password.

The installer looks for the programs it uses, shows what is missing and asks before it adds anything. DragonOS (Debian 13) already has them all. On Arch Linux it uses pacman, and names what only the AUR has: `python-sgp4` for the Satellites tab, `acarsdec` and `dumpvdl2`. To add them yourself on another Debian 13 system:

```bash
sudo apt install git python3-numpy python3-scipy python3-pyqt6 qt6-svg-plugins librtlsdr0 libpulse0 network-manager python3-dbus python3-lgpio python3-cryptography python3-sgp4 multimon-ng rtl-433 hackrf ffmpeg
```

| Package | Needed for |
|---|---|
| numpy, scipy, pyqt6, librtlsdr0, libpulse0 | the app itself |
| network-manager, python3-dbus | Wi-Fi and Bluetooth tabs |
| python3-lgpio (from Raspberry Pi's own packages), python3-cryptography | LoRa tab, only with the AIO v2 board |
| python3-sgp4 | Satellites tab |
| multimon-ng, rtl-433 | APRS, Sub-GHz and Finder tabs |
| hackrf | only with a HackRF One |
| `acarsdec`, `dumpvdl2` | ACARS in the ADS-B tab. Debian doesn't have them, so build them from their own projects |

If one is missing, the tab that needs it says so and the rest keeps working.

| To | Run, in the SpectrumDeck folder |
|---|---|
| update | `git pull`, then `./install.sh`. Your lists and settings are kept |
| test | `./run-tests.sh` |
| remove | `./uninstall.sh`. Your lists, settings, maps and history are kept |

### On a Mac

There is no ready-made download: a script makes the app on your own Mac. You need [Homebrew](https://brew.sh). In Terminal:

```bash
git clone https://github.com/RIAL0/SpectrumDeck.git
```
```bash
cd SpectrumDeck
```
```bash
mac/make-app.sh --install
```

If programs are missing, it stops and shows the `brew install` line that adds them. Run that line, then the last command again. SpectrumDeck then sits in the Applications folder inside your home folder. Open it from there.

- **Permissions:** macOS asks for Location the first time you use the Wi-Fi tab, because it only shows network names to apps that have it, and for Bluetooth in the BT tab. SpectrumDeck never needs the microphone.
- **Update:** `git pull`, then `mac/make-app.sh --install`. Your lists and settings are kept.
- **Remove:** drag SpectrumDeck to the Trash.
- **Not on a Mac:** LoRa, monitor mode, and Wi-Fi adapters on USB. Plug the SDR straight into the Mac if you can.

## Tested hardware

**HackerGadgets AIO v2 board**

| Part | Used for | Received in tests | Limits |
|---|---|---|---|
| Internal SDR (RTL2832U + R860) | every radio tab, 0.1 to 1766 MHz | FM broadcast, ADS-B aircraft, ACARS messages, pager transmitters, steady airband signals | no gain control below 24 MHz, and no HF station identified yet |
| LoRa radio (SX1262) | LoRa mesh tab | a MeshCore message on 916.575 MHz | Meshtastic not received yet |
| GPS receiver | GPS tab, and distances on the maps | a 3D fix outdoors | needs a view of the sky |

**Other SDRs, on USB**

| SDR | Range in SpectrumDeck | Received in tests | Limits |
|---|---|---|---|
| RTL-SDR Blog V4 (RTL2832U + R828D) | 0.5 to 1766 MHz | medium wave stations, ADS-B aircraft | only noise on short wave so far |
| HackerGadgets Mini RTL-SDR (RTL2832U + R860) | 0.1 to 1766 MHz | FM broadcast, ADS-B aircraft | no gain control below 24 MHz, and no HF station identified yet |
| NESDR Nano 3 (RTL2832U + R820T2) | 24 to 1766 MHz (made for 25 to 1750) | FM broadcast, ACARS messages, a steady airband signal | the one tested gives only its chip's name: see `usb_sdr_name` under Other RTL-SDR dongles. ADS-B, ships, pagers and sensors: nothing heard in one short test each, indoors after midnight |
| HackRF One r10+ with PortaPack H4M | 1 MHz to 6 GHz | FM broadcast, a steady airband signal | short tests only, nothing above 132 MHz tried |

Supported but not tested: RTL-SDR Blog V3, other NESDR models and other RTL2832U dongles, and other HackRF One versions.

**Wi-Fi and Bluetooth**

| Adapter | Wi-Fi tab | Bluetooth tab | Monitor mode in SpectrumDeck |
|---|---|---|---|
| uConsole CM5, built in | works | works | no, its driver doesn't offer it |
| AC1200 USB card (MediaTek MT7921AUN) | works | works | works |
| TP-Link Archer T2UB Nano (AC600, USB, Realtek RTL8821CU) | works | works | works |

**Computer**

| Computer | State |
|---|---|
| uConsole with a CM5 | tested, on DragonOS (Debian 13) |
| Raspberry Pi 5 | tested, on Parrot 7.5 (MATE desktop) with an RTL-SDR Blog V4, a NESDR Nano 3 and a HackerGadgets Mini, one at a time. The LoRa tab is hidden, because it needs the AIO v2 board |
| MacBook Pro with Omarchy (Arch Linux, Hyprland) | tested, with a HackerGadgets Mini and the AC1200 USB card. No LoRa tab |
| MacBook Air M4, macOS 27.3 | tested, with a HackerGadgets Mini. The Wi-Fi and BT tabs are simpler, and there is no LoRa tab or monitor mode |
| uConsole with a CM4 | should work, not tested. The code picks the right GPIO chip and GPS port for it. It is slower, so the Finder and 2.4 MHz width may drop samples |

Only the LoRa mesh and GPS tabs need the AIO v2. The radio tabs work with any SDR above, and Wi-Fi and Bluetooth need only an adapter. The Satellites tab needs no radio at all to show what is overhead: without a GPS, type your position in or pick a city.

## What it does

| Part | Behaviour |
|---|---|
| Channel lists | CSV files: CHIRP, a radio CPS export or a plain frequency table, grouped by band. About 17 show at once, one line each: a star to make a favourite, name, frequency, mode, and a thin live level bar for the ones inside the visible span |
| Receiver | 100 kHz to 1766 MHz with the internal SDR. NFM, FM, WFM (mono), AM, DSB, USB, LSB, CW. The mode comes from the list. FM broadcast is always WFM and 108 to 137 MHz is AM |
| HF | Below 24 MHz the internal SDR samples the antenna directly (RTL2832U Q input). There is no gain control there, and it needs an HF antenna |
| Beside the frequency | the channel's name and list, mode, band and tuning step, then what the app does by itself for this channel: the gain in use, the noise level, whether squelch is used, and more when it applies |
| Setup | `Shift+S` opens one window for the rest: the SDR, alerts, lists, files, logbook, propagation, antennas, a radio guide, colours, system readings and backups. See [Setup](#setup) |
| Other SDRs | `O` switches to a USB RTL-SDR (Blog V4, V3, NESDR, HackerGadgets mini and so on) or a HackRF One (1 MHz to 6 GHz) |
| Spectrum and waterfall | 1.2 or 2.4 MHz wide, zoom to 500, 200 or 50 kHz, click to tune, drag to move along the band. Colour follows strength above the noise. The droop an RTL-SDR's own filter causes at both edges is evened out in the picture; readings are not changed |
| Meters | Signal above noise, frequency error, deviation or AM depth, CTCSS tone, converter load, the sound as moving bars (low sounds left, high right), and a box with whether the weather helps this frequency, the best antenna for it, how often, how long and how well the channel was heard, and what the SDR is doing. Mode, band and step are beside the frequency |
| Scanner | Measures all the channels in one span at once, stops on a signal, moves on 2 s after it drops (6 s on broadcast stations). Next moves on now, Skip leaves the channel out until the scan restarts |
| Recording | What you hear (WAV, one file per channel, silence left out), or the raw signal (SigMF, about 140 MB a minute). Stops with 2 GB of disk left |
| Internet radio | The Int.Rdo tab (`` ` ``) needs no SDR: shared KiwiSDR and OpenWebRX receivers that you tune yourself, and ordinary stations by country or name |
| Radio on/off | `P` switches the SDR and its power rail off and on. SpectrumDeck also turns the rail on at start if needed, and leaves it as it found it |

Levels are in dBFS and are not calibrated to dBm.

## Channel lists

Lists are CSV files in `~/.config/spectrumdeck/channels/`, one per list. A number at the start of the file name sets the order and is not shown. Everything can be done in the app with `L`: import, export, open, remove, earlier versions. `E` edits the channels of a list, and a channel can keep its own bandwidth and squelch.

To edit in bulk: Export, change the file in a spreadsheet, save it as CSV, Import it and choose the list to replace. The old version goes to `~/.config/spectrumdeck/backups/`, and shows under Old ones. A file saved straight into the channels folder is picked up within a few seconds.

Columns are found by the names in the first row. Order doesn't matter and unknown columns are ignored, but they are kept when SpectrumDeck edits a file, so an export can go back into the radio's software.

| Format | Needed | Also used |
|---|---|---|
| Radio CPS export | `RX Freq[MHZ]` | `Name`, `Demode`, `Band`, `ScanList`, `TX Freq[MHZ]`, `QT Encode`, `QT Decode` and their types |
| CHIRP | `Frequency` | `Name`, `Mode`, `Comment`, `TStep`, `Skip`, `Duplex`, `Offset`, `Tone`, `rToneFreq`, `cToneFreq`, `DtcsCode` |
| Plain table | `Frequency (MHz)` | `Name`, `Demod`, `Area / type`, `List`, `Skip` |

A CPS file also adds the radio's own scan lists as "Scan 1", "Scan 2" and so on, and the `List` column of a plain table does the same (LW, MW and SW become Long, Medium and Short wave). Comma or semicolon separators both work. DMR and other digital voice modes are not decoded.

Lists included:

The lists are for Melbourne and Victoria, Australia, and one is for the rest of the country. Elsewhere, import your own. No frequency is in two of the Victorian lists.

- `00 SpectrumDeck list.csv`: two-way radio, airband, marine, CB and amateur repeaters, in radio CPS format, trimmed for listening. Channels that only carry data are removed, duplicates merged, marine 68, 69, 71 and 74 added. Also rail, community radio, amateur calling channels and FM satellites. An optional last column, Comment, says what a channel is.
- `05 Additional channels.csv`: long wave navigation beacons, AM radio in Victoria and further away, and short wave. Beacons send a slow Morse identifier. Scans pass over the "band start" markers.
- `10 Melbourne FM.csv`: 33 stations from Wikipedia's Melbourne list. Find FM (in Lists) writes what your antenna actually picks up to its own list.
- `15 CFA fireground.csv`: 14 analogue fireground channels around Melbourne, from RadioReference. They are short range, only busy at an incident, and may have been retired.
- `20 More HF channels.csv`: more Melbourne AM, RNZ Pacific, VKS737, HF aircraft, marine distress, time signals, amateur voice. Shortwave users change frequency with the time of day and season. The aircraft entries come from an old list, and those marked "not verified" have no current source.
- `30 Signals.csv`: LoRa, APRS, sub-GHz, ADS-B, ACARS, AIS, Wi-Fi and Bluetooth frequencies. On one of these, `B` opens the matching decoder. Scans pass over them.
- `40 Finder.csv`: the frequencies of the Finder tab, for listening by hand. The comment says which ones are not confirmed for Australia or come from hobby sources.
- `50 Rest of Australia.csv`: airband and amateur repeaters in every other state and territory, about 550 channels, each state in groups of its own. They are out of reach from Victoria, so All lists, the ATC scan and the names of signals leave them out. Open the list, or pick a group in the ATC menu, to use them.

## Tabs

The row at the top switches between the main screen and the tabs below. Each tab shows its key: `F1` to `F12`, `` ` `` for Int.Rdo, and `Esc` for the main screen. `Y` and `U` go to the tab on the left and on the right. `B` opens the tab that decodes the current channel, or the last one you used, and comes back. Click a table row, or move through the table with Up and Down, to see everything known about it. On maps, a plane or a satellite marks each aircraft or satellite; an aircraft that hasn't sent its heading is a dot. Finder, ADS-B, ATC, AIS and Satellites keep that box open and pick the first row by themselves. Clicking something on a map picks it in the table. The Signal column in the Wi-Fi and Bluetooth tables is coloured by strength, from green (strong) through yellow and orange to red (weak).

| Tab | Uses | Shows |
|---|---|---|
| Int.Rdo | the internet, no SDR | other people's receivers around the world, with their spectrum and sound, and ordinary internet radio stations. See below |
| Wi-Fi | built-in Wi-Fi, a USB adapter such as the AC1200 card (2.4, 5 and 6 GHz), or both together | access points: channel, width, signal, security, speed, maker |
| Wi-Fi, Monitor mode | a USB Wi-Fi adapter whose driver supports it | also the devices on each network (listed first), what networks they look for, the names of hidden networks when a device joins one, frame counts, Wi-Fi generation, load, uptime. Record capture (`R`) saves what it hears for Wireshark |
| Bluetooth | built-in Bluetooth, a USB adapter's own, or both together | devices: what they probably are, maker, signal, address type, services, beacon and battery data |
| LoRa mesh | the AIO v2's SX1262, plus the SDR for the waterfall | Meshtastic (ANZ) and MeshCore (Victoria and other Australian settings) packets. Messages on Meshtastic's default channel and MeshCore's Public channel are readable, and so are MeshCore adverts. They stay in the list after you close the app |
| APRS | SDR and `multimon-ng` | packets on 145.175 MHz, or from the space station and other satellites on 145.825 MHz while they pass over. The Message column says in plain words what each one holds: a message, a comment, the weather or a speed. Stations that send their position are on the map. `D`, Enter or a double-click shows everything, with the packet as it was sent. They stay in the list after you close the app |
| Sub-GHz | SDR and `rtl_433` | sensors, remotes, meters around 315, 433, 868 and 915 MHz. Signals `rtl_433` doesn't know are listed too, with their timing and, where possible, their bits. A constant stream of meaningless pieces, such as from a mobile network next to the band, goes into one line, "Probably interference". Car remotes with a long wake-up signal are recognised as such, without the make Decodes a 1.2 MHz window; drag, or Left / Right, moves it |
| Finder | SDR, `rtl_433` | names and decodes weather balloons, distress beacons, pager transmitters, tyre sensors, and power, gas and water meters. See below |
| Band sweep | the SDR stepping across a band wider than it can see at once, or `hackrf_sweep` above 1766 MHz | a whole band, and a list that follows each signal: strength now and at best, width, how often it is on air, its pattern (steady, comes and goes), when it was heard, what is normally there in Australia, and its name if it is in your lists. Five or more steady signals at one even spacing are marked as probable interference, because the uConsole's own electronics look like that. Signals that stop stay in the list. Double-click one to listen. Enter opens the details of the picked one, and closes them |
| ADS-B | SDR at 1090 MHz | aircraft: flight, from and to, the flag of the airline's country (or of the country the aircraft is registered in, when it has no known airline), the airline's logo, airline, registration (Australian aircraft), altitude in metres, speed in km/h, heading, squawk, and a map of positions. `D` shows a photo and facts of the picked aircraft, and `M` its route on a map. See Flight routes and Details below |
| ADS-B, Show ACARS | SDR around 131.6 and 137 MHz, `acarsdec`, `dumpvdl2` | text messages between aircraft and their companies. One SDR can't hear these and 1090 MHz at once, so the button switches between them |
| ATC | SDR | scans the airband voice channels in your lists, plays them and logs each transmission. Moves on from anything that lasts over 30 s, and passes over steady signals without a voice (usually interference from electronics) for 5 minutes at a time. A green speaker marks the transmission you are hearing. Each row also shows the place, what the channel is used for, how many times it was heard, and the pause before the transmission. |
| AIS | SDR at 162 MHz | ships: name, type, speed, course, destination, and a map of positions |
| GPS | the AIO v2's GPS receiver, on `/dev/ttyAMA0` (CM5) or `/dev/serial0` (CM4) | position, altitude, speed, accuracy, grid square, a map, every satellite it hears with its signal, height and speed over time, distance travelled, sunrise and sunset |
| Satellites | your position, and orbits from the internet | what is overhead now, moving along its track, on a sky view and a map: height, direction, next pass, distance, whether it is sunlit, and its radio frequencies |

### Pictures

Click one to see it full size. The networks, devices, signals, aircraft, ships, positions and messages in them are made up. The satellites are real.

<table>
<tr>
<td width="50%"><b>Wi-Fi</b><br><a href="screenshot-wifi.png"><img src="screenshot-wifi.png" alt="Wi-Fi" width="400"></a></td>
<td width="50%"><b>Wi-Fi, monitor mode</b><br><a href="screenshot-monitor.png"><img src="screenshot-monitor.png" alt="Wi-Fi, monitor mode" width="400"></a></td>
</tr>
<tr>
<td width="50%"><b>BT: Bluetooth</b><br><a href="screenshot-bt.png"><img src="screenshot-bt.png" alt="BT: Bluetooth" width="400"></a></td>
<td width="50%"><b>ADS-B: aircraft on an offline map</b><br><a href="screenshot-map.png"><img src="screenshot-map.png" alt="ADS-B: aircraft on an offline map" width="400"></a></td>
</tr>
<tr>
<td width="50%"><b>ADS-B, showing ACARS messages</b><br><a href="screenshot-acars.png"><img src="screenshot-acars.png" alt="ADS-B, showing ACARS messages" width="400"></a></td>
<td width="50%"><b>ATC: airband voice</b><br><a href="screenshot-atc.png"><img src="screenshot-atc.png" alt="ATC: airband voice" width="400"></a></td>
</tr>
<tr>
<td width="50%"><b>AIS: ships</b><br><a href="screenshot-ais.png"><img src="screenshot-ais.png" alt="AIS: ships" width="400"></a></td>
<td width="50%"><b>Satellites, seen from the middle of Sydney</b><br><a href="screenshot-satellites.png"><img src="screenshot-satellites.png" alt="Satellites, seen from the middle of Sydney" width="400"></a></td>
</tr>
<tr>
<td width="50%"><b>GPS</b><br><a href="screenshot-gps.png"><img src="screenshot-gps.png" alt="GPS" width="400"></a></td>
<td width="50%"><b>Sub-GHz: sensors and remotes</b><br><a href="screenshot-subghz.png"><img src="screenshot-subghz.png" alt="Sub-GHz: sensors and remotes" width="400"></a></td>
</tr>
<tr>
<td width="50%"><b>Band sweep</b><br><a href="screenshot-sweep.png"><img src="screenshot-sweep.png" alt="Band sweep" width="400"></a></td>
<td width="50%"><b>APRS</b><br><a href="screenshot-aprs.png"><img src="screenshot-aprs.png" alt="APRS" width="400"></a></td>
</tr>
<tr>
<td width="50%"><b>LoRa mesh</b><br><a href="screenshot-lora.png"><img src="screenshot-lora.png" alt="LoRa mesh" width="400"></a></td>
<td width="50%"><b>ADS-B: the route of a flight</b><br><a href="screenshot-route.png"><img src="screenshot-route.png" alt="ADS-B: the route of a flight" width="400"></a></td>
</tr>
</table>

The Int.Rdo and Finder tabs have their pictures further down.

### Finder

These signals are spread from 29 to 450 MHz and one SDR sees about 1 MHz, so the Finder takes turns. A full round takes about 3 minutes, and it stays longer where it hears something. The line at the bottom says where it is listening now. Pick one kind of signal in the menu, or press Stay here, to miss less. `N` moves on. Double-click a row to listen to it.

| Signal | Where it listens | What you get | Tested with |
|---|---|---|---|
| Tyre sensors | 433.92 and 315 MHz | pressure, temperature, battery and ID, for every tyre sensor `rtl_433` knows. It can't tell which wheel or which car | signals made for the test, one Toyota type |
| Home power monitors | 433.92 MHz | power or current, for the clamp-on kinds `rtl_433` knows, such as Current Cost, Efergy and Clipsal Cent-a-meter | nothing received yet |
| Water, gas and power meters | 916.5 MHz, 1 MHz wide | meter number and reading, for the kinds `rtl_433` knows: Itron ERT, Neptune, Badger, Landis+Gyr Gridstream and others | signals made for the test, one ERT water meter |
| Weather balloons | 400.15 to 406 MHz | Vaisala RS41: serial, height, climb, position, temperature, humidity | a published recording of a real balloon; position and temperature only with signals made for the test |
| Distress beacons | 406.0 to 406.1 MHz | EPIRB, ELT and PLB: ID, country, position, and whether it is a self-test | signals made for the test |
| Homing tones | 121.5 and 243 MHz | the sweeping tone of a beacon, which carries no name | signals made for the test |
| Pagers | 148.03 to 150.03, 450.325, 450.375, 29.7 to 30 MHz | speed, the number of each pager called, and the kind and length of the message. What it says is not decoded: it is other people's, often medical | real transmitters around 148 MHz, 512 bits a second |

There is no official public list of these frequencies for Australia. The balloon frequencies come from hobby trackers, most of the pager ones from hobby lists, and the ADS-B tab's 131.725, 131.85 and 136.9 to 136.95 MHz from an Asia-Pacific list that doesn't say which countries use them.

**Tyres.** Many sensors only send while the car is moving, and some cars have none and work out low pressure from wheel speed.

**Meters.** These decoders are mostly for American meters, and I have not confirmed that any are used in Australia. Many Victorian power meters use a frequency-hopping network that SpectrumDeck is not made to read.

**Beacons.** A real alert says ACTIVE. Beacons send about every 50 seconds, so choose Distress beacons in the menu to be sure of catching one.

![The Finder tab, with made-up signals](screenshot-finder.png)

### Aircraft on the map

An aircraft that sends nothing for two minutes leaves the map. It stays in the list for ten.

### Flight routes

Aircraft don't send where they come from or go to. Get routes, in the ADS-B tab, downloads a list of over 600,000 flights (about 6 MB, with the airline logos about 9 MB, from [Virtual Radar Server's standing data](https://github.com/vradarserver/standing-data), public domain). After that it works without internet, and nobody learns which aircraft you hear. Hobbyists collect the list, so some flights are missing or out of date. A flight with stops shows its first and last airport in the table, and the stops in the details. Flight names that end in letters often aren't the ticket number, and many of those are not in the list.

Pick an aircraft and press Route, or `M`, to see its flight on a map with the aircraft moving along it. The map opens around the aircraft and the airport it is near, and says if it is arriving, has just left or is only passing over. `W` shows the whole route, and goes back. The line is the shortest way between the airports, not the exact path flown, and your own position is never on this map. If your list is from before this window was added, press Update routes once to get the airport positions.

![The route of a flight on a map](screenshot-route.png)

### Flags, logos and icons

Small pictures in the lists show at a glance what you hear. They are for the screen only, so Save table leaves them out. A click on their header sorts by them. A blank means the app doesn't know.

| Tab | Picture | What it is based on |
|---|---|---|
| ADS-B, ACARS | flag and logo of the airline | the callsign, or the flight number in the message. The aircraft itself can be registered elsewhere. In ADS-B, one without a known airline has the flag of the country it is registered in, which its ICAO address tells |
| ADS-B | type of aircraft: big (wide body), medium (small jets to a 737), small, helicopter, glider, balloon or drone | the Australian register for Australian aircraft, otherwise what the aircraft sends. Not all do |
| AIS | flag of the country the ship is registered in | the first digits of its MMSI number |
| AIS | kind of ship: cargo, tanker, passenger, sailing, fishing, tug or work boat, motorboat, rescue or police, navy | the type the ship sends |
| Satellites | flag of the owner. A globe for what several countries share, and the EU flag for Europe's agencies | CelesTrak's satellite catalogue |
| GPS | flag of the navigation system | GPS, GLONASS, Galileo and so on |
| Int.Rdo, stations | flag of the country | the directory of stations |
| Int.Rdo, receivers | flag of the country | the receiver's position. Close to a border it can be the neighbour's |
| Wi-Fi | router, printer, TV, phone and others | a guess from the name and maker. A router unless something says otherwise |
| BT | headphones, watch, tag, computer and others | what the device says it is, or else its name |
| ATC | tower, radar, weather, pilots among themselves (CTAF), and red for the emergency frequency | the channel's name in your list |
| Sub-GHz | thermometer, weather, remote, car (tyre sensor), doorbell, alarm, meters and others | the device's name and what it measures |

The flags come from [flag-icons](https://github.com/lipis/flag-icons) (MIT licence) and nearly all the icons from [Lucide](https://lucide.dev) (ISC licence). They come with the app. The countries of airlines and ships come from [Wikidata](https://www.wikidata.org) (CC0), and the borders that tell where a receiver is from [Natural Earth](https://www.naturalearthdata.com) (public domain). The types of Australian aircraft are worked out from the [Civil Aviation Safety Authority](https://www.casa.gov.au)'s aircraft register ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)): only the registration, class, maker, model, engine and year come with the app, no owners.

Aircraft and ships have the same drawings on the map. An aircraft of unknown type is a normal plane there, and a ship of unknown type is a dot.

The Logo column appears once you have pressed Get routes or Update routes, which also downloads the logos of over 200 airlines from [Soaring Symbols](https://github.com/soaring-symbols/soaring-symbols). They then work without internet. The logos are trademarks of the airlines. They only help you tell flights apart, are not in this repository, and are not covered by its licence. Drawing them needs the package `qt6-svg-plugins`, which most systems with Qt 6 already have.

### Details of an aircraft, ship or satellite

Pick one and press Details (`D`), or click the box on the right. The window shows a picture, a small map, facts, how many times you have detected it, and what it is doing now. Click the picture (`P`) or the map (`M`) to see it large; for an aircraft the map is its route. In the other tabs Details shows the same as the box, larger. `T` adds your comment.

The pictures and facts need internet, and the app asks only when you open the window, because the site then sees what you look at. Nothing is saved. They come from:

| What | Source |
|---|---|
| Aircraft photo | [Airport-Data.com](https://airport-data.com), where plane spotters share their pictures. The photographer is named |
| Aircraft facts | the [Civil Aviation Safety Authority](https://www.casa.gov.au)'s register for Australian aircraft (comes with the app), and [adsbdb](https://www.adsbdb.com) for the others |
| Ships | [Wikidata](https://www.wikidata.org) and [Wikimedia Commons](https://commons.wikimedia.org). Mostly larger ships are in there |
| Satellites | [SatNOGS DB](https://db.satnogs.org) (CC BY-SA 4.0), then Wikidata and Wikimedia Commons |

An aircraft that sends nothing for two minutes leaves the map, and the list after ten.

### Int.Rdo: internet radio

![The Int.Rdo tab, with made-up receivers](screenshot-int-rdo.png)

![Playing a station, with an equaliser. The stations are made up](screenshot-stations.png)

This tab needs an internet connection, but no SDR and no antenna. `S` changes between its two lists. In both, double-click a row, or pick it and press Enter, to listen. `/` finds one by name, and `R` records what you hear.

**Receivers** are other people's radios around the world, which you tune yourself. The list has more than 1,200, on a map and by distance.

| Type | Covers | In SpectrumDeck |
|---|---|---|
| [KiwiSDR](http://kiwisdr.com) | about 10 kHz to 30 MHz | spectrum, sound and tuning, with a menu of broadcast and amateur bands |
| [OpenWebRX](https://www.openwebrx.de) | what its owner chose, often VHF and UHF | spectrum, sound and tuning. The Band button has the owner's choices. Picking one changes it for everyone who listens to that radio at the time |
| [WebSDR](http://www.websdr.org) | what its owner chose | opens in your browser, because it has no way in for apps |

- The list comes from [Receiverbook](https://www.receiverbook.de). It is downloaded the first time you open the tab, and again only when you choose that under More.
- The receivers belong to other people. SpectrumDeck says that it is an app, uses one receiver at a time, and lets go of it when you leave the tab. Owners choose who they let in, and some set a time limit, a password or no recording. If one says no, try another.
- A receiver's owner can see your internet address, as any website can. Your position is never sent: the distances are worked out on your computer.
- The way to talk to a KiwiSDR was learned from [kiwiclient](https://github.com/jks-prv/kiwiclient), and to an OpenWebRX receiver from [its source code](https://github.com/jketterl/openwebrx).

**Stations** are ordinary radio stations that also send on the internet. Pick a country in the menu. The list comes from [radio-browser.info](https://www.radio-browser.info), a free directory kept by volunteers, which counts each time a station is played. FFmpeg plays them.

**More** opens other places to listen in your browser: LiveATC, the Moorabbin Airport channels from Tristar Aviation, Broadcastify, WebSDR and DXZone's catalogue. LiveATC and Broadcastify don't allow other apps to play their sound. **More** also has Hide your place on the map.

Volume and mute are in a box under the details, here and in the ATC tab. It is one volume for the whole app, the same as on Main.

### Offline maps

The ADS-B, AIS, APRS, GPS, Satellites and Int.Rdo tabs have a map. Press Maps on it, pick a place and an area, press Check size, then Download. After that the map needs no internet. Download as many areas as you like; the most detailed one is used wherever it reaches.

| Area | Detail | Size around Melbourne |
|---|---|---|
| Town, 30 km around | all streets | 28 MB |
| Region, 150 km around | main roads | 8 MB |
| State, 500 km around | highways | 9 MB |
| Country, 2500 km around | outlines and cities | 5 MB |
| World | outlines | 15 MB |

Drag to move, scroll or + and - to zoom. Fit shows everything again, and Wide hides the panel beside the map. Maps are kept in `~/.local/share/spectrumdeck-maps/`. They come from the [Protomaps](https://protomaps.com) build of [OpenStreetMap](https://www.openstreetmap.org/copyright) (© OpenStreetMap contributors, ODbL). Only the tiles for your area are fetched, when you ask, so that server can see roughly which area you chose.

### GPS and your position

The GPS needs a view of the sky and can take a few minutes the first time. The GPS tab switches the receiver on if it is off, and closing SpectrumDeck switches it back off. The ADS-B and AIS tabs use it only if it is already on, to show you on the map and how far away things are. Indoors, use Set place to pick a city or type a position. The last position is saved in `settings.json` on your computer and is not sent anywhere.

Hide place (under More in the Int.Rdo tab) takes your position, distances and the map around you off the screen, for screenshots. Save track writes the trip as a GPX file and offers to leave out the first and last 500 m. Saved tables from these tabs can give away where you are, and SpectrumDeck says so when it saves one.

Airline names come from [Wikidata](https://www.wikidata.org) (CC0) and work offline. An aircraft sends its flight name less often than its position, so it can take a while to appear.

On a computer without the AIO v2 board, plug in a USB GPS: one that says it is a GPS starts by itself. Any other serial port is left alone until you pick it in the list at the bottom left (`C`), because it can belong to something else, such as a Zigbee stick. Set place (`S`) is on the map of the ADS-B, AIS and APRS tabs too.

### Satellites

Orbits and owners come from [CelesTrak](https://celestrak.org), and radio frequencies from [SatNOGS DB](https://db.satnogs.org) (CC BY-SA 4.0). They are saved, so the tab works offline too. Orbits are fetched again when they are over 12 hours old, and never more often than CelesTrak allows (every 2 hours). They slowly go out of date: pass times are good for a few days, and rough after a week or two.

The map opens on the listed city nearest to you, never on your own position. Press Maps on it to choose another city or the whole world. Thin lines with arrows show where each satellite goes in the next 5 minutes, and the picked one also shows where it came from.

"Worth listening to" is the space stations, weather and amateur satellites together, the ones most worth trying with this radio, though not all of them are transmitting. The menu has other groups.

In the sky view, the edge is the horizon and the middle is straight up, with north at the top and east on the right. Orange satellites are in sunlight, grey ones in the Earth's shadow. "Visible now" means sunlit, over 10° up, and dark where you are; many are still too faint to see. Click a satellite or a row for its passes and frequencies. Double-click a row to tune to it, corrected for Doppler shift at that moment. The correction does not follow it afterwards.

**Signals** (`S`) lists everything the picked satellite sends, by kind: voice, APRS, Morse beacon, pictures, telemetry or navigation, and what the app can do with each. Enter opens the tab that suits it. Pictures open on Main (see [Pictures from space](#pictures-from-space)). Most telemetry can only be heard.

**Pic Passes** (`N`) lists when the satellites that send pictures pass over in the next two days: the ISS, both Meteor satellites and UmKA-1, from 15° up. Orange ones climb above 30° and work best. Pick one and press Enter to wait for it on Main. It needs your position and the orbits, not the internet.

![Pic Passes. The times are made up](screenshot-passes.png)

A small message at the bottom of the screen tells you from 10 minutes before the space station passes over, when it gets at least 10° high. Click it to open this tab with the ISS picked, or press its × to hide it for that pass. `I` in this tab switches these messages off and on, and Alerts in Setup has more kinds. It needs your position, which stays on the uConsole.

**Monitor mode** listens to every Wi-Fi frame on 35 channels in turn, longer on the busy ones. An orange banner shows that it is on, with live counts. Pick a network or device to stay on its channel. A hidden network's name is filled in when one of its own devices joins while this is listening, and stays filled in on the normal list until SpectrumDeck closes. "Same box as" is a guess from the address. It never transmits. It keeps only addresses, names and counts, not the contents, unless you press Record capture. While it is on, the USB adapter is off normal Wi-Fi; the built-in adapter keeps your connection. With several USB adapters it takes the one picked in the menu, or the AC1200 first, and never one that is carrying your connection. It needs administrator rights, so the system asks for your password if `sudo` does. Turning it off, leaving the tab or closing the app puts the adapter back.

**Record capture** (`R`) saves every frame monitor mode hears to a `.pcap` file in `Documents/SpectrumDeck/Captures`, for Wireshark. It is grey while monitor mode is off. Press it again to stop; leaving the tab or turning monitor mode off ends the file too. Most contents are encrypted, but what is sent on open networks can be read, and the file holds the addresses of other people's devices. Only you can open the file on this computer, so don't pass it on.

| To hear | Around | Antenna |
|---|---|---|
| Airband voice | 125 MHz | 57 cm |
| Weather satellites (Meteor) | 137.9 MHz | 52 cm, or a V-dipole with two such arms |
| APRS, ISS voice | 145 MHz | 49 cm |
| Ships (AIS) | 162 MHz | 44 cm |
| ISS pictures, UmKA-1 | 437.5 MHz | 16 cm |
| Aircraft (ADS-B) | 1090 MHz | 6.5 cm |

These are a quarter of a wavelength. Change a telescopic antenna when you change band: one set for weather satellites is far too long for aircraft. Main shows the length for the channel you are on, in the Reception box. 

Aircraft and ships appear on the map after they send a position, which can take a few seconds.

Save table writes a CSV of the list you see, to a new file each time. A 2.4 or 5 GHz spectrum needs a HackRF. The LoRa radio is driven over GPIO (18 to 21 and 24 to 26), so no SPI overlay is needed; close meshtasticd first.

### Pictures from space

![A picture coming in on Main. The picture is made up](screenshot-pictures.png)

The space station, some small satellites and radio amateurs send pictures as sound (SSTV). Tune to one on Main in FM, USB or LSB, and the picture appears line by line in the corner of the waterfall. Press Enter, or click it, to see it large. It is saved as PNG in `~/Documents/SpectrumDeck/Pictures`, and listed under Files (`C`). Squelch and mute don't matter.

- For a satellite, pick it in the Satellites tab, press Signals (`S`) and open "Pictures (SSTV)". SpectrumDeck then follows its drift in frequency while it passes. The Reception box shows by how much.
- It knows Robot 36 and 72, Martin 1 and 2, Scottie 1, 2 and DX, and PD 50 to 290. If the beginning was missed, it finds the format from the rest, which takes about 9 seconds.
- Tested with made-up signals only so far: every format, with noise, and Robot 36 over a whole pass with its drift. Not yet with a real one.
- The space station only sends pictures during events, which [ARISS](https://www.ariss.org/upcoming-sstv-events.html) announces.

**Weather satellites.** Meteor-M2 3 and Meteor-M2 4 send pictures of the clouds and the ground under them on 137.9 MHz, on every pass. This needs [SatDump](https://www.satdump.org/), which some systems include. Press Pic Passes (`N`) in the Satellites tab and pick a pass, or click "Meteor weather satellite" on the spectrum:

![A weather picture on Main. The picture is made up](screenshot-weather.png)


- SpectrumDeck tunes to it, waits for the satellite to rise, and records until it sets. The line at the bottom says what it is doing. The sound is off meanwhile, because the signal is only a hiss. Tuning away ends the recording, and pictures are made from what there is.
- SatDump then makes the pictures. The best one appears in the corner of the waterfall, and up to four, in different colours, are saved in `~/Documents/SpectrumDeck/Pictures`.
- Choose a pass that climbs above about 30°, and stay outside with a clear view. An antenna for 137 MHz helps most: a V-dipole with two arms of about 52 cm, 120° apart and lying flat.
- Tested with a made-up signal only so far, from the raw samples to the finished pictures. No picture from a real pass has been received yet.

## History

SpectrumDeck remembers what it hears between sessions: networks, Bluetooth devices, aircraft, ships, ACARS, airband and Main channels, Sub-GHz devices, Band sweep signals, Finder signals, GPS satellites, APRS and LoRa. The details of a signal then show when it was first heard ever, when its previous visit ended, and how many times it was detected. It counts as coming back after 10 minutes of silence. Band sweep's First heard column goes back to earlier sessions too. The pick list at the bottom left of each tab also opens with what you picked last.

**Sorting.** Click a column's name to sort the list by it, click it again to reverse the order, and a third time for the usual order. This works in the tabs and in the lists of Setup: the Logbook, Files, Lists, Edit and Backup. A small triangle shows which column it is. Numbers and times sort by size, empty cells go last, and the order holds while new signals come in. Save table saves the rows in the order you see.

**Comments.** Pick something in a tab's list, and the panel on the right has a line for your own comment. Click it (or press `T`) to view, add or change it. The comment belongs to the signal, not to the row, so it is there again whenever that signal comes back. Save table adds a Comment column, and the history and its exports have one too. Recordings carry the comment on their frequency, or for a raw recording the one on the picked row, as it is when the recording stops. Files saved earlier are not changed. Your comments stay when the history is off or cleared; "Comments" in the Logbook shows them all, and a double-click there changes one.

Open the Logbook (`Shift+L`) to look through it. "Signals" has one row for each thing heard, with its type and band, and "Messages" has every packet, airband transmission and decoded message. Choose the time, the tab or the strength, click a bar to see only that hour, search, or press Tune to it. Export the list you see or everything to CSV, or clear it. Keep a history, in Setup under General, switches it off. Pager messages are kept as a number, a frequency and a length, never their text.

The APRS and LoRa tabs show their last 500 messages from the history when the app starts, the newest on top, with the date. With the history off they start empty, and clearing it takes the old ones out of the lists.

The history is one file on your computer, `~/.local/share/spectrumdeck-history/history.db`, and it is never sent anywhere. It holds names and addresses of other people's devices, so look through an export before you share it. Your own position isn't written to it. The newest 100,000 signals and 200,000 messages are kept.

## Power and heat

SpectrumDeck checks the battery, the power chip and the temperatures every 5 seconds. An orange bar warns you. A red one means it has switched the radio off, because the uConsole is too hot (processor 82 °C, power chip 70 °C), the battery is down to 3.2 V, or the main board has stopped answering, which can mean that the compute module has come loose. It also writes a line every 30 seconds to `~/.cache/spectrumdeck/power.log`, so there is something to read after a crash. The battery warning goes by the voltage and the current, because the percentage the uConsole reports can be far too high. Alerts in Setup chooses when it comes. System in Setup shows the readings of the last hour.

The HackRF's amplifier is always off. Power to the antenna plug (bias tee) is off at every start, for every SDR. A switch in Setup, SDR, turns it on after a warning. It has not been tried with real equipment yet. Its gain is set for you, first stage first.

## Tuning

Click the top half of a digit in the big frequency to raise it, and the bottom half to lower it. The scroll wheel does the same. The MHz button (`T`) opens a box to type a frequency in, or just start typing on the main screen and press Enter. You can also click the spectrum or the waterfall.

The Band button, beside the mode, shows the band you are in. Press it (`D`) to pick another: AM and shortwave radio, FM radio, 27 MHz and UHF CB, airband, marine, or an amateur band. It sets the usual mode the first time, and after that it goes back to the frequency and mode you left that band on. Bands your SDR can't receive are grey.

**Bandwidth:** the BW button (`,`), beside the band, picks how wide the filter is. By mode is the usual width for the mode, and picking another channel goes back to it. Auto measures the signal and fits the filter to it: wider at once, narrower after a few seconds. It leaves the width alone when the signal is too weak to measure, and a strong neighbour can fool it. When the yellow band on the spectrum is wide enough to take hold of, you can also drag its edges. Narrower cuts out noise and neighbours, wider lets more of the sound through. A narrow FM station can lose its RDS banner.

**CW** is for Morse code: a 500 Hz filter, with the signal in the middle sounding as a 700 Hz tone. Click near a Morse signal and it goes to the strongest one there. **DSB** takes both sidebands, with or without a carrier. It finds the carrier itself when the tuning is up to 300 Hz off, so the sound doesn't fade in and out.

In CW, a line above the spectrum shows the Morse as text, with the speed. It needs a clear signal, and makes mistakes with weak or hand-sent Morse. It goes away after 10 seconds without any.

**The big frequency** can also go from gigahertz to hertz, such as 0.093.200.000. Press `K`, or right-click it, to switch. The hertz are dimmed, and every digit can still be clicked.

**RDS:** many FM stations send their name, a line of text such as the song that is playing, and the type of programme. When the signal is good enough to read them, they appear in a banner across the top of the spectrum. The banner is only there while there is something to show, and a weak station can take several seconds. Letters that arrive damaged are left out, not guessed.

**The peak trace** is the thin line above the spectrum. Press `I`, or right-click the spectrum, to choose how fast it falls: normal, slow or hold. In slow and hold it is yellow.

### Names on the spectrum

The first row has the names from all your lists. The channel you are on always shows its name, in the theme's main colour. Where there is no room for all the others, the list you have open goes first. The second row, underneath, shows known frequencies that are in none of your lists: about 130 are built in, such as the ISS, distress channels, FT8, time signals and weather charts. Click a blue name to open the tab that suits it, with the satellite picked if it is one. The blue names of satellites that send pictures (ISS, Meteor and UmKA-1) stay on Main instead: SpectrumDeck says when the next pass is, follows the satellite, and shows its pictures there. `B` opens the Satellites tab. Click any other name to tune to it. "Rest of Australia" is left out unless you open it, because it would fill the row.

The same known frequencies are a list on the left, called "Known frequencies". Click a star to make one a favourite. Press `E` to add one to a list of yours: it then moves to the first row and leaves this list, and `B` still opens its tab.

![Known frequencies as a list](screenshot-known.png)

## Setup

Press `Shift+S`, or the Setup button. The pages are on the left: `Up` and `Down` go through them, `Right` goes into the page's list, and `Left` comes back. A page's own key goes straight into its list. The Shift keys work from every tab.

| Page | Key | What is in it |
|---|---|---|
| SDR | `O` | which SDR, gain, 1.2 or 2.4 MHz, frequency correction with Measure, antenna power, radio off when idle |
| Alerts | `Shift+N` | messages about satellites that send pictures, the space station, a favourite becoming active, a plane or ship you choose, solar flares and magnetic storms, conditions for far away VHF, thunderstorms and the battery. Choose which, for how long, and with a beep or not. The ones there have been are listed |
| Lists | `L`, `E` | your channel lists, and a page to edit their channels |
| Files | `C` | recordings, pictures, captures and tables, with a preview and comments |
| Logbook | `Shift+L` | everything heard. See [History](#history) |
| Propagation | `Shift+P` | the sun, shortwave bands through the day, and what the weather is good and not good for, here or in another part of the world |
| Antennas | `Shift+A` | which antenna for what, how long, and where to put it |
| Radio guide | `Shift+R` | the spectrum, how waves travel, signal types and the words, for people new to radio |
| General | `Shift+G` | six themes, waterfall colours and speed, hide my position, what the app opens with, history on or off, dim the screen |
| System | `Shift+Y` | processor, temperature, memory, battery, disk and radio over the last hour, and a log |
| Backup | `Shift+B` | lists, favourites, comments, settings and more in one zip file, by hand, every day or every week, also to a USB drive. Restore puts one back |
| Keys, Links and About | `?`, `Shift+K` | all the keys, useful websites, a check for new versions that never installs anything, and a link to [say thank you](#say-thank-you) |

![Alerts in Setup. The alerts are made up](screenshot-alerts.png)

![Propagation in Setup, for Sydney with made-up numbers](screenshot-propagation.png)

- **Internet.** Solar numbers come from [NOAA](https://www.swpc.noaa.gov) and the weather from [Open-Meteo](https://open-meteo.com) (CC BY 4.0). The app asks for the weather of the listed city nearest to you, not of your exact position. Without internet, the rest works as before. It asks at most every 30 minutes, for the weather line on Main and for the thunderstorm and solar alerts.
- **Propagation is an estimate** from the sun's height and today's solar numbers, not a measurement.
- **A favourite becomes active** only works while the channel is in the part of the band on screen, or while scanning.
- **Backups** can show where you have been and the names of other people's devices, so keep them private.

![Four of the themes: Blue, Green, Black & White and Night](screenshot-themes.png)

## Favourites

Click the small star before a channel's mode to make it a favourite, and click it again to take it out. The star under the Receiving sign (`*`) does the same for what you are tuned to. If you tuned to it by hand and it is in no list, it asks for a name and keeps the mode you are using. The Fav button (`J`) shows your favourites, and pressing it again goes back to the list you were in. They are an ordinary list, `02 Favourites.csv`, so you can scan them, edit them and export them like any other.

## Keys

| Key | Action |
|---|---|
| Up / Down, Left / Right | previous / next channel the SDR can receive, tune one step |
| H | hide or show the channels it can't receive |
| Tab, / | next list, search |
| digits, then Enter, or T | tune to a frequency in MHz |
| Space, N, X | scan, next, skip |
| [ ] and - =, V | squelch down, up (`;` or its button opens a menu; 0 is always open; FM broadcast ignores it), volume, mute (recording carries on). The volume and mute keys work in every tab too |
| M, D, Z | menus: mode, band, span |
| , | bandwidth menu |
| W | 1.2 / 2.4 MHz |
| G, A | gain menu, automatic gain |
| J, * | show favourites or go back, make this channel a favourite |
| S, E | save this frequency, edit or delete this channel |
| K, I | the big frequency in MHz or down to the hertz, how fast the peak trace falls |
| Space, in a tab | listen to the picked row, in the tabs where a double-click does: Band sweep, Finder, ACARS, Satellites and Int.Rdo |
| Enter, in Band sweep | open or close the details of the picked row |
| T, in a tab | your comment on the picked signal |
| A, in ADS-B | show ACARS, or go back to ADS-B |
| A, in APRS | listen for the space station (ISS), or go back to stations on the ground |
| P | radio on / off |
| R, Q | record audio, record the raw signal |
| Shift+S; O, L, C, ? on Main | Setup; its SDR, Lists, Files and Keys pages |
| Shift+N, L, P, A, R, G, Y, B, K | the other pages of [Setup](#setup), from any tab. In Setup, 1 to 4 are the tabs along the top, and the arrows go through the pages and their lists |
| B | The tab that decodes this channel, or the last tab used (there, Up / Down moves through the table, Left / Right moves along the band, N, X and R work in the ATC tab, and N in the Finder tab) |
| F1 to F12, Esc | the tabs along the top from Wi-Fi, back to Main. On the uConsole that is Fn and the number row |
| `` ` `` | the Int.Rdo tab (there, Enter listens or disconnects, S changes between receivers and stations, / finds one by name, and R records. With a receiver, digits type a frequency, Left / Right tunes, and M and D are mode and band) |
| Y, U | the tab to the left, to the right |
| F | full screen |

## Settings

Most are in the app, under [Setup](#setup). To correct the SDR's crystal, tune to a strong station you trust, then press Measure in Setup, SDR. A few more are in `~/.config/spectrumdeck/settings.json`. Edit the file while the app is closed. `deemphasis_us` is 50 (Australia, Europe); set 75 in the Americas, which also limits the FM search to odd tenths. `gps_port` sets another serial port for the GPS.

On a CM4 the GPS shares its port with the serial console. If the GPS tab stays empty, remove `console=serial0,115200` from `/boot/firmware/cmdline.txt` and restart.

If the app ever closes by itself, the reason is at the end of `~/.cache/spectrumdeck/crash.log`.

## Sound

When there is no sound output, the message has a button beside it: Restart sound (`Enter`, or `K` in the ATC and Int.Rdo tabs). It starts your own user's sound system again and needs no password. Unplugging a sound adapter while something plays can freeze that system, and sometimes the desktop with it. SpectrumDeck lets go of the sound as soon as an adapter disappears, and when the system still stops answering for 5 seconds it restarts it by itself, at most once every 10 minutes. General in Setup has a switch for that.

## Choosing a radio

On a computer without the AIO v2 board, SpectrumDeck uses the radio it finds, also when you plug in another one while it runs. Many dongles share the serial number 00000001 and give only their chip's name, so radios are told apart by serial and name together, and Name (`N`) in Setup, SDR lets you call one what you like, for example NESDR Nano 3. Two dongles that are the same in both can't be told apart.

## Other RTL-SDR dongles

Plug it in and press `O`. The HackerGadgets mini RTL-SDR is one entry and switches to HF by itself below 24 MHz. A dongle that SpectrumDeck doesn't recognise is listed twice: from 24 MHz, and "with HF direct sampling" from 100 kHz. Choose the second one if yours has HF on the Q input; the NESDR Nano 3 doesn't, so pick the first for it. Some dongles give only the name of their chip and show up as "USB RTL-SDR". To give yours its real name, close the app and add for example `"usb_sdr_name": "NESDR Nano 3"` to `settings.json`. It applies to every dongle that gives no name of its own, and with NESDR in the name the HF entry is left out. SpectrumDeck never turns a bias tee on by itself.

## Limits

- One program at a time can use the SDR. Close SDR++ or gqrx first.
- The internal SDR hears the uConsole's own electronics. Steady lines at even spacing (1.92 MHz apart around 433 MHz, 200 kHz apart on HF) are probably that and not stations.
- Linux only lets a program scan for Wi-Fi when it was started from the desktop you sit at. Started over SSH, the Wi-Fi tab has an old list, and says so.
- If a power-saving program switches the SDR's power off, SpectrumDeck switches it back on while its radio is on.

## Say thank you

SpectrumDeck is free for everyone, with nothing held back. If you enjoy it and would like to say thanks, you can buy me a coffee. It's never expected.

[<img src="ko-fi.svg" alt="Buy me a coffee on Ko-fi" height="36">](https://ko-fi.com/rial0)

## Licence

GPL-3.0, see [LICENSE](LICENSE).
