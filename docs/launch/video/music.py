"""Light, minimal 120 BPM soundtrack + soft UI sounds for the Apple-style cut. Synthesised; no samples.

    python music.py cues.json out.wav
"""
import json
import sys
import wave

import numpy as np
import scipy.signal as sg

SR = 44100
DUR = 50.6
N = int(SR * DUR)
B = 0.5
rng = np.random.default_rng(11)
buses = {k: np.zeros((2, N)) for k in ("drums", "bass", "keys", "sfx")}
send = np.zeros((2, N))


def tt(d):
    return np.arange(int(d * SR)) / SR


def lp(x, f, o=2):
    return sg.sosfilt(sg.butter(o, f, "low", fs=SR, output="sos"), x)


def hp(x, f, o=2):
    return sg.sosfilt(sg.butter(o, f, "high", fs=SR, output="sos"), x)


def bp(x, lo, hi, o=2):
    return sg.sosfilt(sg.butter(o, [lo, hi], "band", fs=SR, output="sos"), x)


def noise(d):
    return rng.standard_normal(int(d * SR))


def add(bus, sig, t, gain=1.0, pan=0.0, rev=0.0):
    i = int(round(t * SR))
    if i >= N or i < 0:
        return
    s = sig[: N - i]
    a = (pan + 1) * np.pi / 4
    l, r = np.cos(a) * gain, np.sin(a) * gain
    buses[bus][0, i:i + len(s)] += s * l
    buses[bus][1, i:i + len(s)] += s * r
    if rev:
        send[0, i:i + len(s)] += s * l * rev
        send[1, i:i + len(s)] += s * r * rev


# ---------- instruments ----------
def piano(f, d=2.2, vel=1.0):
    t = tt(d)
    x = np.zeros(len(t))
    for h, a in enumerate((1.0, .55, .32, .2, .12, .07), start=1):
        fh = f * h * (1 + 0.0004 * h * h)
        x += a * np.sin(2 * np.pi * fh * t) * np.exp(-t * (1.6 + h * 0.9))
    hammer = lp(noise(d), 1800) * np.exp(-t * 90) * 0.08
    x = lp(x + hammer, 4200 + 1500 * vel)
    return x * np.minimum(1, t / 0.004) * vel


def mallet(f, d=0.6):
    t = tt(d)
    return (np.sin(2 * np.pi * f * t) * np.exp(-t * 9) + 0.25 * np.sin(2 * np.pi * f * 3.98 * t) * np.exp(-t * 30)) * np.minimum(1, t / 0.002)


def bell(f, d=2.5):
    t = tt(d)
    mod = np.sin(2 * np.pi * f * 3.5 * t) * 2.2 * np.exp(-t * 3)
    return np.sin(2 * np.pi * f * t + mod) * np.exp(-t * 2.2) * np.minimum(1, t / 0.003)


def saw(f, d):
    n = int(d * SR)
    x = sg.sawtooth(2 * np.pi * f * np.arange(n * 4) / (SR * 4) + rng.uniform(0, 6.28))
    return sg.resample_poly(x, 1, 4)[:n]


def pad(freqs, d, cutoff=1300):
    t = tt(d)
    x = sum(saw(f * 2 ** (c / 1200), d) for f in freqs for c in (-7, 0, 7)) / (len(freqs) * 3)
    return lp(x, cutoff) * np.minimum(1, t / 0.6) * np.minimum(1, (d - t) / 0.5)


def kick(d=0.45):
    t = tt(d)
    f = 44 + 75 * np.exp(-t * 26)
    return np.tanh(1.4 * np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 8)) + hp(noise(d), 3000) * np.exp(-t * 600) * .08


def snap():
    d = 0.2
    t = tt(d)
    env = np.exp(-t * 90) + 0.6 * np.exp(-np.maximum(0, t - 0.006) * 70) * (t > 0.006)
    return bp(noise(d), 1700, 5200) * env


def shaker(acc=1.0):
    d = 0.08
    t = tt(d)
    return hp(noise(d), 6500) * np.minimum(1, t / 0.006) * np.exp(-t * 55) * acc


def sub(f, d):
    t = tt(d)
    x = np.sin(2 * np.pi * f * t) + 0.35 * np.sin(2 * np.pi * 2 * f * t) + 0.12 * lp(saw(2 * f, d), 500)
    return x * np.minimum(1, t / 0.02) * np.minimum(1, (d - t) / 0.06) * (0.75 + 0.25 * np.exp(-t * 2))


def airsweep(d, up=True):
    t = tt(d)
    x = noise(d)
    out = np.zeros(len(x))
    seg = int(0.02 * SR)
    for i in range(0, len(x), seg):
        fr = i / len(x)
        c = 600 + 5000 * (fr if up else 1 - fr) ** 1.5
        out[i:i + seg] = bp(x[i:i + seg + 1024], c * .7, min(c * 1.5, 18000))[:len(x[i:i + seg])]
    return out


# ---------- UI sounds ----------
def sfx(kind):
    if kind == "soft":
        t = tt(0.06)
        return lp(np.sin(2 * np.pi * 1100 * t) * np.exp(-t * 70), 3000)
    if kind == "blip":
        t = tt(0.09)
        return np.sin(2 * np.pi * 1760 * t) * np.exp(-t * 45)
    if kind == "drop":
        t = tt(0.25)
        f = 160 + 260 * np.exp(-t * 30)
        return np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 18) + 0.15 * bp(noise(0.25), 1500, 5000) * np.exp(-t * 200)
    if kind == "click":
        t = tt(0.05)
        c = bp(noise(0.05), 2500, 9000) * np.exp(-t * 400)
        return c + 0.5 * np.concatenate([np.zeros(int(.022 * SR)), c])[:len(c)]
    if kind in ("chime", "chime_s", "notif"):
        notes = {"chime": [(0, 1046.5), (.08, 1318.5), (.16, 1568.0)], "chime_s": [(0, 1318.5), (.07, 1975.5)],
                 "notif": [(0, 987.8), (.15, 1318.5)]}[kind]
        x = np.zeros(int(1.4 * SR))
        for o, f in notes:
            i = int(o * SR)
            b = bell(f, 1.4 - o)[: len(x) - i] * 0.5
            x[i:i + len(b)] += b
        return x
    if kind == "air":
        d = 0.5
        t = tt(d)
        return airsweep(d) * np.sin(np.pi * t / d) ** 2
    if kind == "swell":
        d = 1.0
        t = tt(d)
        return airsweep(d) * (t / d) ** 3
    raise ValueError(kind)


GAIN = {"soft": .07, "blip": .06, "drop": .32, "click": .32, "chime": .32, "chime_s": .22, "notif": .38, "air": .16, "swell": .22}

C, G, Am, F = ((65.41, [261.63, 329.63, 392.00]), (49.00, [246.94, 293.66, 392.00]),
               (55.00, [220.00, 261.63, 329.63]), (43.65, [220.00, 261.63, 349.23]))
PROG = [C, G, Am, F]
MOTIF = [  # mallet melody per bar (beat offset, freq) over C G Am F
    [(0, 659.26), (1, 783.99), (2.5, 659.26)],
    [(0, 587.33), (1, 783.99), (2.5, 587.33)],
    [(0, 523.25), (1, 659.26), (2.5, 783.99)],
    [(0, 523.25), (1.5, 440.00), (2.5, 523.25)],
]
kicks = []


def breath(x):
    return 39.5 <= x < 40 or 44.5 <= x < 45


def main():
    cues = json.load(open(sys.argv[1]))
    bars = int(50 // 2)
    for bar in range(bars + 1):
        t0 = bar * 2.0
        if t0 >= 50:
            break
        root, ch = PROG[bar % 4]
        final = t0 >= 48
        # piano: chord on 1, the "and" of 2, and 4
        hits = [(0, 1.0), (1.5, .7), (3, .8)] if not final else [(0, 1.1)]
        for off, v in hits:
            for j, f in enumerate(ch):
                add("keys", piano(f, 2.6 if final else 1.8, v), t0 + off * B + j * 0.012, 0.17, pan=(j - 1) * .25, rev=.35)
            add("keys", piano(ch[0] / 2, 2.0, v * .8), t0 + off * B, 0.12, rev=.25)
        if final:
            add("keys", pad(ch + [523.25], 2.6, 1600), 48.0, .4, rev=.5)
            add("keys", bell(1046.5, 2.6), 48.0, .12, rev=.6)
            add("bass", sub(root, 2.5), 48.0, .3)
            add("drums", kick(), 48.0, .8)
            kicks.append(48.0)
            continue
        # marimba arpeggio 8ths (from the start)
        tones = ch + [ch[1] * 2, ch[2] * 2]
        for k in range(8):
            if breath(t0 + k * B / 2):
                continue
            add("keys", mallet(tones[(k * 2 + bar) % 5] * 2), t0 + k * B / 2, .09 + (.04 if t0 >= 4 else 0), pan=.4 if k % 2 else -.4, rev=.25)
        if t0 < 4:
            # hook: half-time kick, snaps from bar 1
            for kb in (0, 2):
                add("drums", kick(), t0 + kb * B, .42)
                kicks.append(t0 + kb * B)
            if bar == 1:
                for sb in (1, 3):
                    add("drums", snap(), t0 + sb * B, .35, rev=.2)
            continue
        # groove
        kb_list = (0, 1, 2, 3) if (14 <= t0 < 39.5 or 40 <= t0 < 44) else (0, 2)
        for kb in kb_list:
            kt = t0 + kb * B
            if breath(kt):
                continue
            add("drums", kick(), kt, .5)
            kicks.append(kt)
        for sb in (1, 3):
            if not breath(t0 + sb * B):
                add("drums", snap(), t0 + sb * B, .4, rev=.2)
        if t0 < 45:
            for k in range(16):
                if breath(t0 + k * B / 4):
                    continue
                add("drums", shaker(1.0 if k % 2 else .5), t0 + k * B / 4, .2, pan=.3)
        add("bass", sub(root, 1.95), t0, .17)
        if t0 >= 8:
            add("keys", pad(ch, 2.05), t0, .18, rev=.4)
        if 14 <= t0 < 44:
            for off, f in MOTIF[bar % 4]:
                add("keys", mallet(f * 2, 0.9) * .7 + bell(f * 2, 0.9) * .15, t0 + off * B, .13, pan=.15, rev=.4)
        if 40 <= t0 < 44 or 26 <= t0 < 28:
            add("keys", bell(ch[2] * 4, 2.0), t0, .05, rev=.6)
    # breaths and lifts
    add("keys", pad(PROG[1][1], 1.0), 39.5, .25, rev=.5)

    for c in cues:
        k = c["type"]
        if k == "swell":
            add("sfx", sfx(k), c["t"] - 1.0, GAIN[k], rev=.3)
        else:
            add("sfx", sfx(k), c["t"], GAIN[k], rev=.25)

    # light sidechain on bass + keys
    idx = np.arange(N) / SR
    last = np.full(N, -10.0)
    for kt in sorted(kicks):
        last[int(kt * SR):] = kt
    duck = 1 - 0.35 * np.exp(-(idx - last) / 0.12)
    buses["bass"] *= duck
    buses["keys"] *= (1 - 0.15 * np.exp(-(idx - last) / 0.12))

    ir_t = tt(2.4)
    ir = np.stack([lp(noise(2.4), 6000) * np.exp(-ir_t * 2.4) for _ in range(2)]) * 0.05
    wet = np.stack([sg.fftconvolve(send[i], ir[i])[:N] for i in range(2)])
    mix = buses["drums"] + buses["bass"] * .9 + buses["keys"] + buses["sfx"] + wet
    mix = np.stack([hp(mix[i], 35) for i in range(2)])
    mix = mix + 0.6 * np.stack([hp(mix[i], 2500) for i in range(2)])  # gentle air shelf
    ref = np.percentile(np.abs(mix), 99.97)
    mix = np.tanh(mix / ref * 0.6)
    mix *= 0.89 / np.max(np.abs(mix))
    pcm = (mix.T * 32767).astype(np.int16)
    with wave.open(sys.argv[2], "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    print("wrote", sys.argv[2])


main()
