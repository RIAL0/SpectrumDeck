"""Which small picture goes with a Wi-Fi or Bluetooth device, a sub-GHz one or an airband channel, from what it says about itself or is called. Blank when that isn't clear.

The pictures are in icons.zip, from Lucide (lucide.dev, ISC licence), but for the remote."""
import re

# what a Bluetooth device is, or else its name: the first line that fits counts
BLUETOOTH = [(re.compile(p, re.I), icon) for p, icon in (
    (r"^iphone, ipad, mac or watch$|^(airdrop|handoff|siri|hotspot|hotspot search|nearby action|airplay source)$", "monitor-smartphone"),
    (r"phone or tablet", "tablet-smartphone"),
    (r"airpods|beats|buds|headset|headphone|earphone|hands-?free|soundcore", "headphones"),
    (r"find my|smarttag|\btile\b|airtag|\btracker\b", "tag"),
    (r"heart", "heart-pulse"), (r"fitness|treadmill", "dumbbell"),
    (r"beacon", "radio-tower"), (r"homekit|matter\b", "house"),
    (r"airplay target|chromecast", "cast"),
    (r"watch|\bfitbit\b|mi band|smart band", "watch"),
    (r"\btv\b|video display|bravia", "tv"),
    (r"speaker|sonos|audio card|soundbar|\bjbl\b", "speaker"),
    (r"xbox|gaming|controller|dualsense|gamepad", "gamepad-2"),
    (r"input mouse|\bmouse\b(?! or)", "mouse"), (r"keyboard", "keyboard"),
    (r"printer|officejet|laserjet|deskjet|envy \d", "printer"),
    (r"camera|gopro", "camera"),
    (r"thermometer|environment sensor|temperature|qingping", "thermometer"),
    (r"ipad|tablet", "tablet"),
    (r"windows phone|iphone|android|\bphone\b|galaxy [as]\d|pixel \d", "smartphone"),
    (r"laptop|\bpc\b|computer|macbook|linux device|surface hub", "laptop"))]
# who made a device, when that company's Wi-Fi devices are nearly all of one kind
MAKERS = [(re.compile(p, re.I), icon) for p, icon in (
    (r"^(seiko )?epson|^canon\b|^brother ", "printer"), (r"^sonos", "speaker"), (r"^nintendo|^sony interactive", "gamepad-2"),
    (r"hikvision|dahua|^arlo|^ring\b|^reolink|^wyze", "cctv"), (r"^espressif|^tuya|^shelly|^raspberry", "cpu"), (r"^gopro", "camera"),
    (r"^garmin|^fitbit", "watch"), (r"^roku", "tv"))]
# what the name of a network gives away, when it isn't an ordinary router
NETWORKS = [(re.compile(p, re.I), icon) for p, icon in (
    (r"\bprint(er)?\b|officejet|laserjet|deskjet|^direct-.*(\bhp\b|epson|canon|brother)", "printer"),
    (r"\btv\b|bravia|chromecast|\broku\b", "tv"),
    (r"iphone|ipad|androidap|^android|galaxy [asz]\d|^pixel[ _]\d|'s phone|’s phone|hotspot of", "smartphone"),
    (r"gopro|ipcam|\bcamera\b|dashcam", "camera"),
    (r"^tasmota|^shelly|^esp[-_]|^esp32|^sonoff|^smartlife|^tuya", "cpu"))]
# what an airband channel is for, from the usual short forms in its name. MC: Melbourne Centre
CHANNELS = [(re.compile(p, re.I), icon) for p, icon in (
    (r"\bguard\b|emergency", "triangle-alert"), (r"\b(atis|awis|aws|volmet)\b", "cloud"), (r"\b(ctaf|multicom)\b", "plane"),
    (r"\b(twr|tower|gnd|ground|del|delivery|smc|acd)\b", "tower-control"),
    (r"\b(app|approach|dep|departures?|ctr|cent(re|er)|radar|director)\b|^mc \d", "radar"))]
# what a sub-GHz message comes from, by the device's name and what it measures, as rtl_433 writes them
RADIOS = [(re.compile(p, re.I), icon) for p, icon in (
    (r"tpms|tyre|\btire|tyreguard", "car"), (r"doorbell|activlink|quhwa", "bell"), (r"smoke|cavius", "flame"),
    (r"car.?key|keyless", "key-round"), (r"leak|water.?meter|orion|neptune|hot.?rod|dialog3g|flowis", "droplet"),
    (r"security(?!\+)|\bdsc\b|simplisafe|visonic|kerui|interlogix|chuango|yale|risco|\bpir\b|motion|contact|alarm", "siren"),
    (r"\b(power|energy|current|voltage) [a-z0-9]+ |efergy|currentcost|emontx|sparsnas|power.?meter|energy.?m|revolt|gridstream|blueline|cmr113", "zap"),
    (r"remote, |remote.?control|generic.?remote|fan.?remote|hcs[23]00|keeloq|flor-?s|somfy|secplus|security\+|megacode|markisol|rojaflex|proflame"
     r"|nexa|proove|klikaan|kaku|waveman|ht680|cardin|directv|silvercrest|akhan|intertechno|x10-rf", "remote"),
    (r"moisture|soil", "sprout"), (r"\b(wind|rain|gust|lightning|strike)\b|weather", "cloud-sun-rain"),
    (r"\btemperature|\bhumidity|thermo", "thermometer"), (r"\b(consumption|depth|tank)\b|\b(ert-)?(scm|idm)\b|ultrasonic|watchman", "circle-gauge"))]
NAMES = {"printer": "Printer", "tv": "TV", "smartphone": "Phone sharing its internet", "camera": "Camera", "cpu": "Smart device",
         "speaker": "Speaker", "gamepad-2": "Game console", "cctv": "Security camera", "watch": "Watch"}


def first(table, text):
    return next((icon for p, icon in table if p.search(text)), "") if text else ""


def bluetooth(what, name=""):
    return first(BLUETOOTH, what) or first(BLUETOOTH, name)


def network(ssid, maker=""):
    """The picture for something that sends out a network: a router, unless its name or maker says otherwise."""
    return first(NETWORKS, "" if ssid.startswith("(hidden") else ssid) or first(MAKERS, maker) or "router"


def client(maker):
    """The picture for a device that uses Wi-Fi. Most hide who made them, so most stay blank."""
    return first(MAKERS, maker)


def channel(name, mhz=""):
    """The picture for an airband channel: tower, radar, weather, pilots among themselves, or the emergency frequency."""
    return "triangle-alert" if mhz == "121.500" else first(CHANNELS, name)


def radio(device, readings=""):
    """The picture for a sub-GHz message. Signals nobody can name stay blank."""
    return "" if device.startswith("Unknown") else first(RADIOS, f"{device}, {readings}")


def guess(icon):
    """The same in words, for the details. Blank for an ordinary router."""
    return f"{NAMES[icon]}, a guess from its name or maker" if icon in NAMES else ""
