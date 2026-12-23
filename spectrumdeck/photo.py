"""A small photo of an aircraft, from Airport-Data.com, whose lookup is open to any program (airport-data.com/api/doc).

It is asked for only when you press the button, because the site then sees which aircraft you are looking at. The photo is kept
in memory while its window is open and never written to disk. The photographer's name must be shown with it."""
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

SITE, NAME = "https://airport-data.com", "Airport-Data.com"
MOST = 3e6                  # the photos are about 10 kB


def ours(url):
    """Only addresses on the site itself are followed."""
    u = urllib.parse.urlsplit(str(url))
    return u.scheme == "https" and u.hostname in ("airport-data.com", "www.airport-data.com") and u.port in (None, 443)


def get(url):
    if not ours(url):
        raise OSError("the site answered with an address elsewhere")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "SpectrumDeck"}), timeout=12) as r:
        if not ours(r.geturl()):
            raise OSError("the site sent the app elsewhere")
        data = r.read(int(MOST) + 1)
    if len(data) > MOST:
        raise OSError("the answer is far larger than a photo")
    return data


def find(icao):
    """{"image": bytes, "link", "by"} for a six-digit ICAO address, or None when the site has no photo."""
    if not re.fullmatch(r"[0-9A-F]{6}", icao):
        return None
    try:
        got = json.loads(get(f"{SITE}/api/ac_thumb.json?m={icao}&n=1"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    except ValueError:
        raise OSError("the site's answer can't be read") from None
    data = got.get("data") if isinstance(got, dict) else None
    one = data[0] if isinstance(data, list) and data else None
    if not isinstance(one, dict) or not one.get("image"):
        return None
    link = str(one.get("link") or "")
    return {"image": get(str(one["image"])), "link": link if ours(link) else "", "by": " ".join(str(one.get("photographer") or "").split())[:80]}


class Asker:
    """Looks one photo up in the background, so that the window stays quick."""

    def __init__(self, icao):
        self.done, self.photo, self.error = False, None, ""
        threading.Thread(target=self.run, args=(icao,), daemon=True).start()

    def run(self, icao):
        try:
            self.photo = find(icao)
        except urllib.error.HTTPError as e:
            self.error = "The photo site is busy. Try again in a minute." if e.code == 429 else f"The photo site answered with error {e.code}."
        except Exception as e:                      # no internet, or an answer that makes no sense
            self.error = f"No photo: {getattr(e, 'reason', None) or e}"
        self.done = True
