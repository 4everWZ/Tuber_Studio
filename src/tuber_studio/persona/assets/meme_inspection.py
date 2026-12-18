"""Bounded native validation of original gallery image bytes."""

import asyncio
import json
import shutil
import sys
from pathlib import Path

from ...core.models import MAX_MEME_BYTES
from ...core.validation import linked

MAX_BYTES = MAX_MEME_BYTES
MAX_PIXELS = 4096 * 4096
MAX_FRAMES = 300

def _format(content, mime=None):
    if not isinstance(content, bytes) or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("表情须为非空图片字节，最大8MiB")
    if content.startswith((b"GIF87a", b"GIF89a")):
        actual, extension, demuxer, codec = "image/gif", "gif", "gif", "gif"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        actual, extension, demuxer, codec = "image/png", "png", "image2pipe", "png"
    elif content.startswith(b"\xff\xd8\xff"):
        actual, extension, demuxer, codec = "image/jpeg", "jpg", "image2pipe", "mjpeg"
    elif content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        actual, extension, demuxer, codec = "image/webp", "webp", "image2pipe", "webp"
    else:
        raise ValueError("仅支持真实PNG、JPEG、GIF、WebP图片；不接受URL、路径或SVG")
    if mime is not None and mime != actual:
        raise ValueError("图片MIME与实际字节不一致")
    return actual, extension, demuxer, codec


def _file_bytes(path):
    if linked(path):
        raise ValueError("表情文件不能使用链接")
    with path.open("rb") as handle:
        content = handle.read(MAX_BYTES + 1)
    if not 0 < len(content) <= MAX_BYTES:
        raise ValueError("表情文件超过8MiB或为空")
    return content


class ImageInspector:
    """Bounded native decode; the original bytes, including GIF frames, survive."""

    def __init__(self):
        self.binary = shutil.which("ffprobe")
        self.gate = asyncio.Semaphore(1)

    async def inspect(self, content, *, mime=None):
        actual, extension, demuxer, codec = _format(content, mime)
        if extension == "gif":
            command = [sys.executable, "-I", "-B", str(Path(__file__).with_name("meme_gif.py")),
                       str(MAX_BYTES), str(MAX_FRAMES), str(MAX_PIXELS)]
        elif self.binary:
            command = [self.binary, "-v", "error", "-max_alloc", "67108864", "-protocol_whitelist", "pipe",
                       "-f", demuxer, "-read_intervals", f"%+#{MAX_FRAMES + 1}", "-count_frames",
                       "-show_entries", "stream=codec_name,width,height,nb_read_frames", "-of", "json", "-i", "pipe:0"]
        else:
            raise ValueError("缺少ffprobe，无法验证上传图片；未安装额外依赖")
        async with self.gate:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            async def read(stream):
                result = bytearray()
                while chunk := await stream.read(8192):
                    result.extend(chunk)
                    if len(result) > 32768:
                        raise ValueError("图片解码输出超限")
                return bytes(result)

            async def write():
                try:
                    process.stdin.write(content)
                    await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    process.stdin.close()

            tasks = [
                asyncio.create_task(write()),
                asyncio.create_task(read(process.stdout)),
                asyncio.create_task(read(process.stderr)),
            ]
            try:
                async with asyncio.timeout(15):
                    _, output, errors = await asyncio.gather(*tasks)
                    await process.wait()
                if process.returncode or errors.strip():
                    raise ValueError("图片不能完整解码，未登记")
                metadata = json.loads(output)
                if extension == "gif":
                    if "error" in metadata:
                        raise ValueError(metadata["error"])
                    width, height, frames = metadata["width"], metadata["height"], metadata["frames"]
                else:
                    streams = metadata["streams"]
                    if len(streams) != 1 or streams[0].get("codec_name") != codec:
                        raise ValueError("图片解码格式与声明不一致")
                    row = streams[0]
                    width, height, frames = row["width"], row["height"], int(row["nb_read_frames"])
                if (
                    type(width) is not int
                    or type(height) is not int
                    or not 0 < width <= 4096
                    or not 0 < height <= 4096
                    or width * height > MAX_PIXELS
                    or not 0 < frames <= MAX_FRAMES
                ):
                    raise ValueError("图片尺寸或帧数超过限额")
                return {
                    "mime_type": actual,
                    "extension": extension,
                    "width": width,
                    "height": height,
                    "frames": frames,
                    "animated": frames > 1,
                }
            except (KeyError, TypeError, json.JSONDecodeError):
                raise ValueError("图片元信息无效") from None
            except TimeoutError:
                raise ValueError("图片验证达到15秒期限，未登记") from None
            finally:
                if process.returncode is None:
                    process.kill()
                await process.wait()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
