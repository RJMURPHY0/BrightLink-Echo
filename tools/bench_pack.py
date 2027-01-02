"""Convert local speech files into a WER bench pack. No downloads."""

from __future__ import annotations

import argparse
import io
import math
import re
import wave
from pathlib import Path

import numpy as np


def decode(source) -> np.ndarray:
    """Decode local audio to mono 16 kHz float samples with PyAV."""
    import av

    pieces = []
    with av.open(source) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=16000)
        for frame in container.decode(stream):
            pieces.extend(f.to_ndarray().reshape(-1) for f in resampler.resample(frame))
        pieces.extend(f.to_ndarray().reshape(-1) for f in (resampler.resample(None) or []))
    return np.concatenate(pieces).astype(np.float32) if pieces else np.zeros(0, np.float32)


def as_label(value) -> str:
    """A speaker or group id as text. Speaker 0 is a real speaker, not blank."""
    return "" if value is None else " ".join(str(value).split())


def write_wav(path: Path, audio: np.ndarray) -> None:
    samples = (np.clip(audio, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(samples.tobytes())


def convert(parquets: list[str], out: str, text_col: str = "text",
            audio_col: str = "audio", speaker_col: str = "",
            group_col: str = "", group: str = "", max_minutes: float = 0,
            skip_regex: str = "", tree: str = "", ext: str = "flac",
            transcripts: str = "") -> int:
    """Write audio and manifest from local parquet shards or a file tree."""
    if bool(parquets) == bool(tree):
        raise ValueError("choose parquet shards or a tree")
    if not math.isfinite(max_minutes) or max_minutes < 0:
        raise ValueError("max_minutes must be zero or a positive finite number")
    skip = re.compile(skip_regex) if skip_regex else None
    rows = []
    if parquets:
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise RuntimeError("Parquet conversion needs pyarrow. Install it in a separate conversion environment.") from exc
        def parquet_rows():
            for shard in parquets:
                file = pq.ParquetFile(shard)
                for name in (text_col, audio_col, speaker_col, group_col):
                    if name and name not in file.schema_arrow.names:
                        raise ValueError(f"missing parquet column: {name}")
                for batch in file.iter_batches(batch_size=128):
                    for record in batch.to_pylist():
                        text = " ".join(str(record.get(text_col) or "").split())
                        if not text or (skip and skip.search(text)):
                            continue
                        item = record.get(audio_col)
                        if not isinstance(item, dict):
                            raise ValueError("audio column must contain bytes and path")
                        if item.get("bytes") is not None:
                            source = io.BytesIO(item["bytes"])
                        elif item.get("path"):
                            source = str(Path(shard).parent / item["path"])
                        else:
                            raise ValueError("audio row has no bytes or path")
                        yield (source, text,
                               as_label(record.get(speaker_col)) if speaker_col else "",
                               group or (as_label(record.get(group_col)) if group_col else ""))
        rows = parquet_rows()
    else:
        if ext not in ("flac", "wav"):
            raise ValueError("ext must be flac or wav")
        if not transcripts:
            raise ValueError("tree conversion needs transcripts")
        root = Path(tree).resolve()
        files = sorted(root.rglob(f"*.{ext}"))
        by_path = {p.relative_to(root).as_posix(): p for p in files}
        by_id = {}
        for path in files:
            if path.stem in by_id:
                by_id[path.stem] = None
            else:
                by_id[path.stem] = path
        with open(transcripts, encoding="utf-8-sig") as fh:
            for line in fh:
                key, tab, text = line.rstrip("\r\n").partition("\t")
                text = " ".join(text.split())
                if not tab or not text or (skip and skip.search(text)):
                    continue
                path = by_path.get(key.replace("\\", "/")) or by_id.get(key)
                if path is None:
                    raise ValueError(f"missing or ambiguous audio for transcript: {key}")
                rows.append((str(path), text, "", group))
    destination = Path(out)
    destination.mkdir(parents=True, exist_ok=True)
    used = 0
    count = 0
    with (destination / "manifest.tsv").open("w", encoding="utf-8", newline="") as manifest:
        manifest.write("#cols:path\ttext\tspeaker\tgroup\n")
        for source, text, speaker, label in rows:
            audio = decode(source)
            if max_minutes and used + len(audio) > max_minutes * 60 * 16000:
                break
            if not len(audio):
                continue
            filename = f"clip-{count:06d}.wav"
            write_wav(destination / filename, audio)
            manifest.write(f"{filename}\t{text}\t{speaker}\t{label}\n")
            used += len(audio)
            count += 1
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parquet", action="append", default=[], metavar="FILE")
    parser.add_argument("--tree", default="", metavar="DIR")
    parser.add_argument("--ext", default="flac", choices=("flac", "wav"))
    parser.add_argument("--transcripts", default="", metavar="TSV")
    parser.add_argument("--out", required=True, metavar="DIR")
    parser.add_argument("--text-col", default="text")
    parser.add_argument("--audio-col", default="audio")
    parser.add_argument("--speaker-col", default="")
    parser.add_argument("--group-col", default="")
    parser.add_argument("--group", default="")
    parser.add_argument("--max-minutes", type=float, default=0)
    parser.add_argument("--skip-regex", default="")
    args = parser.parse_args()
    try:
        count = convert(args.parquet, args.out, args.text_col, args.audio_col,
                        args.speaker_col, args.group_col, args.group,
                        args.max_minutes, args.skip_regex, args.tree,
                        args.ext, args.transcripts)
    except (ValueError, RuntimeError, OSError) as exc:
        parser.error(str(exc))
    print(f"Wrote {count} clips to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
