"""Decode local Ogg voice notes to bounded, in-memory Windows PCM audio."""
import io
import threading
import wave

_decoder = threading.Lock()
RATE = 16000
MAX_SAMPLES = RATE * 30 * 60


def voice_wav(path):
    import av

    if not _decoder.acquire(blocking=False):
        raise ValueError("A voice note is already opening.")
    try:
        output = io.BytesIO()
        with path.open("rb") as source:
            if source.read(4) != b"OggS":
                raise ValueError("Unsupported voice note")
            source.seek(0)
            with av.open(source, format="ogg") as audio:
                stream = audio.streams.audio[0]
                if stream.codec_context.name not in ("opus", "libopus", "vorbis", "libvorbis"):
                    raise ValueError("Unsupported codec")
                converter = av.AudioResampler(format="s16", layout="mono", rate=RATE)
                with wave.open(output, "wb") as wav:
                    wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))

                    def write(frame):
                        for block in converter.resample(frame):
                            if wav.getnframes() + block.samples > MAX_SAMPLES:
                                raise ValueError("Voice note too long")
                            wav.writeframesraw(bytes(block.planes[0])[:2 * block.samples])

                    for frame in audio.decode(stream):
                        write(frame)
                    write(None)
                    if not wav.getnframes():
                        raise ValueError("Empty voice note")
        return output.getvalue()
    finally:
        _decoder.release()
