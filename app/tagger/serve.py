#!/usr/bin/env python3
"""Avvia il tagger FMP in locale (shortcut dedicati + video locale + YouTube).

POST /api/report  JSON {csv, avversario} → PDF del report partita.
POST /api/clips   JSON {url, clips, filename} → MP4 unico compresso per WhatsApp.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import webbrowser
from pathlib import Path

from standalone import standalone_html

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
VENV_PYTHON = REPO / ".venv" / "bin" / "python"
REPORT_SCRIPT = ROOT.parent / "scripts" / "genera_report.py"
DEFAULT_PORT = 8765
CLIP_LOCK = threading.Lock()
FFMPEG_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
QUALITA_VIDEO = {
    "sd": {
        "width": 854, "yt": 480, "crf": "26", "audio": "96k", "fps": "25",
        "profile": "baseline", "level": "3.1",
    },
    "hd": {
        "width": 1280, "yt": 720, "crf": "22", "audio": "128k", "fps": "30",
        "profile": "main", "level": "4.0",
    },
    "fhd": {
        "width": 1920, "yt": 1080, "crf": "20", "audio": "160k", "fps": "30",
        "profile": "main", "level": "4.1",
    },
}


def _python_for_report() -> str:
    if VENV_PYTHON.exists():
        return str(VENV_PYTHON)
    return sys.executable


def build_report_pdf(csv_text: str, avversario: str, in_casa: bool = True,
                     solo_copertina: bool = False) -> bytes:
    if not REPORT_SCRIPT.exists():
        raise RuntimeError(f"Script report non trovato: {REPORT_SCRIPT}")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        csv_path = tmp_path / "eventi.csv"
        pdf_path = tmp_path / "report.pdf"
        csv_path.write_text(csv_text, encoding="utf-8-sig")
        env = os.environ.copy()
        env.setdefault("MPLCONFIGDIR", str(tmp_path / "mplcache"))
        cmd = [
            _python_for_report(),
            str(REPORT_SCRIPT),
            str(csv_path),
            avversario or "Avversario",
            str(pdf_path),
        ]
        if not in_casa:
            cmd.append("--trasferta")
        if solo_copertina:
            cmd.append("--solo-copertina")
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(REPO),
            env=env,
            timeout=90,
        )
        if result.returncode != 0 or not pdf_path.exists():
            detail = (result.stderr or result.stdout or "generazione PDF fallita").strip()
            raise RuntimeError(detail[-800:] or "generazione PDF fallita")
        return pdf_path.read_bytes()


def _bin(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    venv_bin = VENV_PYTHON.parent / name
    if venv_bin.exists():
        return str(venv_bin)
    raise RuntimeError(f"{name} non trovato. Installa {name} (brew install {name}).")


def _ytdlp_cmd() -> list[str]:
    try:
        return [_bin("yt-dlp")]
    except RuntimeError:
        return [_python_for_report(), "-m", "yt_dlp"]


def _run(cmd: list[str], timeout: int, cwd: str | None = None) -> subprocess.CompletedProcess:
    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(detail[-1200:] or "comando fallito")
    return result


def _safe_filename(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", name or "").strip("._") or "highlights"
    if not stem.lower().endswith(".mp4"):
        stem += ".mp4"
    return stem[:80]


def _parse_clips(raw) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("Seleziona almeno un evento")
    if len(raw) > 80:
        raise ValueError("Massimo 80 clip per volta")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        start = float(item.get("startSec") or 0)
        dur = float(item.get("durationSec") or 0)
        out.append({
            "startSec": max(0.0, start),
            "durationSec": min(180.0, max(0.2, dur)),
        })
    if not out:
        raise ValueError("Nessun clip valido")
    return out


def _parse_quality(valore) -> dict:
    chiave = str(valore or "hd").strip().lower()
    if chiave in ("fullhd", "1080", "1080p"):
        chiave = "fhd"
    if chiave in ("720", "720p"):
        chiave = "hd"
    if chiave in ("480", "480p"):
        chiave = "sd"
    return QUALITA_VIDEO.get(chiave, QUALITA_VIDEO["hd"])


def _youtube_stream_urls(page_url: str, max_height: int = 720) -> tuple[str, str | None]:
    fmt = (
        f"bv*[height<={max_height}]+ba/b[height<={max_height}]/"
        f"bv*[height<={max(max_height, 720)}]+ba/b"
    )
    cmd = _ytdlp_cmd() + [
        "--no-playlist",
        "--no-warnings",
        "-f", fmt,
        "-g",
        page_url,
    ]
    try:
        result = _run(cmd, timeout=90)
    except RuntimeError as exc:
        raise RuntimeError(
            "Download YouTube fallito. Installa yt-dlp nel venv "
            f"(`pip install yt-dlp`). {exc}"
        ) from exc
    lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("yt-dlp non ha restituito uno stream. Controlla il link YouTube.")
    if len(lines) == 1:
        return lines[0], None
    return lines[0], lines[1]


def _http_input_opts() -> list[str]:
    return [
        "-user_agent", FFMPEG_UA,
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
    ]


def _encode_opts(q: dict) -> list[str]:
    return [
        "-vf", f"scale='min({q['width']},iw)':-2,fps={q['fps']},format=yuv420p",
        "-c:v", "libx264",
        "-profile:v", q["profile"],
        "-level", q["level"],
        "-preset", "veryfast",
        "-crf", q["crf"],
        "-c:a", "aac",
        "-b:a", q["audio"],
        "-ac", "2",
        "-ar", "44100",
        "-movflags", "+faststart",
    ]


def _cut_clip(ffmpeg: str, video_url: str, audio_url: str | None,
              start: float, duration: float, dest: Path, q: dict | None = None) -> None:
    q = q or QUALITA_VIDEO["hd"]
    start_s = f"{start:.2f}"
    dur_s = f"{duration:.2f}"
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    if video_url.startswith("http"):
        cmd += _http_input_opts()
    cmd += ["-ss", start_s, "-t", dur_s, "-i", video_url]
    if audio_url:
        if audio_url.startswith("http"):
            cmd += _http_input_opts()
        cmd += ["-ss", start_s, "-t", dur_s, "-i", audio_url, "-map", "0:v:0", "-map", "1:a:0"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0?"]
    cmd += _encode_opts(q) + ["-shortest", str(dest)]
    try:
        _run(cmd, timeout=240)
        return
    except RuntimeError:
        if dest.exists():
            dest.unlink()
    silent = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
    ]
    if video_url.startswith("http"):
        silent += _http_input_opts()
    silent += [
        "-ss", start_s, "-t", dur_s, "-i", video_url,
        "-f", "lavfi", "-t", dur_s, "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-map", "0:v:0", "-map", "1:a:0",
        *_encode_opts(q),
        "-shortest", str(dest),
    ]
    _run(silent, timeout=240)


def _concat_mp4(ffmpeg: str, parts: list[Path], dest: Path) -> None:
    lista = dest.parent / "clips.txt"
    lines = []
    for part in parts:
        path = str(part).replace("'", r"'\''")
        lines.append(f"file '{path}'")
    lista.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(lista),
            "-c", "copy", "-movflags", "+faststart", str(dest),
        ],
        timeout=120,
    )


def _resolve_local_video(filename: str, path_hint: str = "") -> Path:
    """Trova il file sul disco: percorso incollato, altrimenti Spotlight / cartelle usuali."""
    hint = str(path_hint or "").strip().strip('"')
    if hint:
        p = Path(hint).expanduser()
        if p.is_file():
            return p.resolve()
        raise ValueError(f"Percorso non trovato: {hint}")
    name = Path(str(filename or "")).name
    if not name:
        raise ValueError("Nome file mancante")
    found: list[Path] = []
    seen: set[Path] = set()

    def add(p: Path) -> None:
        try:
            resolved = p.resolve()
        except OSError:
            return
        if resolved.is_file() and resolved.name == name and resolved not in seen:
            seen.add(resolved)
            found.append(resolved)

    if sys.platform == "darwin":
        safe = name.replace("\\", "").replace('"', "")
        try:
            result = subprocess.run(
                ["mdfind", f'kMDItemFSName == "{safe}"'],
                capture_output=True, text=True, timeout=10,
            )
            for line in result.stdout.splitlines():
                if line.strip():
                    add(Path(line.strip()))
        except (OSError, subprocess.TimeoutExpired):
            pass
    home = Path.home()
    for folder in (home / "Downloads", home / "Desktop", home / "Movies", home / "Documents"):
        add(folder / name)
    if not found:
        raise ValueError(
            f'Non trovo «{name}» sul disco. In Sorgente incolla il percorso '
            "(Finder: Option + Copia come nome percorso)."
        )
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0]


def build_whatsapp_highlights(clips: list[dict], dest: Path,
                              page_url: str | None = None,
                              source_path: Path | None = None,
                              quality: str = "hd") -> None:
    q = _parse_quality(quality)
    ffmpeg = _bin("ffmpeg")
    if source_path:
        video_url, audio_url = str(source_path), None
    elif page_url:
        video_url, audio_url = _youtube_stream_urls(page_url, q["yt"])
    else:
        raise ValueError("Serve un video locale o un link YouTube")
    parts = []
    for i, clip in enumerate(clips, 1):
        part = dest.parent / f"clip_{i:03d}.mp4"
        print(
            f"[tagger] clip {i}/{len(clips)} "
            f"{clip['startSec']:.1f}+{clip['durationSec']:.1f}s "
            f"{q['width']}p",
            flush=True,
        )
        _cut_clip(
            ffmpeg, video_url, audio_url,
            clip["startSec"], clip["durationSec"], part, q,
        )
        parts.append(part)
    _concat_mp4(ffmpeg, parts, dest)
    if not dest.exists() or dest.stat().st_size < 1000:
        raise RuntimeError("Il video finale e' vuoto")


class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        super().end_headers()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            body = standalone_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/player.html":
            body = (ROOT / "player.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/config":
            self._handle_get_config()
            return
        if path == "/api/session":
            self._handle_get_session()
            return
        if path == "/api/partite":
            self._handle_list_partite()
            return
        if path == "/api/eventi-count":
            self._handle_eventi_count()
            return
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/clips":
            self._handle_clips_request()
            return
        payload = self._read_json()
        if payload is None and path != "/api/report":
            return
        if path == "/api/report":
            if payload is None:
                return
            self._handle_report(payload)
            return
        if path == "/api/partite":
            self._handle_create_partita(payload or {})
            return
        if path == "/api/push":
            self._handle_push(payload or {})
            return
        if path == "/api/config":
            self._handle_save_config(payload or {})
            return
        if path == "/api/session":
            self._handle_save_session(payload or {})
            return
        if path == "/api/session/csv":
            self._handle_save_csv(payload or {})
            return
        self.send_error(404, "Not found")

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 8_000_000:
            self._send_json(400, {"error": "Body mancante o troppo grande"})
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "JSON non valido"})
            return None

    def _handle_report(self, payload: dict) -> None:
        csv_text = str(payload.get("csv") or "")
        avversario = str(payload.get("avversario") or "Avversario").strip() or "Avversario"
        if not csv_text.strip():
            self._send_json(400, {"error": "CSV vuoto"})
            return
        try:
            from push_db import parse_in_casa
            pdf = build_report_pdf(
                csv_text, avversario, parse_in_casa(payload.get("in_casa"), True),
                solo_copertina=bool(payload.get("solo_copertina")),
            )
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(pdf)))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{avversario.replace(chr(34), "")}_report.pdf"',
        )
        self.end_headers()
        self.wfile.write(pdf)
        print(f"[tagger] PDF {len(pdf)} byte per {avversario}", flush=True)

    def _read_clips_multipart(self):
        """FormData: clips (JSON), filename, video (file locale)."""
        try:
            import cgi
        except ImportError:
            self._send_json(500, {"error": "Upload file non supportato su questa Python"})
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._send_json(400, {"error": "Upload vuoto"})
            return None
        if length > 16 * 1024 * 1024 * 1024:
            self._send_json(400, {"error": "Video troppo grande"})
            return None
        env = {
            "REQUEST_METHOD": "POST",
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(length),
        }
        form = cgi.FieldStorage(
            fp=self.rfile, headers=self.headers, environ=env, keep_blank_values=True,
        )
        try:
            clips = json.loads(form.getfirst("clips") or "[]")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "Clip non validi"})
            return None
        payload = {
            "clips": clips,
            "filename": form.getfirst("filename") or "highlights.mp4",
        }
        video_item = form["video"] if "video" in form else None
        if video_item is None or not getattr(video_item, "file", None):
            self._send_json(400, {"error": "File video mancante"})
            return None
        tmpdir = tempfile.mkdtemp(prefix="fmp-src-")
        ext = Path(getattr(video_item, "filename", "") or "video.mp4").suffix or ".mp4"
        src = Path(tmpdir) / f"source{ext}"
        with open(src, "wb") as out:
            shutil.copyfileobj(video_item.file, out, length=1024 * 1024)
        if src.stat().st_size < 1000:
            shutil.rmtree(tmpdir, ignore_errors=True)
            self._send_json(400, {"error": "File video vuoto"})
            return None
        return payload, src, tmpdir

    def _handle_clips_request(self) -> None:
        ctype = (self.headers.get("Content-Type") or "").lower()
        source_path = None
        tmp_hold = None
        if "multipart/form-data" in ctype:
            parsed = self._read_clips_multipart()
            if parsed is None:
                return
            payload, source_path, tmp_hold = parsed
        else:
            payload = self._read_json()
            if payload is None:
                return
        url = str((payload or {}).get("url") or "").strip()
        source_name = str((payload or {}).get("sourceName") or "").strip()
        source_hint = str((payload or {}).get("sourcePath") or "").strip()
        try:
            clips = _parse_clips((payload or {}).get("clips"))
        except (TypeError, ValueError) as exc:
            if tmp_hold:
                shutil.rmtree(tmp_hold, ignore_errors=True)
            self._send_json(400, {"error": str(exc)})
            return
        filename = _safe_filename(str((payload or {}).get("filename") or "highlights.mp4"))
        if source_path is None and (source_name or source_hint):
            try:
                source_path = _resolve_local_video(source_name, source_hint)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
        if source_path is None:
            if not url or not re.search(r"youtube\.com|youtu\.be", url, re.I):
                self._send_json(400, {"error": "Carica un video locale o il link YouTube"})
                return
        if not CLIP_LOCK.acquire(blocking=False):
            if tmp_hold:
                shutil.rmtree(tmp_hold, ignore_errors=True)
            self._send_json(409, {"error": "C'e' gia' un video in elaborazione"})
            return
        try:
            with tempfile.TemporaryDirectory(prefix="fmp-clips-") as tmp:
                dest = Path(tmp) / filename
                origine = str(source_path) if source_path else url
                print(f"[tagger] highlights {len(clips)} clip da {origine}", flush=True)
                build_whatsapp_highlights(
                    clips, dest, page_url=url or None, source_path=source_path,
                    quality=str((payload or {}).get("quality") or "hd"),
                )
                data = dest.read_bytes()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)[:800]})
            return
        finally:
            CLIP_LOCK.release()
            if tmp_hold:
                shutil.rmtree(tmp_hold, ignore_errors=True)
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(data)
        print(f"[tagger] highlights {len(data)} byte ({filename})", flush=True)

    def _handle_list_partite(self) -> None:
        try:
            from push_db import TABELLA_EVENTI, TABELLA_PARTITE, list_partite
            data = list_partite()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, {
            "partite": data,
            "tables": {"partite": TABELLA_PARTITE, "eventi": TABELLA_EVENTI},
        })

    def _handle_eventi_count(self) -> None:
        from urllib.parse import parse_qs, urlparse
        qs = parse_qs(urlparse(self.path).query)
        partita_id = (qs.get("partita_id") or [""])[0]
        if not partita_id:
            self._send_json(400, {"error": "partita_id mancante"})
            return
        try:
            from push_db import count_eventi
            n = count_eventi(partita_id)
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, {"partita_id": partita_id, "count": n})

    def _handle_create_partita(self, payload: dict) -> None:
        try:
            from push_db import create_partita
            row = create_partita(payload)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, {"partita": row})

    def _handle_push(self, payload: dict) -> None:
        try:
            from push_db import aggiorna_sede, create_partita, parse_in_casa, push_eventi
            partita_id = str(payload.get("partita_id") or "").strip()
            create = payload.get("create")
            if create and not partita_id:
                row = create_partita(create)
                partita_id = row["id"]
            events = payload.get("events") or []
            if not isinstance(events, list):
                raise ValueError("events deve essere una lista")
            result = push_eventi(
                partita_id,
                events,
                replace=bool(payload.get("replace", True)),
                fallback_date=str(payload.get("data") or ""),
            )
            if "in_casa" in payload or (isinstance(create, dict) and "in_casa" in create):
                sede = payload.get("in_casa")
                if sede is None and isinstance(create, dict):
                    sede = create.get("in_casa")
                aggiorna_sede(partita_id, parse_in_casa(sede, True))
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, result)

    def _handle_get_config(self) -> None:
        try:
            from config_store import load_config
            data = load_config()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, data)

    def _handle_save_config(self, payload: dict) -> None:
        try:
            from config_store import save_config
            data = save_config(payload)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, data)

    def _handle_get_session(self) -> None:
        try:
            from session_store import load_ultima
            data = load_ultima()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, data or {})

    def _handle_save_session(self, payload: dict) -> None:
        try:
            from session_store import save_session
            result = save_session(payload)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, result)

    def _handle_save_csv(self, payload: dict) -> None:
        try:
            from session_store import save_csv
            result = save_csv(
                str(payload.get("filename") or ""),
                str(payload.get("csv") or ""),
                avversario=str(payload.get("avversario") or ""),
                data=str(payload.get("data") or ""),
            )
        except ValueError as csv_exc:
            self._send_json(400, {"error": str(csv_exc)})
            return
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, result)

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        print(f"[tagger] {self.address_string()} {args[0]}")


def open_app_window(url: str) -> None:
    """Apre Chrome/Edge in modalità app, senza barra dell'indirizzo."""
    if sys.platform == "darwin":
        for name in ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium"):
            if Path(f"/Applications/{name}.app").exists():
                subprocess.Popen(
                    ["open", "-na", name, "--args", f"--app={url}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                print(f"Aperto in {name} senza barra indirizzi.", flush=True)
                return
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("PROGRAMFILES", r"C:\\Program Files")
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\\Program Files (x86)")
        candidates = [
            Path(pf) / "Google/Chrome/Application/chrome.exe",
            Path(pf86) / "Google/Chrome/Application/chrome.exe",
            Path(local) / "Google/Chrome/Application/chrome.exe",
            Path(pf) / "Microsoft/Edge/Application/msedge.exe",
        ]
        for exe in candidates:
            if exe.exists():
                subprocess.Popen([str(exe), f"--app={url}"])
                print(f"Aperto in {exe.name} senza barra indirizzi.", flush=True)
                return
    webbrowser.open(url)


def main() -> None:
    parser = argparse.ArgumentParser(description="Server locale del Tagger FMP")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Apri il browser normale invece della finestra app (senza barra indirizzi)",
    )
    args = parser.parse_args()

    handler = functools.partial(Handler, directory=str(ROOT))
    socketserver.TCPServer.allow_reuse_address = True

    class ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        daemon_threads = True
        allow_reuse_address = True

    with ThreadedServer(("127.0.0.1", args.port), handler) as httpd:
        url = f"http://127.0.0.1:{args.port}/"
        print(f"Tagger FMP pronto: {url}", flush=True)
        print(f"Config:  {ROOT / 'config'}", flush=True)
        print(f"Sessioni:{ROOT / 'sessioni'}", flush=True)
        print("Ctrl+C per chiudere (salva l'ultima sessione su disco).", flush=True)
        if not args.no_browser:
            if args.browser:
                webbrowser.open(url)
            else:
                open_app_window(url)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            try:
                from session_store import SESSION_DIR, flush_last
                info = flush_last()
                if info:
                    print(f"\nSessione salvata: {info['path']}", flush=True)
                else:
                    print(f"\nNessuna sessione da salvare ({SESSION_DIR}).", flush=True)
            except Exception as exc:
                print(f"\nChiusura: {exc}", flush=True)
            print("Chiuso.")


if __name__ == "__main__":
    main()
