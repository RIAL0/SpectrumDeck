"""Reads Morse from the signal in the middle of the channel, whatever its speed, and keeps up when the speed changes.

It works on the filtered signal before the volume control, so that the pauses stay quiet. The strength is compared with the
loudest and quietest of the last seconds; the lengths of the marks then say what a dot and a dash are for this sender."""
from collections import deque

import numpy as np

RATE, EVERY, HOP = 48000, 32, 4             # audio samples a second; samples averaged into one; how many of those make one step
FINE = RATE / EVERY
STEP = HOP / FINE                           # seconds between two looks at the strength: 2.7 ms
CODE = dict(item.split("=", 1) for item in (
    ".-=A -...=B -.-.=C -..=D .=E ..-.=F --.=G ....=H ..=I .---=J -.-=K .-..=L --=M -.=N ---=O .--.=P --.-=Q .-.=R ...=S -=T ..-=U ...-=V "
    ".--=W -..-=X -.--=Y --..=Z -----=0 .----=1 ..---=2 ...--=3 ....-=4 .....=5 -....=6 --...=7 ---..=8 ----.=9 .-.-.-=. --..--=, "
    "..--..=? -..-.=/ -...-== .-.-.=+ -....-=- .--.-.=@ -.--.=( -.--.-=) ---...=: .----.=' ...-.-=<end>").split(" "))
BAD = "\u00b7"                              # marks that make no letter


def spell(events, dot):
    """Text of [(is it a mark, seconds)]."""
    out, sign = [], ""
    for on, d in events:
        if on:
            sign += "." if d < 2 * dot else "-"
        elif d >= 2 * dot and sign:
            out.append(CODE.get(sign, BAD) + (" " if d >= 5 * dot else ""))
            sign = ""
    return "".join(out)


class Morse:
    HOLD, KEEP, GONE = 10, 400, 10          # marks to hear before the speed is trusted; letters kept; seconds of quiet after which it goes away

    def __init__(self):
        self.rest = np.zeros(0, np.complex64)
        self.tail = np.zeros(0, np.complex64)               # the last second, to find the exact pitch in
        self.turn, self.pitch = 0.0, 0.0
        self.smooth = np.zeros(0, np.complex64)
        self.levels = deque(maxlen=int(4 / STEP))
        self.dot, self.text, self.marks = 0.06, "", deque(maxlen=30)
        self.events, self.on, self.long, self.live, self.heard, self.quiet = [], False, 0.0, False, 0, 0.0

    def feed(self, x):
        """x: the complex signal at 48 kHz. Returns {"text", "speed"} or None while there is nothing worth showing."""
        self.quiet += len(x) / RATE
        x = np.concatenate([self.rest, x])
        n = len(x) // EVERY * EVERY
        self.rest = x[n:].copy()
        y = x[:n].reshape(-1, EVERY).mean(1)
        self.tail = np.concatenate([self.tail, y])[-int(FINE):]
        if len(self.tail) > 300:
            s = np.abs(np.fft.fft(self.tail * np.hanning(len(self.tail)), 2048))
            f = np.fft.fftfreq(2048, 1 / FINE)
            s[np.abs(f) > 300] = 0
            self.pitch = float(f[int(np.argmax(s))])
        turns = self.turn - self.pitch / FINE * np.arange(1, len(y) + 1)
        self.turn = float(turns[-1] % 1) if len(y) else self.turn
        wide = int(np.clip(0.4 * self.dot * FINE, 8, 60))   # smoothing: well under a dot
        z = np.concatenate([self.smooth, y * np.exp(2j * np.pi * turns)])
        if len(z) < wide + HOP:
            self.smooth = z
            return self.told()
        total = np.concatenate([[0], np.cumsum(z)])
        steps = np.arange(wide, len(z) + 1, HOP)
        env = np.abs(total[steps] - total[steps - wide]) / wide
        self.smooth = z[steps[-1] + HOP - wide:]            # the next step starts one hop further on
        self.levels.extend(env.tolist())
        low, high = np.percentile(self.levels, (20, 95))
        live = len(self.levels) * STEP > 0.5 and high > 6 * low
        if not live:
            if self.live:
                self.finish()
            self.live = False
            return self.told()
        self.live = True
        up, down = low + 0.55 * (high - low), low + 0.4 * (high - low)
        for v in env.tolist():
            if v > (down if self.on else up):
                if not self.on:
                    self.change(True)
            elif self.on:
                self.change(False)
            self.long += STEP
        if not self.on and self.events and self.long > 5 * self.dot:
            self.settle(self.long)
        return self.told()

    def change(self, on):
        """A mark or a pause ended. Very short ones are clicks and dropouts, and join what is around them."""
        long, self.long, was, self.on = self.long, 0.0, self.on, on
        if long < 0.35 * self.dot and (was or self.events):
            self.long = long + (self.events.pop()[1] if self.events else 0)        # as if it never stopped
            if not was and self.marks:
                self.marks.pop()
                self.heard -= 1
            return
        if not was and not self.events:
            return                                          # the pause before the first mark
        self.events.append((was, long))
        if was:
            self.heard, self.quiet = self.heard + 1, 0.0
            self.marks.append(long)
            self.measure()
        elif long > 2 * self.dot:
            self.settle(0)

    def measure(self):
        """The length of a dot, from the last marks: they come in two lengths, one three times the other."""
        v = np.sort(self.marks)
        if len(v) >= 3 and v[-1] > 1.8 * v[0]:
            k = int(np.argmax(v[1:] / np.maximum(v[:-1], 1e-3))) + 1
            short, long = float(np.median(v[:k])), float(np.median(v[k:]))
            if 1.8 < long / short < 5:
                self.dot = float(np.clip((short + long / 3) / 2, 0.02, 0.3))
        elif len(v) >= 6 and not 0.6 * self.dot < v[len(v) // 2] < 4 * self.dot:
            self.dot = float(np.clip(v[len(v) // 2], 0.02, 0.3))        # all alike, and not at all what was expected

    def settle(self, quiet):
        """Turn what was heard into letters that stay. Until the speed is known it waits, unless it has gone quiet."""
        if self.heard < self.HOLD and quiet < 1.5:
            return
        self.text = (self.text + spell(self.events + ([(False, quiet)] if quiet else []), self.dot))[-self.KEEP:]
        self.events = []

    def finish(self):
        if self.on:
            self.events.append((True, self.long))
        self.settle(9)
        if self.text and not self.text.endswith(" "):
            self.text += " "
        self.events, self.on, self.long, self.heard = [], False, 0.0, 0
        self.marks.clear()
        self.levels.clear()

    def told(self):
        if self.quiet > self.GONE:                          # nobody is sending: the next one starts with a clean line
            self.text = ""
            return None
        text = self.text + (spell(self.events, self.dot) if self.heard >= 4 else "")
        last = text.replace(" ", "")[-24:]
        if len(last) < 2 or len(last) >= 6 and sum(c in BAD + "ETI" for c in last) > 0.7 * len(last):
            return None                                     # noise reads as E, T and I
        return {"text": text.strip(), "speed": round(1.2 / self.dot) if self.live else 0}
