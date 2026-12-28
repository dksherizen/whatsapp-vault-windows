"""A short synthetic Ogg/Opus test signal, generated offline."""
import io
from array import array

import av


def sample():
    output = io.BytesIO()
    with av.open(output, mode="w", format="ogg") as container:
        stream = container.add_stream("libopus", rate=48000)
        stream.codec_context.layout = "mono"
        for i in range(100):
            frame = av.AudioFrame(format="s16", layout="mono", samples=960)
            frame.sample_rate = 48000
            frame.pts = i * 960
            frame.planes[0].update(array("h", ([300] * 48 + [-300] * 48) * 10).tobytes())
            container.mux(stream.encode(frame))
        container.mux(stream.encode(None))
    return output.getvalue()
