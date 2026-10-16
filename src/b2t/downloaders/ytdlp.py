from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from b2t.config import Settings
from b2t.downloaders.base import Downloader
from b2t.models import DownloadResult, SourceRef


def _patch_bilibili_extractor() -> None:
    """
    Patch yt-dlp's BiliBiliIE to prefer reliable UPOS CDN mirrors (e.g. Akamai)
    over mirrors protected by Tencent EdgeOne (mirrorcosov / mirrorcos), which
    consistently return HTTP Error 567 / connection aborts for overseas requests.
    """
    try:
        from yt_dlp.extractor.bilibili import BiliBiliIE
    except ImportError:
        return

    if getattr(BiliBiliIE, "_b2t_mirror_patched", False):
        return

    orig_extract_formats = BiliBiliIE.extract_formats

    def patched_extract_formats(self: Any, play_info: dict[str, Any]) -> list[dict[str, Any]]:
        dash = play_info.get("dash") or {}
        stream_lists: list[list[dict[str, Any]]] = []
        if isinstance(dash.get("video"), list):
            stream_lists.append(dash["video"])
        if isinstance(dash.get("audio"), list):
            stream_lists.append(dash["audio"])

        for s_list in stream_lists:
            for item in s_list:
                if not isinstance(item, dict):
                    continue
                base = item.get("baseUrl") or item.get("base_url") or ""
                backups = item.get("backupUrl") or item.get("backup_url") or []
                if not backups:
                    continue
                # If base URL uses mirrorcos / mirrorcosov, or backup has akam, pick best mirror
                if "cosov" in base or "mirrorcos" in base:
                    chosen = None
                    for b in backups:
                        if "akam" in b:
                            chosen = b
                            break
                    if not chosen:
                        for b in backups:
                            if "cosov" not in b and "mirrorcos" not in b:
                                chosen = b
                                break
                    if chosen:
                        item["baseUrl"] = chosen
                        if "base_url" in item:
                            item["base_url"] = chosen

        for fragment in play_info.get("durl") or []:
            if isinstance(fragment, dict):
                base = fragment.get("url") or ""
                backups = fragment.get("backup_url") or []
                if ("cosov" in base or "mirrorcos" in base) and backups:
                    for b in backups:
                        if "akam" in b or ("cosov" not in b and "mirrorcos" not in b):
                            fragment["url"] = b
                            break

        return orig_extract_formats(self, play_info)

    BiliBiliIE.extract_formats = patched_extract_formats
    BiliBiliIE._b2t_mirror_patched = True


class YtDlpDownloader(Downloader):
    name = "yt-dlp"

    def __init__(self, cookies_from_browser: str | None = None) -> None:
        self.cookies_from_browser = cookies_from_browser

    def download(
        self,
        source: SourceRef,
        settings: Settings,
        *,
        progress=None,
        format_override: str | None = None,
    ) -> DownloadResult:
        if source.kind != "bilibili":
            raise ValueError("yt-dlp downloader only supports bilibili sources")

        settings.ensure_directories()

        try:
            from yt_dlp import YoutubeDL
        except ImportError as exc:
            raise RuntimeError(
                "yt-dlp is not installed. Run `uv sync` to install the core dependencies."
            ) from exc

        _patch_bilibili_extractor()

        ydl_opts = self._build_ydl_opts(source, settings)
        if format_override:
            ydl_opts["format"] = format_override
            if format_override in ("ba/b", "ba", "bestaudio"):
                ydl_opts.pop("merge_output_format", None)
            elif "bv" in format_override:
                ydl_opts.setdefault("merge_output_format", "mp4")

        if progress is not None:
            def progress_hook(data: dict[str, Any]) -> None:
                status = data.get("status")
                if status == "downloading":
                    total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                    downloaded = data.get("downloaded_bytes") or 0
                    stage_progress = (downloaded / total) if total else None
                    progress.running(
                        "downloading",
                        message="downloading",
                        stage_progress=stage_progress,
                        indeterminate=stage_progress is None,
                    )
                elif status == "finished":
                    progress.running("downloading", message="download_finished", stage_progress=1.0)
            ydl_opts["progress_hooks"] = [progress_hook]
            ydl_opts["noprogress"] = False

        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(source.url or f"https://www.bilibili.com/video/{source.bv}", download=True)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            info = ydl.sanitize_info(info)

            video_path = self._resolve_video_path(ydl, info)
            if not video_path.exists():
                raise RuntimeError(f"yt-dlp reported success but no file was found at {video_path}")

        return DownloadResult(
            source=source,
            video_path=video_path,
            title=info.get("title"),
            webpage_url=info.get("webpage_url") or source.url,
            metadata={
                "title": info.get("title"),
                "uploader": info.get("uploader"),
                "duration": info.get("duration"),
                "id": info.get("id"),
                "webpage_url": info.get("webpage_url") or source.url,
            },
        )

    def _build_ydl_opts(self, source: SourceRef, settings: Settings) -> dict[str, Any]:
        ydl_opts: dict[str, Any] = {
            "noplaylist": True,
            "outtmpl": str(settings.downloads_dir / "%(id)s.%(ext)s"),
            "noprogress": True,
            "quiet": True,
            "no_warnings": True,
            "retries": 10,
            "fragment_retries": 10,
            "file_access_retries": 5,
            "socket_timeout": 30,
            "retry_sleep_functions": {
                "http": lambda n: min(2 ** n, 10),
                "fragment": lambda n: min(2 ** n, 10),
            },
        }

        # Transcription only needs the audio track, so download audio-only by
        # default instead of the best video (which can be a multi-GB 4K file
        # that `ffmpeg -vn` immediately discards). Set B2T_KEEP_VIDEO=1 or pass
        # --keep-video to download and keep the full video as well.
        keep_video = os.getenv("B2T_KEEP_VIDEO", "").strip().lower() in {"1", "true", "yes", "on"}
        if keep_video:
            ydl_opts["format"] = "bv*+ba/b"
            ydl_opts["merge_output_format"] = "mp4"
        else:
            ydl_opts["format"] = "ba/bestaudio/best"

        # Support cookies for authenticated access to Bilibili.
        # Priority: B2T_COOKIE_FILE env var > cookies.txt in workspace.
        cookie_file = os.getenv("B2T_COOKIE_FILE")
        if cookie_file:
            cookie_path = Path(cookie_file).expanduser()
        else:
            cookie_path = settings.workspace_root / "cookies.txt"
        if cookie_path.exists():
            ydl_opts["cookiefile"] = str(cookie_path)

        # --cookies-from-browser extracts live cookies directly from a
        # browser profile, which is more reliable than a static cookies.txt
        # for bypassing Bilibili's anti-bot (WBI) checks.
        # Priority: constructor arg > B2T_COOKIES_FROM_BROWSER env var.
        cfbr = self.cookies_from_browser or os.getenv("B2T_COOKIES_FROM_BROWSER")
        if cfbr:
            ydl_opts["cookiesfrombrowser"] = (cfbr,)

        # Bilibili's CDN frequently blocks proxy/VPN nodes, causing 412
        # or SSL errors. Direct connections usually work better.
        # Set B2T_USE_PROXY=1 to re-enable the system proxy if needed.
        use_proxy = os.getenv("B2T_USE_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}
        if not use_proxy:
            ydl_opts["proxy"] = ""

        if source.page is not None:
            ydl_opts["playlist_items"] = str(source.page)
            ydl_opts["noplaylist"] = False
            ydl_opts["outtmpl"] = str(settings.downloads_dir / "%(id)s.%(playlist_index)02d.%(ext)s")
        return ydl_opts

    def _resolve_video_path(self, ydl: Any, info: dict[str, Any]) -> Path:
        prepared = Path(ydl.prepare_filename(info))
        if prepared.exists():
            return prepared

        merged_mp4 = prepared.with_suffix(".mp4")
        if merged_mp4.exists():
            return merged_mp4

        requested_downloads = info.get("requested_downloads") or []
        for requested in requested_downloads:
            filepath = requested.get("filepath")
            if filepath and Path(filepath).exists():
                return Path(filepath)

        return prepared
