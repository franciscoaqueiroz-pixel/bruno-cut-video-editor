import json
import re
import shutil
import subprocess
import tempfile
import textwrap
import threading
import uuid
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


HOST = "127.0.0.1"
PORT = 8501
MAX_UPLOAD_BYTES = 250 * 1024 * 1024
ALLOWED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
SILENCE_THRESHOLD_DB = -38
MIN_SILENCE_SECONDS = 0.8
PAUSE_MARGIN_SECONDS = 0.2
APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = APP_DIR / "exports"
OUTPUTS = {}
PREVIEWS = {}
WHISPER_MODEL = None
WHISPER_LOCK = threading.Lock()


class ProcessingError(Exception):
    pass


def parse_multipart(content_type, body):
    headers = (
        f"Content-Type: {content_type}\r\n"
        "MIME-Version: 1.0\r\n\r\n"
    ).encode("ascii")
    message = BytesParser(policy=policy.default).parsebytes(headers + body)
    if not message.is_multipart():
        raise ValueError("O formulário enviado não é válido.")

    fields = {}
    video = None
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if name == "video" and part.get_filename():
            video = (part.get_filename(), payload)
        elif name:
            fields[name] = payload.decode("utf-8", errors="replace")

    if video is None:
        raise ValueError("Escolha um vídeo antes de exportar.")
    return fields, video


def parse_trim_range(fields):
    try:
        start = float(fields["start"])
        end = float(fields["end"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("Informe os tempos de início e fim em segundos.") from None

    if start < 0 or end <= start:
        raise ValueError("O fim do trecho precisa ser maior que o início.")
    if end > 3 * 60 * 60:
        raise ValueError("O vídeo não pode ter mais de 3 horas.")
    return start, end


def parse_silence_ranges(stderr, duration):
    ranges = []
    silence_start = None
    for line in stderr.splitlines():
        start_match = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", line)
        if start_match:
            silence_start = max(0.0, float(start_match.group(1)))
            continue
        end_match = re.search(r"silence_end:\s*(-?\d+(?:\.\d+)?)", line)
        if end_match and silence_start is not None:
            silence_end = min(duration, float(end_match.group(1)))
            if silence_end > silence_start:
                ranges.append((silence_start, silence_end))
            silence_start = None

    if silence_start is not None and duration > silence_start:
        ranges.append((silence_start, duration))
    return ranges


def build_keep_ranges(duration, silence_ranges):
    keep_ranges = []
    cursor = 0.0
    for silence_start, silence_end in silence_ranges:
        cut_start = min(duration, silence_start + PAUSE_MARGIN_SECONDS)
        cut_end = max(0.0, silence_end - PAUSE_MARGIN_SECONDS)
        if cut_start > cursor:
            keep_ranges.append((cursor, cut_start))
        cursor = max(cursor, cut_end)
    if cursor < duration:
        keep_ranges.append((cursor, duration))
    return keep_ranges or [(0.0, duration)]


def create_srt(transcript_segments, keep_ranges):
    subtitles = []
    output_offset = 0.0
    for keep_start, keep_end in keep_ranges:
        for segment_start, segment_end, text in transcript_segments:
            start = max(keep_start, segment_start)
            end = min(keep_end, segment_end)
            cleaned_text = " ".join(text.split())
            if end <= start or not cleaned_text:
                continue
            wrapped_text = textwrap.fill(cleaned_text, width=42)
            subtitles.append(
                (
                    output_offset + start - keep_start,
                    output_offset + end - keep_start,
                    wrapped_text,
                )
            )
        output_offset += keep_end - keep_start

    def format_timestamp(seconds):
        milliseconds = max(0, round(seconds * 1000))
        hours, milliseconds = divmod(milliseconds, 3_600_000)
        minutes, milliseconds = divmod(milliseconds, 60_000)
        whole_seconds, milliseconds = divmod(milliseconds, 1000)
        return (
            f"{hours:02}:{minutes:02}:{whole_seconds:02},"
            f"{milliseconds:03}"
        )

    return "\n\n".join(
        f"{index}\n{format_timestamp(start)} --> {format_timestamp(end)}\n{text}"
        for index, (start, end, text) in enumerate(subtitles, start=1)
    )


def get_transcript(video_path):
    global WHISPER_MODEL
    try:
        from faster_whisper import WhisperModel
    except ImportError as error:
        raise ProcessingError(
            "Falta o Whisper. Instale as dependências com: "
            "python3 -m pip install -r requirements.txt"
        ) from error

    try:
        with WHISPER_LOCK:
            if WHISPER_MODEL is None:
                WHISPER_MODEL = WhisperModel(
                    "small",
                    device="cpu",
                    compute_type="int8",
                )
            segments, _ = WHISPER_MODEL.transcribe(
                str(video_path),
                language=None,
                vad_filter=True,
            )
            return [
                (segment.start, segment.end, segment.text)
                for segment in segments
            ]
    except (OSError, RuntimeError) as error:
        raise ProcessingError(
            f"O Whisper não conseguiu carregar o modelo ou transcrever a fala: {error}"
        ) from error


def create_auto_edit(video_data, extension, output_path, ffmpeg):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise ProcessingError(
            "Não encontrei o ffprobe. Instale o FFmpeg completo e tente novamente."
        )

    with tempfile.TemporaryDirectory(dir=OUTPUT_DIR) as temporary_dir:
        temporary_path = Path(temporary_dir)
        source = temporary_path / f"source{extension}"
        captions = temporary_path / "captions.srt"
        source.write_bytes(video_data)

        probe = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type",
                "-of",
                "json",
                str(source),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if probe.returncode != 0:
            detail = probe.stderr.strip()[-1000:] or "arquivo de vídeo inválido"
            raise ProcessingError(f"Não consegui ler o vídeo: {detail}")
        try:
            metadata = json.loads(probe.stdout)
            duration = float(metadata["format"]["duration"])
            stream_types = {
                stream.get("codec_type") for stream in metadata.get("streams", [])
            }
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise ProcessingError("Não consegui identificar a duração do vídeo.") from error
        if duration <= 0 or duration > 3 * 60 * 60:
            raise ProcessingError("O vídeo precisa ter duração entre 0 e 3 horas.")
        if "video" not in stream_types:
            raise ProcessingError("O arquivo não contém uma faixa de vídeo.")
        if "audio" not in stream_types:
            raise ProcessingError("O vídeo não contém áudio para analisar e legendar.")

        silence_result = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-i",
                str(source),
                "-vn",
                "-af",
                f"silencedetect=noise={SILENCE_THRESHOLD_DB}dB:"
                f"d={MIN_SILENCE_SECONDS}",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        if silence_result.returncode != 0:
            detail = silence_result.stderr.strip()[-1000:] or "falha na análise do áudio"
            raise ProcessingError(f"Não consegui analisar os silêncios: {detail}")

        silence_ranges = parse_silence_ranges(silence_result.stderr, duration)
        keep_ranges = build_keep_ranges(duration, silence_ranges)
        if len(keep_ranges) > 300:
            raise ProcessingError(
                "O vídeo tem pausas demais para editar de uma vez. "
                "Divida o vídeo em partes menores e tente novamente."
            )
        transcript = get_transcript(source)
        subtitle_text = create_srt(transcript, keep_ranges)
        caption_count = subtitle_text.count("-->")
        captions.write_text(subtitle_text, encoding="utf-8")

        filters = []
        concat_inputs = []
        for index, (start, end) in enumerate(keep_ranges):
            filters.append(
                f"[0:v:0]trim=start={start:.6f}:end={end:.6f},"
                f"setpts=PTS-STARTPTS[v{index}]"
            )
            filters.append(
                f"[0:a:0]atrim=start={start:.6f}:end={end:.6f},"
                f"asetpts=PTS-STARTPTS,afftdn=nf=-25,"
                f"loudnorm=I=-16:LRA=11:TP=-1.5[a{index}]"
            )
            concat_inputs.append(f"[v{index}][a{index}]")
        filters.append(
            f"{''.join(concat_inputs)}concat=n={len(keep_ranges)}:v=1:a=1"
            "[vout][aout]"
        )
        if caption_count:
            filters.append(
                "[vout]subtitles=filename=captions.srt:"
                "force_style='FontName=Arial,FontSize=22,"
                "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
                "BorderStyle=3,Outline=1,Shadow=0,Alignment=2,MarginV=30'"
                "[vfinal]"
            )
            video_map = "[vfinal]"
        else:
            video_map = "[vout]"
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-filter_complex",
            ";".join(filters),
            "-map",
            video_map,
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
            cwd=temporary_dir,
        )
        if result.returncode != 0:
            detail = result.stderr.strip()[-1200:] or "falha durante a edição"
            raise ProcessingError(f"Não consegui exportar o vídeo editado: {detail}")
        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise ProcessingError("A exportação terminou sem criar um vídeo válido.")
        return caption_count, len(silence_ranges)


class VideoEditorHandler(BaseHTTPRequestHandler):
    def send_json(self, status, data):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            page = (APP_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return

        if path.startswith("/download/"):
            export_path = OUTPUTS.get(path.removeprefix("/download/"))
            if not export_path or not export_path.is_file():
                self.send_json(404, {"error": "Este arquivo não está mais disponível."})
                return
            self.send_video(export_path, download=True)
            return

        if path.startswith("/preview/"):
            preview_path = PREVIEWS.get(path.removeprefix("/preview/"))
            if not preview_path or not preview_path.is_file():
                self.send_json(404, {"error": "Esta prévia não está mais disponível."})
                return
            self.send_video(preview_path)
            return

        self.send_json(404, {"error": "Página não encontrada."})

    def send_video(self, video_path, download=False):
        size = video_path.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match or (not match.group(1) and not match.group(2)):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            first, last = match.groups()
            if first:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
            else:
                suffix_length = int(last)
                start = max(0, size - suffix_length)
            if start >= size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            status = 206

        content_length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(content_length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header(
                "Content-Disposition",
                'attachment; filename="video-cortado.mp4"',
            )
        self.end_headers()
        with video_path.open("rb") as video:
            video.seek(start)
            remaining = content_length
            while remaining:
                chunk = video.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_POST(self):
        request_path = urlparse(self.path).path
        if request_path not in {
            "/api/export",
            "/api/preview",
            "/api/auto-edit",
        }:
            self.send_json(404, {"error": "Página não encontrada."})
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Tamanho do envio inválido."})
            return
        if content_length <= 0 or content_length > MAX_UPLOAD_BYTES + 1024 * 1024:
            self.send_json(
                413,
                {"error": "O vídeo precisa ter até 250 MB."},
            )
            return

        try:
            content_type = self.headers.get("Content-Type", "")
            fields, (filename, video_data) = parse_multipart(
                content_type,
                self.rfile.read(content_length),
            )
            if request_path == "/api/export":
                start, end = parse_trim_range(fields)
            extension = Path(filename).suffix.lower()
            if extension not in ALLOWED_EXTENSIONS:
                raise ValueError(
                    "Formato não suportado. Use MP4, MOV, MKV, WebM, AVI ou M4V."
                )
            if not video_data:
                raise ValueError("O arquivo selecionado está vazio.")
            if len(video_data) > MAX_UPLOAD_BYTES:
                raise ValueError("O vídeo precisa ter até 250 MB.")
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
            return

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.send_json(
                503,
                {"error": "FFmpeg não está instalado. Consulte o README para instalar."},
            )
            return

        OUTPUT_DIR.mkdir(exist_ok=True)
        file_id = uuid.uuid4().hex
        output = OUTPUT_DIR / f"{file_id}.mp4"
        if request_path == "/api/auto-edit":
            try:
                caption_count, silence_count = create_auto_edit(
                    video_data,
                    extension,
                    output,
                    ffmpeg,
                )
            except ProcessingError as error:
                output.unlink(missing_ok=True)
                self.send_json(422, {"error": str(error)})
                return
            except subprocess.TimeoutExpired:
                output.unlink(missing_ok=True)
                self.send_json(
                    504,
                    {"error": "A edição automática demorou demais e expirou."},
                )
                return
            OUTPUTS[file_id] = output
            self.send_json(
                200,
                {
                    "download_url": f"/download/{file_id}",
                    "caption_count": caption_count,
                    "silence_count": silence_count,
                },
            )
            return

        with tempfile.TemporaryDirectory(dir=OUTPUT_DIR) as temporary_dir:
            source = Path(temporary_dir) / f"source{extension}"
            source.write_bytes(video_data)
            command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
            if request_path == "/api/export":
                command.extend(["-ss", str(start)])
            command.extend([
                "-i",
                str(source),
            ])
            if request_path == "/api/export":
                command.extend(["-t", str(end - start)])
            else:
                command.extend(["-vf", "scale=960:-2:force_original_aspect_ratio=decrease"])
            command.extend([
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "28" if request_path == "/api/preview" else "22",
                "-c:a",
                "aac",
                "-b:a",
                "96k" if request_path == "/api/preview" else "128k",
                "-movflags",
                "+faststart",
                str(output),
            ])
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=900,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                output.unlink(missing_ok=True)
                self.send_json(504, {"error": "A exportação demorou demais e expirou."})
                return

        if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            output.unlink(missing_ok=True)
            detail = result.stderr.strip()[-1200:] or "Não foi possível processar o vídeo."
            self.send_json(422, {"error": f"Falha ao exportar: {detail}"})
            return

        if request_path == "/api/preview":
            PREVIEWS[file_id] = output
            self.send_json(200, {"preview_url": f"/preview/{file_id}"})
        else:
            OUTPUTS[file_id] = output
            self.send_json(200, {"download_url": f"/download/{file_id}"})

    def log_message(self, format_string, *args):
        print(f"{self.address_string()} - {format_string % args}")


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), VideoEditorHandler)
    print(f"Editor pronto em http://{HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor encerrado.")
    finally:
        server.server_close()
