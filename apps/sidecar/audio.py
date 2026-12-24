"""Bounded audio reads and display spectrograms for recordings and reference clips."""
import base64
import hashlib
import io
import json
import math
import os
import struct
import threading
from functools import lru_cache
from pathlib import Path
from typing import Literal

import numpy as np
import soundfile as sf

from storage import CatalogError, checked_source, connect


def source(root, kind, source_id):
    table = {"recording": "recordings", "reference": "audio_references"}[kind]
    with connect(root) as db:
        row = db.execute(f"SELECT * FROM {table} WHERE id=?", (source_id,)).fetchone()
        xc = db.execute("SELECT metadata FROM xc_recordings WHERE reference_id=?", (source_id,)).fetchone() if kind == "reference" else None
    if row is None:
        raise CatalogError("not_found")
    return {**dict(row), "kind": kind, "attribution": json.loads(xc[0]) if xc else None}


def add_reference(root, path):
    path = Path(path).expanduser().resolve()
    if path.suffix.lower() not in {".wav", ".flac", ".mp3"}:
        raise CatalogError("reference_format")
    try:
        info, stat = sf.info(path), path.stat()
    except (RuntimeError, OSError):
        raise CatalogError("unreadable_audio") from None
    if info.frames <= 0 or info.channels not in (1, 2):
        raise CatalogError("reference_channels")
    with connect(root) as db:
        row = db.execute("SELECT * FROM audio_references WHERE path=?", (str(path),)).fetchone()
        if row:
            checked_source(row)
            return {**dict(row), "kind": "reference"}
        rid = db.execute("INSERT INTO audio_references(path,seconds,sample_rate,channels,size,mtime_ns) VALUES(?,?,?,?,?,?)",
                         (str(path), info.duration, info.samplerate, info.channels, stat.st_size, stat.st_mtime_ns)).lastrowid
    return source(root, "reference", rid)


def resample(audio, rate):
    if rate == 32000:
        return audio
    from scipy.signal import resample_poly
    gcd = math.gcd(rate, 32000)
    return resample_poly(audio, 32000 // gcd, rate // gcd)


# A decoder can only find a place in an MP3 by reading every frame before it, which on a network disk means
# reading the file from its start for every clip. The byte offset of every MP3_STEP-th frame is therefore kept
# (once per file, in `index_dir`), and a clip is decoded from the nearest kept frame, MP3_WARM frames early so
# that the bit reservoir and the overlap with the previous frame are filled before the wanted samples.
MP3_STEP, MP3_WARM = 64, 40
MP3_BITRATES = {True: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
                False: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
MP3_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
index_dir = None  # set by the server; without it an index lasts only as long as the process
_mp3_lock = threading.Lock()


def _mp3_frame(data, at):
    """(bytes, samples per frame, offset of a Xing tag) of the Layer III frame at `at`, or None."""
    if at + 4 > len(data) or data[at] != 0xFF or data[at + 1] & 0xE0 != 0xE0:
        return None
    version, bitrate, rate = data[at + 1] >> 3 & 3, data[at + 2] >> 4, data[at + 2] >> 2 & 3
    if version == 1 or data[at + 1] >> 1 & 3 != 1 or bitrate in (0, 15) or rate == 3:
        return None
    first, mono = version == 3, data[at + 3] >> 6 == 3
    samples = 1152 if first else 576
    size = samples // 8 * MP3_BITRATES[first][bitrate] * 1000 // MP3_RATES[version][rate] + (data[at + 2] >> 1 & 1)
    side = (17 if mono else 32) if first else (9 if mono else 17)
    return size, samples, 4 + (0 if data[at + 1] & 1 else 2) + side


def _mp3_decode(fetch, index, start, stop):
    """Frames [start, stop) as a (frames, channels) block, from the bytes `fetch(first, last)` returns. It is cut
    at the end of the sound; None when the decoder gave less than that."""
    marks, samples, skip, head, frames, total = index  # marks[i] is frame i * MP3_STEP; the last one is the end of the sound
    # A file without a length in its header is opened with an estimated length; the sound ends where it ends.
    stop = min(stop, total)
    if stop <= start:
        return np.zeros((0, 1 if head[3] >> 6 == 3 else 2), np.float32)
    first = max(0, ((start + skip) // samples - MP3_WARM) // MP3_STEP)
    last = min(len(marks) - 1, -(-((stop + skip) // samples + 2) // MP3_STEP))
    # A leading tag frame tells the decoder how many frames follow; otherwise it guesses from the first frame's
    # bitrate and stops early on variable-bitrate sound. After such a tag it cuts its 529-sample delay.
    size, _, tag = _mp3_frame(head, 0)
    count = min(frames, last * MP3_STEP) - first * MP3_STEP
    lead = (head + bytes(tag - 4) + b"Xing" + (1).to_bytes(4, "big") + count.to_bytes(4, "big")).ljust(size, b"\0")
    begin, offset = start + skip - first * MP3_STEP * samples - 529, int(marks[first])
    if begin < 0:
        # The first 529 samples of a file without a LAME tag: read from the start of the file as it is.
        lead, begin, offset = b"", start, 0
    try:
        block, _ = sf.read(io.BytesIO(lead + fetch(offset, int(marks[last]))), dtype="float32", always_2d=True)
    except (RuntimeError, OSError):
        return None
    block = block[begin:begin + stop - start]
    return block if len(block) == stop - start else None


def _mp3_scan(data):
    """The seek index of a whole MP3 file: (byte offsets of every MP3_STEP-th frame and of the end, samples per
    frame, samples the decoder cuts at the start, header for a tag frame, frames, samples the decoder gives in
    all); None when the file is not plain frames."""
    at = 10 + (data[6] << 21 | data[7] << 14 | data[8] << 7 | data[9]) if data[:3] == b"ID3" else 0
    marks, samples, skip, cut, count, head = [], 0, 0, 0, 0, None
    while (frame := _mp3_frame(data, at)) and at + frame[0] <= len(data):
        size, per, tag = frame
        if head is None:
            samples = per
            # No checksum, 128 (MPEG-1) or 80 kbit/s: room for the tag whatever the sound's bitrate is.
            head = bytes((0xFF, data[at + 1] | 1, 0x90 | data[at + 2] & 0x0C, data[at + 3]))
            if data[at + tag:at + tag + 4] in (b"Xing", b"Info"):
                # The tag frame holds no sound, and after it the decoder cuts its own 529 samples from the start.
                # A LAME extension after the tag's fields adds the encoder's delay there and its padding at the end.
                flags = data[at + tag + 7]
                lame = at + tag + 8 + 4 * (flags & 1) + 2 * (flags & 2) + 25 * (flags & 4) + (flags & 8) // 2
                delay = padding = 0
                if lame + 24 <= at + size and any(data[lame:lame + 9]):
                    delay, padding = data[lame + 21] << 4 | data[lame + 22] >> 4, (data[lame + 22] & 15) << 8 | data[lame + 23]
                skip, cut = delay + 529, delay + max(padding, 529)
                at += size
                continue
        elif per != samples:
            return None
        if count % MP3_STEP == 0:
            marks.append(at)
        count += 1
        at += size
    # Sound must run to the end of the file, bar a cut-off last frame or an ID3v1 tag: the decoder would resync
    # after anything else and find frames this index does not know.
    if not count or not (data[at:at + 3] == b"TAG" or len(data) - at < 1500):
        return None
    return np.array(marks + [at], dtype=np.int64), samples, skip, head, count, count * samples - cut


@lru_cache(maxsize=256)
def _mp3_index(path, size, mtime_ns):
    """The seek index of the MP3 at `path`, or None when clips must be read the slow way. Made on first use by
    reading the file once, checked against the decoder's own seek, and kept in `index_dir`."""
    kept = index_dir and Path(index_dir) / (hashlib.sha256(path.encode()).hexdigest()[:32] + ".npz")
    if kept and kept.is_file():
        try:
            with np.load(kept) as saved:
                if tuple(saved["source"]) == (size, mtime_ns):
                    return (saved["marks"], int(saved["samples"]), int(saved["skip"]), saved["head"].tobytes(),
                            int(saved["frames"]), int(saved["total"])) if len(saved["marks"]) else None
        except (OSError, ValueError, KeyError):
            pass
    index = None
    # ponytail: the file is held in memory once to index it; larger files keep the slow reads. Scan in pieces if
    # recorders that write day-long MP3 files turn up.
    if size <= 1 << 30:
        data = Path(path).read_bytes()
        index = _mp3_scan(data)
        if index:
            # One clip near the end, read both ways: a file this index gets wrong keeps the slow reads. The
            # decoder's own seek is only exact some frames later, so it starts early.
            try:
                with sf.SoundFile(io.BytesIO(data)) as sound:
                    start = sound.frames * 9 // 10
                    stop = min(sound.frames, start + 4 * index[1])
                    early = max(0, start - 2 * MP3_WARM * index[1])
                    sound.seek(early)
                    want = sound.read(stop - early, dtype="float32", always_2d=True)[start - early:]
                got = _mp3_decode(lambda first, last: data[first:last], index, start, stop)
                if got is None or got.shape != want.shape or not len(got) or np.abs(got - want).max() > 1e-4:
                    index = None
            except (RuntimeError, OSError):
                index = None
    if kept:
        try:
            kept.parent.mkdir(parents=True, exist_ok=True)
            temporary = kept.with_suffix(f".{os.getpid()}.tmp.npz")
            marks, samples, skip, head, frames, total = index or (np.zeros(0, np.int64), 0, 0, b"", 0, 0)
            np.savez(temporary, source=np.array([size, mtime_ns], np.int64), marks=marks, samples=samples, skip=skip,
                     head=np.frombuffer(head, np.uint8), frames=frames, total=total)
            os.replace(temporary, kept)
        except OSError:
            pass  # a full or read-only data disk: the index still serves this run
    return index


def _mp3_read(path, start, stop):
    """Frames [start, stop) of an MP3 as a (frames, channels) block, without reading the file up to `start`."""
    path = str(path)
    stat = os.stat(path)
    # One at a time: a page asks for several clips of one file at once, and each would read the whole file.
    with _mp3_lock:
        index = _mp3_index(path, stat.st_size, stat.st_mtime_ns)
    if index:
        def fetch(first, last):
            with open(path, "rb") as file:
                file.seek(first)
                return file.read(last - first)
        block = _mp3_decode(fetch, index, start, stop)
        if block is not None:
            return block
    return sf.read(path, start=start, stop=stop, dtype="float32", always_2d=True)[0]


def _channel_blocks(sound, first, last):
    if sound.format == "MP3":
        # Independent, aligned reads keep byte ranges identical. Include preceding frames
        # in the same read so the MP3 decoder does not insert silence after a seek.
        size = 10 * sound.samplerate
        for start in range(first - first % size, last, size):
            begin = max(0, start - 2 * sound.samplerate)
            block = _mp3_read(sound.name, begin, min(start + size, last))
            yield block[max(start, first) - begin:, 0]
            if len(block) < min(start + size, last) - begin:
                return  # the sound ended before the length the file was opened with
    else:
        sound.seek(first)
        for start in range(first, last, 16384):
            block = sound.read(min(16384, last - start), dtype="float32")
            yield block[:, 0]


def read_samples(path, start=0, stop=None, *, reference=False):
    """Read native-rate mono samples, returning the original rate and channel count."""
    with sf.SoundFile(path) as sound:
        last = sound.frames if stop is None else min(stop, sound.frames)
        if reference or sound.channels == 1:
            if sound.format == "MP3" and start:
                samples = _mp3_read(path, start, last)
                samples = samples[:, 0] if sound.channels == 1 else samples
            else:
                sound.seek(start)
                samples = sound.read(last - start, dtype="float32")
            # Existing stereo reference searches and quizzes use the two-channel average.
            if samples.ndim == 2:
                samples = samples.mean(axis=1)
        else:
            # Keep only one channel in memory even for whole-recording inference.
            samples = np.empty(last - start, dtype=np.float32)
            offset = 0
            for block in _channel_blocks(sound, start, last):
                samples[offset:offset + len(block)] = block
                offset += len(block)
            if offset != len(samples):
                # An MP3 without a length in its header is opened with an estimate, and can end a little earlier.
                if sound.format != "MP3" or not offset:
                    raise CatalogError("unreadable_audio")
                samples = samples[:offset]
        return samples, sound.samplerate, sound.channels


def playback_wav(path):
    """Expose channel zero as a seekable float WAV without copying a whole recording."""
    try:
        info = sf.info(path)
    except (RuntimeError, OSError):
        raise CatalogError("unreadable_audio") from None
    if info.channels == 1:
        return None
    rate, size = info.samplerate, info.frames * 4
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 3, 1, rate, rate * 4, 4, 32)
    if size + 36 <= 0xffffffff:
        header = b"RIFF" + struct.pack("<I", size + 36) + b"WAVE" + fmt + b"data" + struct.pack("<I", size)
    else:
        # RF64 carries 64-bit lengths for recordings longer than the RIFF limit.
        lengths = struct.pack("<IQQQI", 28, size + 72, size, info.frames, 0)
        header = b"RF64\xff\xff\xff\xffWAVEds64" + lengths + fmt + b"data\xff\xff\xff\xff"

    def chunks(start, end):
        if start < len(header):
            yield header[start:end]
        if end <= len(header):
            return
        # A browser's byte range may start or end partway through a sample.
        first, skip = divmod(max(0, start - len(header)), 4)
        remaining = end - max(start, len(header))
        with sf.SoundFile(path) as sound:
            for block in _channel_blocks(sound, first, (end - len(header) + 3) // 4):
                data = block.astype("<f4", copy=False).tobytes()[skip:skip + remaining]
                yield data
                remaining -= len(data)
                skip = 0
        # Silence up to the promised length where an MP3 ends before its estimated length.
        yield bytes(remaining)

    return len(header) + size, chunks


def read_interval(row, start, end, maximum=60, *, native_rate=False):
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= row["seconds"]
            and end - start <= maximum + 1e-9):
        raise CatalogError("invalid_interval")
    path = checked_source(row)
    first, last = math.floor(start * row["sample_rate"]), math.ceil(end * row["sample_rate"])
    reference = "kind" in row.keys() and row["kind"] == "reference"
    try:
        mono, rate, channels = read_samples(path, first, last, reference=reference)
    except (RuntimeError, OSError):
        raise CatalogError("unreadable_audio") from None
    if not len(mono) or not np.isfinite(mono).all():
        raise CatalogError("unreadable_audio")
    checked_source(row)
    return (mono if native_rate else resample(mono, rate)), {
        "requested_start_s": start, "requested_end_s": end,
        "start_s": first / rate, "end_s": (first + len(mono)) / rate,
        **({} if reference else {"channel_index": 0}),
        "source_sample_rate": rate, "source_channels": channels, "sample_rate": rate if native_rate else 32000}


def _mel_power(power, frequencies, rows=256):
    """Map linear FFT power to fixed HTK-mel rows, low to high."""
    to_mel = lambda hz: 2595 * np.log10(1 + hz / 700)
    to_hz = lambda mel: 700 * np.expm1(mel * np.log(10) / 2595)
    edges = to_hz(np.linspace(0, to_mel(frequencies[-1]), rows + 1))
    centers = to_hz((to_mel(edges[:-1]) + to_mel(edges[1:])) / 2)
    result = np.empty((rows, power.shape[1]), dtype=power.dtype)
    bin_width = frequencies[1] - frequencies[0]
    for index, (low, high, center) in enumerate(zip(edges[:-1], edges[1:], centers)):
        first = np.searchsorted(frequencies, low, side="left")
        last = np.searchsorted(frequencies, high, side="right" if index == rows - 1 else "left")
        if high - low >= bin_width and last > first:
            result[index] = power[first:last].max(axis=0)
        else:
            upper = min(np.searchsorted(frequencies, center), len(frequencies) - 1)
            lower = max(0, upper - 1)
            weight = 0 if upper == lower else (center - frequencies[lower]) / (frequencies[upper] - frequencies[lower])
            result[index] = power[lower] * (1 - weight) + power[upper] * weight
    return result


def _frequency_ticks(maximum, scale):
    values = [value for value in (0, 1000, 2000, 4000, 8000, 12000) if value <= maximum]
    if values[-1] != maximum:
        values.append(maximum)
    if scale == "mel":
        denominator = 2595 * math.log10(1 + maximum / 700)
        fraction = lambda hz: 2595 * math.log10(1 + hz / 700) / denominator
    else:
        fraction = lambda hz: hz / maximum
    return [{"frequency_hz": float(value), "row_fraction": fraction(value)} for value in values]


def spectrogram(row, start, end, *, max_columns=1000, scale: Literal["mel", "linear"] = "mel"):
    if scale not in ("mel", "linear"):
        raise ValueError("invalid frequency scale")
    # Display at the native rate: no resampling or scientific-library cold import.
    samples, interval = read_interval(row, start, end, native_rate=True)
    rate = interval['sample_rate']
    size, hop = max(4, round(rate * .016)), max(1, round(rate * .002))
    fft_size = size * 2
    window = np.hanning(size + 1)[:-1].astype(np.float32)
    frequencies = np.fft.rfftfreq(fft_size, 1 / rate)
    included = frequencies <= 12000
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(samples, (size // 2, size)), size)[::hop]
    frames = frames[:math.ceil((end - start) * rate / hop)]
    # Bound FFT working memory even for high-rate field recordings.
    power = np.concatenate([np.abs(np.fft.rfft(chunk * window, n=fft_size, axis=1)[:, included] / window.sum()) ** 2
                            for chunk in np.array_split(frames, max(1, math.ceil(len(frames) / 256)))], axis=0).T
    # Pool into evenly spaced display columns; do not decode an entire field recording.
    width = min(max_columns, power.shape[1])
    edges = np.linspace(0, power.shape[1], width + 1).astype(int)
    power = np.maximum.reduceat(power, edges[:-1], axis=1)
    linear_frequencies = frequencies[included]
    # 256 rows retain useful detail for the reduced-height UI while cutting the
    # common 385-row payload by one third. Narrow low-frequency rows interpolate.
    if scale == "mel":
        power = _mel_power(power, linear_frequencies)
    db = 10 * np.log10(np.maximum(power, 1e-12))
    ceiling = max(-80.0, float(db.max()))
    pixels = (np.clip((db - (ceiling - 70)) / 70, 0, 1) * 255).astype(np.uint8)[::-1]
    maximum = float(linear_frequencies[-1])
    result = {**interval, "width": width, "height": len(power),
            "window": "hann", "window_samples": size, "hop_samples": hop, "fft_samples": fft_size,
            "frequency_scale": scale, "frequency_min_hz": 0.0, "frequency_max_hz": maximum,
            "frequency_ticks": _frequency_ticks(maximum, scale),
            "db_min": ceiling - 70, "db_max": ceiling,
            "pixels": base64.b64encode(pixels.tobytes()).decode("ascii")}
    if scale == "mel":
        result["mel_formula"] = "HTK: 2595 * log10(1 + f / 700)"
    return result
