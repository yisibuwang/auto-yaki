"""Standalone external FineSub (https://github.com/caca2331/finesub) adapter.

Allows users who prefer pure CLI FineSub over the Nonoka Sub X desktop workstation
to use their independently installed FineSub environment without bundling any FineSub code.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

from ..db.models import NonokaStatus
from ..system.process import hidden_subprocess_kwargs, terminate_process_tree
from .base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest

_SRT_TIME_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)


def _srt_ts_to_sec(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_srt_to_edit_document(srt_text: str, *, video_id: str, title: str = "") -> dict[str, Any]:
    """Convert a standard bilingual or monolingual SRT file into our unified EditDocument shape."""
    blocks = re.split(r"\r?\n\r?\n+", srt_text.strip())
    subtitles: list[dict[str, Any]] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        time_idx = 0 if "-->" in lines[0] else 1
        if time_idx >= len(lines):
            continue
        m = _SRT_TIME_RE.search(lines[time_idx])
        if not m:
            continue
        t0 = _srt_ts_to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
        t1 = _srt_ts_to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
        text_lines = lines[time_idx + 1 :]
        if not text_lines:
            continue
        if len(text_lines) >= 2:
            zh, ja = text_lines[0], "\n".join(text_lines[1:])
        else:
            zh, ja = text_lines[0], ""
        subtitles.append({"t0": t0, "t1": t1, "zh": zh, "ja": ja})

    return {
        "schema": 1,
        "rev": 0,
        "video_id": video_id,
        "title": title,
        "subtitles": subtitles,
        "track_meta": {
            "name": "主说话人",
            "ja": {"hidden": False, "style": "origin"},
            "zh": {"hidden": False, "style": "cn"},
        },
        "tracks": [],
        "effects": [],
        "styles": "",
    }


class FinesubDetector:
    """Probes an independently installed caca2331/finesub CLI or Python environment."""

    def __init__(
        self,
        *,
        cli_override: str | Path | None = None,
        work_dir_override: str | Path | None = None,
    ) -> None:
        self.cli_override = str(cli_override).strip() if cli_override else ""
        self.work_dir_override = Path(work_dir_override).expanduser() if work_dir_override else None

    def _resolve_command(self) -> list[str]:
        if self.cli_override:
            p = Path(self.cli_override).expanduser()
            if p.is_file():
                if p.name.lower().startswith("python"):
                    return [str(p), "-m", "finesub"]
                return [str(p)]
            found = shutil.which(self.cli_override)
            if found:
                return [found]

        env_bin = os.environ.get("FINESUB_CLI", "").strip()
        if env_bin:
            found = shutil.which(env_bin) or (env_bin if Path(env_bin).is_file() else "")
            if found:
                return [found]

        if self.work_dir_override and self.work_dir_override.is_dir():
            for rel in (
                ".venv/Scripts/finesub.exe",
                ".venv/Scripts/python.exe",
                "venv/Scripts/finesub.exe",
                "venv/Scripts/python.exe",
            ):
                cand = self.work_dir_override / rel
                if cand.is_file():
                    return [str(cand), "-m", "finesub"] if "python" in cand.name.lower() else [str(cand)]

        from_path = shutil.which("finesub")
        if from_path:
            return [from_path]
        return []

    def detect(self) -> EngineDetectionResult:
        cmd = self._resolve_command()
        if not cmd:
            return EngineDetectionResult(
                status=NonokaStatus.NOT_INSTALLED,
                message=(
                    "未检测到独立安装的 FineSub CLI（github.com/caca2331/finesub）。"
                    "请先安装 FineSub 并在设置中填写 `finesub.exe` 或其 `.venv` 路径。"
                ),
                details={"engine_kind": "finesub"},
            )
        return EngineDetectionResult(
            status=NonokaStatus.READY,
            message="独立 FineSub CLI 外部引擎已就绪。",
            python_path=" ".join(cmd),
            data_dir=str(self.work_dir_override) if self.work_dir_override else "",
            details={"engine_kind": "finesub", "command": cmd},
        )


class FinesubExternalAdapter(SubtitleEngineAdapter):
    """Runs caca2331/finesub CLI asynchronously and exposes the same SubtitleEngineAdapter interface."""

    def __init__(self, detector: FinesubDetector, *, extra_args: str = "") -> None:
        self._detector = detector
        self._extra_args = extra_args.strip()
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._documents: dict[str, dict[str, Any]] = {}

    def detect(self) -> EngineDetectionResult:
        return self._detector.detect()

    def start_session(self) -> dict[str, Any]:
        det = self.detect()
        if not det.can_run_ai:
            raise RuntimeError(det.message)
        return {"engine_kind": "finesub", "ready": True}

    def stop_session(self) -> None:
        return None

    def build_command(self, base_cmd: list[str], req: SubtitleTaskRequest, out_dir: Path) -> list[str]:
        """Build CLI invocation matching `caca2331/finesub` argument names."""
        gpu_tier = (req.gpu_tier or "auto").strip().lower() or "auto"
        device = "cpu" if gpu_tier == "cpu" else ((req.device or "cuda").strip().lower() or "cuda")
        cmd = [
            *base_cmd,
            str(req.media_path.resolve()),
            "-o",
            str(out_dir),
            "--stage",
            req.target or "final-srt",
            "--language",
            req.language or "ja",
            "--gpu-tier",
            gpu_tier,
            "--device",
            device,
        ]
        if not req.separate:
            cmd.append("--no-separate")
        diarize = (req.diarization or "off").strip().lower()
        if diarize in {"off", "acoustics", "judge-text", "judge-audio"}:
            cmd.extend(["--diarize", diarize])
        if (
            isinstance(req.diarization_max_speakers, int)
            and not isinstance(req.diarization_max_speakers, bool)
            and 1 <= req.diarization_max_speakers <= 32
            and diarize != "off"
        ):
            cmd.extend(["--diarize-max-speakers", str(req.diarization_max_speakers)])
        knowledge = (req.knowledge or "none").strip().lower()
        if knowledge in {"none", "read", "update"}:
            cmd.extend(["--knowledge", knowledge])
        if req.correction_media in {"text", "audio", "video"}:
            cmd.extend(["--llm-media", req.correction_media])
        if req.correction_retrieval in {"none", "local", "native"}:
            cmd.extend(["--llm-retrieval", req.correction_retrieval])
        if req.correction_difficulty in {"quality", "intermediate", "efficiency"}:
            cmd.extend(["--llm-difficulty", req.correction_difficulty])
        if req.correction_fast in {"auto", "off"}:
            cmd.extend(["--llm-fast", req.correction_fast])
        if req.correction_extra_style.strip():
            cmd.extend(["--extra-style", req.correction_extra_style.strip()[:4000]])
        if req.correction_extra_info.strip():
            cmd.extend(["--extra-info", req.correction_extra_info.strip()[:4000]])
        if req.llm_model:
            cmd.extend(["--llm-model", req.llm_model.strip()])
        if self._extra_args:
            try:
                raw_tokens = shlex.split(self._extra_args, posix=False)
            except ValueError:
                raw_tokens = self._extra_args.split()
            for tok in raw_tokens:
                if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in {'"', "'"}:
                    cmd.append(tok[1:-1])
                else:
                    cmd.append(tok)
        return cmd

    def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
        det = self.detect()
        if not det.can_run_ai:
            raise RuntimeError(det.message)
        base_cmd: list[str] = list(det.details.get("command") or [])
        task_id = uuid.uuid4().hex
        out_dir = req.media_path.parent / "finesub_out" / task_id[:8]
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = self.build_command(base_cmd, req, out_dir)

        state: dict[str, Any] = {
            "task_id": task_id,
            "state": "running",
            "stage": "finesub",
            "progress": 0.05,
            "events": [],
            "error": None,
            "proc": None,
            "cancelled": False,
        }
        with self._lock:
            self._tasks[task_id] = state

        def _runner() -> None:
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=det.data_dir if (det.data_dir and Path(det.data_dir).is_dir()) else str(req.media_path.parent),
                    **hidden_subprocess_kwargs(),
                )
                with self._lock:
                    state["proc"] = proc
                    was_cancelled = bool(state.get("cancelled"))
                if was_cancelled:
                    terminate_process_tree(proc)
                assert proc.stdout is not None
                cursor = 0
                tail: list[str] = []
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    cursor += 1
                    tail.append(line)
                    if len(tail) > 30:
                        tail = tail[-30:]
                    with self._lock:
                        state["events"].append({"cursor": cursor, "type": "log", "payload": {"message": line}})
                rc = proc.wait()
                with self._lock:
                    if state.get("cancelled"):
                        state["state"] = "cancelled"
                        state["error"] = {"message": "Cancelled by user"}
                        return
                if rc != 0:
                    raise RuntimeError(f"FineSub exited with code {rc}: " + " | ".join(tail[-5:]))

                # Locate resulting correction.json or .srt
                doc = self._load_output_document(out_dir, video_id=req.video_id, title=req.media_path.stem)
                with self._lock:
                    self._documents[req.video_id] = doc
                    state["state"] = "completed"
                    state["progress"] = 1.0
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    if state.get("cancelled"):
                        state["state"] = "cancelled"
                        state["error"] = {"message": "Cancelled by user"}
                    else:
                        state["state"] = "failed"
                        state["error"] = {"message": str(exc)}
            finally:
                with self._lock:
                    state["proc"] = None

        threading.Thread(target=_runner, name=f"finesub-{task_id[:8]}", daemon=True).start()
        return {"task_id": task_id, "state": "running"}

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        proc: subprocess.Popen[str] | None = None
        with self._lock:
            st = self._tasks.get(task_id)
            if not st:
                return {"task_id": task_id, "state": "cancelled"}
            st["cancelled"] = True
            proc = st.get("proc")
        if proc is not None and proc.poll() is None:
            terminate_process_tree(proc)
        return {"task_id": task_id, "state": "cancelled"}

    @staticmethod
    def _load_output_document(out_dir: Path, *, video_id: str, title: str) -> dict[str, Any]:
        for corr in sorted(out_dir.rglob("*correction*.json")):
            try:
                raw = json.loads(corr.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("lines"), list):
                    subs = [
                        {
                            "t0": float(ln.get("start", 0.0)),
                            "t1": float(ln.get("end", 0.0)),
                            "ja": str(ln.get("source") or ""),
                            "zh": str(ln.get("translation") or ""),
                        }
                        for ln in raw["lines"]
                    ]
                    return {
                        "schema": 1,
                        "rev": 0,
                        "video_id": video_id,
                        "title": title,
                        "subtitles": subs,
                        "track_meta": {
                            "name": "主说话人",
                            "ja": {"hidden": False, "style": "origin"},
                            "zh": {"hidden": False, "style": "cn"},
                        },
                        "tracks": [],
                        "effects": [],
                        "styles": "",
                    }
            except Exception:  # noqa: BLE001
                continue

        srts = sorted(out_dir.rglob("*.srt"), key=lambda p: (0 if "final" in p.name.lower() else 1, -p.stat().st_size))
        if srts:
            return parse_srt_to_edit_document(
                srts[0].read_text(encoding="utf-8", errors="replace"),
                video_id=video_id,
                title=title,
            )
        raise FileNotFoundError(f"FineSub finished but no .srt or correction.json found in {out_dir}")

    def get_task_status(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            st = self._tasks.get(task_id)
            if not st:
                return {"task_id": task_id, "state": "failed", "error": {"message": "Unknown task"}}
            return {
                "task_id": task_id,
                "state": st["state"],
                "stage": st["stage"],
                "progress": st["progress"],
                "error": st["error"],
            }

    def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
        with self._lock:
            st = self._tasks.get(task_id)
            evs = [e for e in (st["events"] if st else []) if int(e["cursor"]) > after]
        return {"events": evs}

    def get_document(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            doc = self._documents.get(video_id)
        if doc is None:
            raise FileNotFoundError(f"FineSub document not found for {video_id}")
        return doc

    def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._documents[video_id] = document
        return document

    def llm_complete(
        self,
        *,
        role: str,
        messages: list[dict[str, str]],
        max_tokens: int = 2048,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        raise RuntimeError("Standalone FineSub CLI does not expose a generic LLM completion endpoint")
