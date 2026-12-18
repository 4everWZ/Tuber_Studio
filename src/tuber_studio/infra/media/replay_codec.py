"""Local, timestamp-preserving recording compression and highlight extraction."""

from __future__ import annotations

import asyncio
import math
import os
import shutil
import subprocess
import tempfile
from array import array
from dataclasses import dataclass, field
from pathlib import Path

from ...core.validation import linked

# VBV and the reservation share one bitrate budget. Only one new file exists,
# including during faststart and the atomic link into its final location.
_VIDEO_BPS = 4_000_000
_AUDIO_BPS = 160_000
_BUFFER_BITS = 4_000_000
_MUX_OVERHEAD = 512 * 1024


@dataclass(frozen=True)
class ReplayMedia:
    duration_ms: int
    size_bytes: int
    video_codec: str
    audio_codec: str
    width: int
    height: int


@dataclass(frozen=True)
class _Cut:
    source: Path
    start_ms: int
    end_ms: int
    picture_start: float = 0


def _local(path: Path) -> Path:
    # The caller chooses an owned root. Don't follow aliases or network paths.
    if (
        str(path).startswith(("//", "\\\\"))
        or ".." in path.parts
        or any(":" in part for part in path.parts[int(bool(path.anchor)) :])
    ):
        raise ValueError("录播仅支持本地文件")
    if linked(path) or any(linked(parent) for parent in path.parents):
        raise ValueError("录播路径含重定向")
    return path.absolute()


def _input(source: Path) -> list[str]:
    if not source.is_file():
        raise ValueError("录播源文件缺失")
    with source.open("rb") as stream:
        prefix = stream.read(12)
    if prefix.startswith(b"\x1a\x45\xdf\xa3"):
        demuxer = ["-f", "matroska"]
    elif prefix[4:8] == b"ftyp":
        demuxer = ["-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0"]
    else:
        raise ValueError("录播缺少独立的 WebM 或 MP4 文件头")
    return ["-protocol_whitelist", "file", *demuxer, "-i", str(source)]


def _milliseconds(seconds: str) -> int:
    return round(float(seconds) * 1000)


@dataclass
class _Timeline:
    """Live WebM often omits the duration. Only a mid-segment cut needs its frame times."""

    cut_ms: int = 0
    streams: dict[int, dict] = field(default_factory=dict)
    ends: dict[int, int] = field(default_factory=dict)
    timestamps: dict[int, array] = field(default_factory=dict)
    padding: dict[int, int] = field(default_factory=dict)
    origin: int = 0

    def read(self, line: bytes) -> None:
        kind, *fields = line.decode("ascii").rstrip().split("|")
        row = dict(item.split("=", 1) for item in fields if "=" in item)
        if kind == "packet":
            index = int(row["stream_index"])
            if row["pts_time"] == "N/A":
                return
            if self.cut_ms:
                if index not in self.timestamps:
                    self.timestamps[index] = array("d")
                self.timestamps[index].append(float(row["pts_time"]))
            for key, value in row.items():
                if key.endswith("discard_padding"):
                    self.padding[index] = int(value)
            end = _milliseconds(row["pts_time"])
            if row["duration_time"] != "N/A":
                end += _milliseconds(row["duration_time"])
            self.ends[index] = max(self.ends.get(index, end), end)
        elif kind == "stream":
            self.streams[int(row["index"])] = row
        elif kind == "format":
            if row["start_time"] != "N/A":
                self.origin = _milliseconds(row["start_time"])
        elif kind:
            raise ValueError("录播容器不完整或损坏")

    def result(self, size: int) -> tuple[ReplayMedia, float]:
        tracks = {row["codec_type"]: (row, self.ends.get(index)) for index, row in self.streams.items()}
        if len(self.streams) != 2 or set(tracks) != {"video", "audio"}:
            raise ValueError("录播须同时包含一路现场画面和一路原声")
        video, v_end = tracks["video"]
        audio, a_end = tracks["audio"]
        if v_end is None or a_end is None or v_end < self.origin or a_end <= self.origin:
            raise ValueError("录播缺少可用音画时间戳")
        if discarded := self.padding.get(int(audio["index"])):
            a_end -= round(discarded * 1000 / int(audio["sample_rate"]))
        # Include the picture already on screen at the cut. A static tab can
        # hold the same frame for seconds without submitting another packet.
        frames = self.timestamps.get(int(video["index"]), ())
        previous = max((t for t in frames if t <= (self.cut_ms + self.origin) / 1000), default=0)
        media = ReplayMedia(
            max(v_end, a_end) - self.origin,
            size,
            video["codec_name"],
            audio["codec_name"],
            int(video["width"]),
            int(video["height"]),
        )
        return media, max(0.0, previous - self.origin / 1000)


def _consume(process: subprocess.Popen, timeline: _Timeline | None) -> None:
    # Neither tool should write diagnostics at error level on a good recording.
    # Never surface the filesystem paths, metadata or media content in diagnostics.
    with process.stdout as lines:
        for line in lines:
            if timeline is None:
                raise ValueError("录播编码失败，请检查音画完整性和磁盘空间")
            try:
                timeline.read(line)
            except (KeyError, UnicodeDecodeError, OverflowError, ValueError):
                raise ValueError("录播缺段或音画时间戳损坏") from None
    if process.wait():
        raise ValueError("录播处理失败，请检查媒体和编解码器")


async def _run(binary: str, args: list[str], timeline: _Timeline | None = None) -> None:
    executable = shutil.which(binary)
    if not executable:
        raise ValueError(f"缺少 {binary}，无法处理录播")
    # Also support Studio's Windows selector loop (no asyncio subprocess transport).
    with subprocess.Popen(
        [executable, "-v", "error", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        reader = asyncio.create_task(asyncio.to_thread(_consume, process, timeline))
        try:
            await asyncio.shield(reader)
        finally:
            if process.poll() is None:
                process.kill()
            await asyncio.gather(reader, return_exceptions=True)


def _streams(parts: list[_Cut], canvas: ReplayMedia) -> str:
    # Subtract the SAME cut point from both tracks. Normalizing the tracks
    # independently to STARTPTS would erase a delayed microphone/player onset.
    width, height = canvas.width + canvas.width % 2, canvas.height + canvas.height % 2
    filters = []
    for index, cut in enumerate(parts):
        begin, finish = f"{cut.start_ms / 1000:.3f}", f"{cut.end_ms / 1000:.3f}"
        filters.extend(
            (
                f"[{index}:v]trim=start={cut.picture_start:.6f}:end={finish},setpts='max(0,PTS-{begin}/TB)',"
                f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1[v{index}]",
                f"[{index}:a]atrim=start={begin}:end={finish},asetpts=PTS-{begin}/TB,"
                f"aresample=48000:async=1:first_pts=0[a{index}]",
            )
        )
    links = "".join(f"[v{i}][a{i}]" for i in range(len(parts)))
    filters.append(f"{links}concat=n={len(parts)}:v=1:a=1[v][a]")
    return ";".join(filters)


class ReplayCodec:
    @staticmethod
    def estimate_bytes(duration_ms: int) -> int:
        if type(duration_ms) is not int or duration_ms <= 0:
            raise ValueError("录播时长必须为正整数毫秒")
        payload = math.ceil((_VIDEO_BPS + _AUDIO_BPS) * duration_ms / 8000)
        return math.ceil(payload * 1.1) + _BUFFER_BITS // 8 + _MUX_OVERHEAD

    async def probe(self, path: Path) -> ReplayMedia:
        media, _ = await self._measure(_local(path), 0)
        return media

    async def _measure(self, source: Path, cut_ms: int) -> tuple[ReplayMedia, float]:
        stats = _Timeline(cut_ms=cut_ms)
        await _run(
            "ffprobe",
            [
                "-show_entries",
                "stream=index,codec_name,codec_type,width,height,sample_rate:"
                "packet=stream_index,pts_time,duration_time:packet_side_data=discard_padding:format=start_time",
                "-of",
                "compact",
                *_input(source),
            ],
            stats,
        )
        return stats.result(source.stat().st_size)

    async def compress(self, source: Path, target: Path) -> ReplayMedia:
        info = await self.probe(source)
        return await self._encode([_Cut(_local(source), 0, info.duration_ms)], info, target)

    async def extract(self, parts: list[tuple[Path, int, int]], target: Path) -> ReplayMedia:
        if not parts:
            raise ValueError("高光没有可用录播段")
        selected = []
        canvas = None
        for path, start, end in parts:
            source = _local(path)
            if type(start) is not int or type(end) is not int or not 0 <= start < end:
                raise ValueError("高光入出点超出实际录播段")
            info, picture_start = await self._measure(source, start)
            if end > info.duration_ms:
                raise ValueError("高光入出点超出实际录播段")
            canvas = canvas or info
            selected.append(_Cut(source, start, end, picture_start))
        return await self._encode(selected, canvas, target)

    async def _encode(self, parts: list[_Cut], canvas: ReplayMedia, target: Path) -> ReplayMedia:
        destination = _local(target)
        if destination.exists():
            raise ValueError("目标录播已存在，拒绝覆盖")
        duration = sum(part.end_ms - part.start_ms for part in parts)
        limit = self.estimate_bytes(duration)
        args = ["-nostdin", "-xerror", "-filter_complex_threads", "1"]
        for part in parts:
            args.extend(["-threads", "1", *_input(part.source)])
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=".replay-", suffix=".part", delete=False
        ) as tmp:
            staging = Path(tmp.name)
        try:
            await _run(
                "ffmpeg",
                [
                    *args,
                    "-filter_complex",
                    _streams(parts, canvas),
                    "-map",
                    "[v]",
                    "-map",
                    "[a]",
                    "-map_metadata",
                    "-1",
                    "-map_chapters",
                    "-1",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "2",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "22",
                    "-maxrate",
                    str(_VIDEO_BPS),
                    "-bufsize",
                    str(_BUFFER_BITS),
                    "-pix_fmt",
                    "yuv420p",
                    "-fps_mode",
                    "vfr",
                    "-enc_time_base:v",
                    "1/1000",
                    "-bf",
                    "0",
                    # The final VFR packet can have zero duration after concat. Give the
                    # held picture a real interval so MP4 readers won't discard it.
                    "-bsf:v",
                    f"setts=duration='if(gt(NEXT_PTS,PTS),NEXT_PTS-PTS,max(1,{duration}/1000/TB-PTS))'",
                    "-c:a",
                    "aac",
                    "-b:a",
                    str(_AUDIO_BPS),
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-t",
                    f"{duration / 1000:.3f}",
                    "-fs",
                    str(limit - _MUX_OVERHEAD),
                    "-movflags",
                    "+faststart",
                    "-f",
                    "mp4",
                    "-y",
                    str(staging),
                ],
            )
            result = await self.probe(staging)
            if (result.video_codec, result.audio_codec) != ("h264", "aac"):
                raise ValueError("录播编码与回放要求不符")
            if abs(result.duration_ms - duration) > 80 or result.size_bytes > limit:
                raise ValueError("录播成片时长或文件大小与预期不符")
            # A hard link is no-clobber and consumes no second copy of the encoded file.
            os.link(staging, destination)
            return result
        finally:
            staging.unlink(missing_ok=True)
