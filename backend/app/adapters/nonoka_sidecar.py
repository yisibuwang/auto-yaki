"""On-demand HTTP client for the user's independently installed Nonoka Sub X sidecar."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import httpx

from ..system.process import hidden_subprocess_kwargs, terminate_process_tree
from .base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
from .nonoka_detector import NonokaDetector

_PIPELINE_TARGETS = ("vocal", "aligned", "stable", "raw-srt", "translated-srt", "final-srt")
_DIARIZE_MIN_INDEX = _PIPELINE_TARGETS.index("stable")
_DIARIZE_LEVELS = ("off", "acoustics", "judge-text", "judge-audio")
_KNOWLEDGE_MODES = ("none", "read", "update")
_KNOWLEDGE_KINDS = ("streamer", "work", "topic")
_LLM_ROLES = ("lightweight", "general_capable")
_TRANSCRIPTION_ENGINE_ALIASES = {
    "gemini-35t": "gemini-transcribe",
    "gemini_35t": "gemini-transcribe",
    "gemini_transcribe": "gemini-transcribe",
    "moss_pro": "moss-pro",
    "moss_local": "moss-local",
}
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def _sanitize_task_title(raw_title: str) -> str:
    """Sanitize title for Nonoka `source.title` (used by FineSub as `<title>.srt` filename)."""
    cleaned = _UNSAFE_FILENAME_RE.sub("_", (raw_title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:80]


def _normalize_device(device: str, gpu_tier: str) -> str:
    tier = (gpu_tier or "").strip().lower()
    if tier == "cpu":
        return "cpu"
    norm = (device or "cuda").strip().lower()
    if norm in {"cuda", "cpu"}:
        return norm
    if norm.startswith("cuda:") and norm.split(":", 1)[1].strip().isdigit():
        return f"cuda:{norm.split(':', 1)[1].strip()}"
    return "cuda"


def _build_diarization_block(
    level_raw: str,
    *,
    target: str,
    max_speakers: int | None = None,
) -> dict[str, Any] | None:
    """Build Nonoka's `diarization` object (`local_provider.normalize_diarization`)."""
    level = (level_raw or "off").strip().lower()
    if level not in _DIARIZE_LEVELS or level == "off":
        return None
    if target not in _PIPELINE_TARGETS or _PIPELINE_TARGETS.index(target) < _DIARIZE_MIN_INDEX:
        return None
    block: dict[str, Any] = {"level": level}
    if isinstance(max_speakers, int) and not isinstance(max_speakers, bool) and 1 <= max_speakers <= 32:
        block["max_speakers"] = max_speakers
    return block


def _build_knowledge_subjects(
    raw_subjects: Sequence[str | Mapping[str, Any]],
    *,
    knowledge: str,
    existing_entries: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Build Nonoka's `knowledge_subjects` object list (`local_provider._normalize_knowledge_subjects`).

    Under `knowledge="read"`, Nonoka rejects subjects without an existing store `id`; we resolve
    known names against `POST /v1/knowledge` (`action="list"`) and omit unresolved names so `read`
    tasks still run using automatic keyword lookup rather than failing validation.
    """
    if knowledge == "none" or not raw_subjects:
        return []

    by_id: dict[str, Mapping[str, Any]] = {}
    by_name: dict[str, Mapping[str, Any]] = {}
    for entry in existing_entries or ():
        eid = str(entry.get("id") or "").strip()
        ename = str(entry.get("name") or "").strip()
        if eid:
            by_id[eid] = entry
        if ename:
            by_name[ename.casefold()] = entry

    subjects: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_subjects:
        if len(subjects) >= 8:
            break
        if isinstance(item, Mapping):
            name = str(item.get("subject") or item.get("name") or "").strip()[:120]
            if not name:
                continue
            kind = str(item.get("kind") or "streamer").strip()
            if kind not in _KNOWLEDGE_KINDS:
                kind = "streamer"
            ident = str(item.get("id") or "").strip()
            if not ident:
                matched = by_name.get(name.casefold())
                if matched:
                    ident = str(matched.get("id") or "").strip()
                    if str(matched.get("category") or "") != "streamer" and kind == "streamer":
                        kind = "topic"
            if not ident and knowledge != "update":
                continue
            obj: dict[str, str] = {"kind": kind, "subject": name}
            if ident:
                obj["id"] = ident
            for extra_key, limit in (("aliases", 300), ("description", 1200)):
                val = str(item.get(extra_key) or "").strip()
                if val:
                    obj[extra_key] = val[:limit]
        else:
            name = str(item or "").strip()[:120]
            if not name:
                continue
            matched = by_id.get(name) or by_name.get(name.casefold())
            if matched:
                ident = str(matched.get("id") or "").strip()
                matched_name = str(matched.get("name") or name).strip()[:120]
                kind = "streamer" if str(matched.get("category") or "") == "streamer" else "topic"
                obj = {"kind": kind, "subject": matched_name, "id": ident}
            elif knowledge == "update":
                obj = {"kind": "streamer", "subject": name}
            else:
                continue

        dedup_key = obj.get("id") or f"new:{obj['subject'].casefold()}"
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        subjects.append(obj)
    return subjects


def build_nonoka_task_payload(
    req: SubtitleTaskRequest,
    *,
    knowledge_entries: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a strict schema-1 `POST /v1/tasks` payload matching Nonoka `validate_request`."""
    target = req.target if req.target in _PIPELINE_TARGETS else "final-srt"
    projection = req.projection if req.projection in {"document", "none"} else "document"
    knowledge = req.knowledge if req.knowledge in _KNOWLEDGE_MODES else "read"
    corr_media = req.correction_media if req.correction_media in {"text", "audio", "video"} else "audio"
    corr_retrieval = (
        req.correction_retrieval if req.correction_retrieval in {"none", "local", "native"} else "none"
    )
    corr_diff = (
        req.correction_difficulty
        if req.correction_difficulty in {"quality", "intermediate", "efficiency"}
        else "intermediate"
    )
    corr_fast = req.correction_fast if req.correction_fast in {"auto", "off"} else "auto"
    corr_extra_style = str(req.correction_extra_style or "").strip()[:4000]
    corr_extra_info = str(req.correction_extra_info or "").strip()[:4000]

    source: dict[str, Any] = {
        "kind": "local_file",
        "path": str(req.media_path.resolve()),
        "video_id": req.video_id,
    }
    safe_title = _sanitize_task_title(req.title)
    if safe_title:
        source["title"] = safe_title
    if req.duration_sec and req.duration_sec > 0:
        source["duration"] = float(req.duration_sec)
    if req.fingerprint:
        source["fingerprint"] = str(req.fingerprint).strip()

    correction_block: dict[str, Any] = {
        "enabled": target in {"translated-srt", "final-srt"},
        "media": corr_media,
        "retrieval": corr_retrieval,
        "difficulty": corr_diff,
        "fast": corr_fast,
    }
    if corr_extra_style:
        correction_block["extra_style"] = corr_extra_style
    if corr_extra_info:
        correction_block["extra_info"] = corr_extra_info

    payload: dict[str, Any] = {
        "schema": 1,
        "provider": "local",
        "source": source,
        "target": target,
        "language": (req.language or "ja").strip() or "ja",
        "device": _normalize_device(req.device, req.gpu_tier),
        "gpu_tier": (req.gpu_tier or "auto").strip() or "auto",
        "separate": bool(req.separate),
        "projection": projection,
        "knowledge": knowledge,
        "cleanup_intermediate": bool(req.cleanup_intermediate),
        "correction": correction_block,
    }

    diarization_block = _build_diarization_block(
        req.diarization,
        target=target,
        max_speakers=req.diarization_max_speakers,
    )
    if diarization_block is not None:
        payload["diarization"] = diarization_block

    subjects = _build_knowledge_subjects(
        req.knowledge_subjects,
        knowledge=knowledge,
        existing_entries=knowledge_entries,
    )
    if subjects:
        payload["knowledge_subjects"] = subjects

    engine_id = (req.transcription_engine or "").strip()
    if engine_id:
        engine_id = _TRANSCRIPTION_ENGINE_ALIASES.get(engine_id.lower(), engine_id)
        payload["transcription"] = {"engine": engine_id}
    llm_model = (req.llm_model or "").strip()
    if llm_model:
        payload["llm_model"] = llm_model
    return payload


def build_nonoka_llm_payload(
    *,
    role: str,
    messages: list[dict[str, str]],
    max_tokens: int = 2048,
    temperature: float | None = None,
) -> dict[str, Any]:
    """Build a strict `POST /v1/llm/complete` payload matching Nonoka `_validate_llm_request`."""
    safe_role = role if role in _LLM_ROLES else "lightweight"
    clamped_tokens = max(1, min(32_768, int(max_tokens)))
    payload: dict[str, Any] = {
        "role": safe_role,
        "messages": messages,
        "max_tokens": clamped_tokens,
    }
    if temperature is not None:
        payload["temperature"] = max(0.0, min(2.0, float(temperature)))
    return payload


class NonokaSidecarError(RuntimeError):
    """Raised when the external Nonoka sidecar cannot start or returns an error."""

    def __init__(self, code: str, message: str, status_code: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class NonokaExternalAdapter(SubtitleEngineAdapter):
    """Spawns the external Nonoka sidecar on demand and speaks HTTP REST v1."""

    def __init__(
        self,
        detector: NonokaDetector,
        *,
        startup_timeout_sec: float = 25.0,
    ) -> None:
        self._detector = detector
        self._startup_timeout_sec = startup_timeout_sec
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._base_url: str = ""
        self._token: str = ""
        self._client: httpx.Client | None = None

    def detect(self) -> EngineDetectionResult:
        return self._detector.detect()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start_session(self) -> dict[str, Any]:
        with self._lock:
            if self.is_running:
                return self.get_capabilities()

            detection = self.detect()
            if not detection.can_run_ai:
                raise NonokaSidecarError(detection.status.value, detection.message)

            cmd = [
                detection.python_path,
                detection.sidecar_script,
                "--data-dir",
                detection.data_dir,
            ]
            if detection.engines_dir:
                cmd.extend(["--engines", detection.engines_dir])
            if detection.install_dir:
                cmd.extend(["--install-dir", detection.install_dir])
            cmd.extend(["--parent-pid", str(os.getpid())])

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(Path(detection.sidecar_script).parent),
                **hidden_subprocess_kwargs(),
            )
            # Drain stderr IMMEDIATELY so startup warnings >4KB can never deadlock Windows pipes
            stderr_tail: deque[str] = deque(maxlen=80)
            self._start_stderr_drain(proc, stderr_tail)

            handshake_line = self._read_handshake(proc, stderr_tail)
            try:
                handshake = json.loads(handshake_line)
                host = str(handshake["host"]).strip()
                port = int(handshake["port"])
                token = str(handshake["token"])
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                self._terminate_process(proc)
                raise NonokaSidecarError(
                    "invalid_handshake",
                    f"Nonoka sidecar returned invalid handshake: {handshake_line!r}",
                ) from exc

            url_host = f"[{host}]" if (":" in host and not host.startswith("[")) else host
            self._proc = proc
            self._base_url = f"http://{url_host}:{port}"
            self._token = token
            self._start_stdout_drain(proc)
            self._client = httpx.Client(
                base_url=self._base_url,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=httpx.Timeout(30.0, connect=5.0),
                trust_env=False,
            )
            try:
                return self.get_capabilities()
            except Exception:
                self.stop_session()
                raise

    @staticmethod
    def _start_stderr_drain(proc: subprocess.Popen[str], tail_buf: deque[str]) -> None:
        """Drain stderr immediately from spawn so Windows 4KB pipe buffers never deadlock."""
        stream = proc.stderr
        if stream is None:
            return

        def _drain() -> None:
            try:
                for raw in stream:
                    line = raw.rstrip()
                    if line:
                        tail_buf.append(line)
            except (OSError, ValueError):
                pass

        threading.Thread(target=_drain, name="nonoka-sidecar-drain-stderr", daemon=True).start()

    @staticmethod
    def _start_stdout_drain(proc: subprocess.Popen[str]) -> None:
        """Continuously drain stdout after handshake so long AI tasks never deadlock OS pipes."""
        stream = proc.stdout
        if stream is None:
            return

        def _drain() -> None:
            try:
                for _ in stream:
                    pass
            except (OSError, ValueError):
                pass

        threading.Thread(target=_drain, name="nonoka-sidecar-drain-stdout", daemon=True).start()

    def _read_handshake(self, proc: subprocess.Popen[str], stderr_tail: deque[str] | None = None) -> str:
        assert proc.stdout is not None
        result: list[str] = []
        error: list[BaseException] = []
        deadline = time.monotonic() + max(1.0, float(self._startup_timeout_sec))

        def _reader() -> None:
            try:
                last_nonempty = ""
                while True:
                    line = proc.stdout.readline()  # type: ignore[union-attr]
                    if not line:
                        if last_nonempty:
                            result.append(last_nonempty)
                        return
                    stripped = line.strip()
                    if not stripped:
                        continue
                    last_nonempty = stripped
                    if stripped.startswith("{"):
                        try:
                            obj = json.loads(stripped)
                            if isinstance(obj, dict) and {"host", "port", "token"} <= obj.keys():
                                result.append(stripped)
                                return
                        except json.JSONDecodeError:
                            pass
                    if time.monotonic() >= deadline:
                        result.append(last_nonempty)
                        return
            except BaseException as exc:  # noqa: BLE001
                error.append(exc)

        thread = threading.Thread(target=_reader, daemon=True)
        thread.start()
        thread.join(timeout=self._startup_timeout_sec)

        if thread.is_alive():
            self._terminate_process(proc)
            raise NonokaSidecarError(
                "startup_timeout",
                f"Timed out waiting for Nonoka sidecar handshake after {self._startup_timeout_sec}s",
            )
        if error:
            self._terminate_process(proc)
            raise NonokaSidecarError("startup_failed", str(error[0]))
        line = result[0] if result else ""
        if not line:
            self._terminate_process(proc)
            stderr_text = "\n".join(stderr_tail).strip()[-4096:] if stderr_tail else ""
            raise NonokaSidecarError(
                "startup_failed",
                f"Nonoka sidecar exited before handshake. stderr: {stderr_text or '(empty)'}",
            )
        return line

    @staticmethod
    def _terminate_process(proc: subprocess.Popen[str]) -> None:
        try:
            terminate_process_tree(proc, timeout_sec=5.0)
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

    def stop_session(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None
            if self._proc is not None:
                self._terminate_process(self._proc)
                self._proc = None
            self._base_url = ""
            self._token = ""

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        is_idempotent = method.upper() == "GET"
        attempts = 3 if is_idempotent else 1
        resp: httpx.Response | None = None
        for attempt in range(attempts):
            with self._lock:
                if not self.is_running or self._client is None:
                    raise NonokaSidecarError("not_running", "Nonoka sidecar session is not active")
                client = self._client
            try:
                resp = client.request(method, path, json=json_body, params=params, timeout=timeout)
                break
            except RuntimeError as exc:
                raise NonokaSidecarError("not_running", f"Nonoka sidecar client closed: {exc}") from exc
            except httpx.TransportError as exc:
                if attempt + 1 < attempts and self.is_running:
                    time.sleep(0.3 * (attempt + 1))
                    continue
                raise NonokaSidecarError("http_error", f"Sidecar request failed: {exc}") from exc
            except httpx.HTTPError as exc:
                raise NonokaSidecarError("http_error", f"Sidecar request failed: {exc}") from exc

        assert resp is not None
        try:
            data = resp.json()
        except ValueError as exc:
            raise NonokaSidecarError(
                "invalid_response",
                f"Sidecar returned non-JSON body (HTTP {resp.status_code})",
                status_code=resp.status_code,
            ) from exc

        if resp.status_code >= 400:
            raw_err = data.get("error") if isinstance(data, dict) else None
            if isinstance(raw_err, dict):
                code = str(raw_err.get("code") or "sidecar_error")
                msg = str(raw_err.get("message") or f"HTTP {resp.status_code}")
            elif raw_err:
                code = "sidecar_error"
                msg = str(raw_err)
            else:
                code = "sidecar_error"
                msg = f"HTTP {resp.status_code}"
            raise NonokaSidecarError(code, msg, status_code=resp.status_code)
        if not isinstance(data, dict):
            return {"data": data}
        return data

    def get_capabilities(self) -> dict[str, Any]:
        return self._request("GET", "/v1/capabilities")

    def get_settings(self) -> dict[str, Any]:
        return self._request("GET", "/v1/settings")

    def update_settings_keys(self, keys: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/v1/settings/keys", json_body={"keys": keys})

    def list_knowledge_entries(self) -> list[dict[str, Any]]:
        """Query existing knowledge-base subjects via `POST /v1/knowledge` (`action='list'`)."""
        try:
            resp = self._request("POST", "/v1/knowledge", json_body={"action": "list"}, timeout=20.0)
            entries = resp.get("entries")
            return list(entries) if isinstance(entries, list) else []
        except NonokaSidecarError:
            return []

    def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
        knowledge_entries: list[dict[str, Any]] | None = None
        if req.knowledge_subjects and req.knowledge != "none":
            knowledge_entries = self.list_knowledge_entries()
        payload = build_nonoka_task_payload(req, knowledge_entries=knowledge_entries)
        return self._request("POST", "/v1/tasks", json_body=payload, timeout=60.0)

    def get_task_status(self, task_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/tasks/{task_id}")

    def list_tasks(self, limit: int = 100) -> dict[str, Any]:
        return self._request("GET", "/v1/tasks", params={"limit": max(1, min(500, int(limit)))})

    def resume_task(self, task_id: str) -> dict[str, Any]:
        """Resume an `interrupted` Nonoka task in-place, preserving CallCache & LLM checkpoints."""
        return self._request("POST", f"/v1/tasks/{task_id}/resume", timeout=60.0)

    def retry_task(self, task_id: str) -> dict[str, Any]:
        """Retry a `failed`/`cancelled` Nonoka task in-place, preserving CallCache & LLM checkpoints."""
        return self._request("POST", f"/v1/tasks/{task_id}/retry", timeout=60.0)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """Request cancellation of a running/queued Nonoka task."""
        return self._request("POST", f"/v1/tasks/{task_id}/cancel", timeout=30.0)

    def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
        return self._request("GET", f"/v1/tasks/{task_id}/events", params={"after": after})

    def get_document(self, video_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/documents/{video_id}")

    def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/v1/documents/{video_id}", json_body=document)

    def llm_complete(
        self,
        *,
        role: str,
        messages: list[dict[str, str]],
        max_tokens: int = 2048,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        payload = build_nonoka_llm_payload(
            role=role,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        return self._request("POST", "/v1/llm/complete", json_body=payload, timeout=300.0)


class NonokaSessionManager:
    """Process-wide single-sidecar coordinator with reference-counted leases.

    Nonoka's `LocalProvider.__init__()` runs `_recover_interrupted()` on startup, marking every
    in-flight `running` task on disk as `interrupted`. Spawning a second short-lived sidecar (for
    example when opening SettingsPage while SerialWorker is running an AI task) would immediately
    abort the running task. This manager guarantees AT MOST ONE Nonoka sidecar runs at a time and
    only stops it once all active leases are released.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._adapter: NonokaExternalAdapter | None = None
        self._config_key: tuple[str, str, str] | None = None
        self._last_caps: dict[str, Any] = {}
        self._leases: int = 0

    @staticmethod
    def _detector_key(detector: NonokaDetector) -> tuple[str, str, str]:
        return (
            str(detector.data_dir_override or ""),
            str(detector.source_dir_override or ""),
            str(detector.python_override or ""),
        )

    @property
    def active_leases(self) -> int:
        with self._lock:
            return self._leases

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._adapter is not None and self._adapter.is_running

    def acquire(
        self,
        detector: NonokaDetector,
        *,
        startup_timeout_sec: float = 25.0,
        refresh_caps: bool = False,
    ) -> tuple[NonokaExternalAdapter, dict[str, Any]]:
        with self._lock:
            key = self._detector_key(detector)
            if self._adapter is not None and self._adapter.is_running:
                if self._config_key == key or self._leases > 0:
                    self._leases += 1
                    adapter = self._adapter
                    cached_caps = dict(self._last_caps)
                else:
                    self._adapter.stop_session()
                    self._adapter = None
                    self._config_key = None
                    self._last_caps = {}
                    adapter = None  # type: ignore[assignment]
                    cached_caps = {}
            else:
                if self._adapter is not None:
                    self._adapter.stop_session()
                    self._adapter = None
                    self._config_key = None
                    self._last_caps = {}
                    self._leases = 0
                adapter = None  # type: ignore[assignment]
                cached_caps = {}

            if adapter is None:
                candidate = NonokaExternalAdapter(detector, startup_timeout_sec=startup_timeout_sec)
                det = candidate.detect()
                if not det.can_run_ai:
                    raise NonokaSidecarError(det.status.value, det.message)
                caps = candidate.start_session()
                self._adapter = candidate
                self._config_key = key
                self._last_caps = dict(caps) if isinstance(caps, dict) else {}
                self._leases = 1
                return candidate, dict(self._last_caps)

        # Outside lock when reusing an existing running sidecar so concurrent HTTP I/O never stalls
        if refresh_caps:
            try:
                fresh = adapter.get_capabilities()
                with self._lock:
                    if isinstance(fresh, dict):
                        self._last_caps = dict(fresh)
                return adapter, fresh
            except Exception:
                self.release(adapter)
                raise
        return adapter, cached_caps

    def release(self, adapter: NonokaExternalAdapter | None = None) -> None:
        adapter_to_stop: NonokaExternalAdapter | None = None
        with self._lock:
            if adapter is not None and adapter is not self._adapter:
                return
            if self._leases > 0:
                self._leases -= 1
            if self._leases == 0 and self._adapter is not None:
                adapter_to_stop = self._adapter
                self._adapter = None
                self._config_key = None
                self._last_caps = {}
        if adapter_to_stop is not None:
            adapter_to_stop.stop_session()

    def shutdown(self) -> None:
        adapter_to_stop: NonokaExternalAdapter | None = None
        with self._lock:
            self._leases = 0
            if self._adapter is not None:
                adapter_to_stop = self._adapter
                self._adapter = None
                self._config_key = None
                self._last_caps = {}
        if adapter_to_stop is not None:
            adapter_to_stop.stop_session()

    @contextlib.contextmanager
    def lease(
        self,
        detector: NonokaDetector,
        *,
        startup_timeout_sec: float = 25.0,
        refresh_caps: bool = False,
    ) -> Iterator[tuple[NonokaExternalAdapter, dict[str, Any]]]:
        adapter, caps = self.acquire(
            detector,
            startup_timeout_sec=startup_timeout_sec,
            refresh_caps=refresh_caps,
        )
        try:
            yield adapter, caps
        finally:
            self.release(adapter)


class ManagedNonokaAdapter(SubtitleEngineAdapter):
    """`SubtitleEngineAdapter` view backed by a shared `NonokaSessionManager` lease."""

    def __init__(
        self,
        manager: NonokaSessionManager,
        detector: NonokaDetector,
        *,
        startup_timeout_sec: float = 25.0,
    ) -> None:
        self._manager = manager
        self._detector = detector
        self._startup_timeout_sec = startup_timeout_sec
        self._adapter: NonokaExternalAdapter | None = None
        self._held = False

    def detect(self) -> EngineDetectionResult:
        return self._detector.detect()

    def start_session(self) -> dict[str, Any]:
        if self._held and self._adapter is not None:
            if self._adapter.is_running:
                return self._adapter.get_capabilities()
            self.stop_session()
        adapter, caps = self._manager.acquire(
            self._detector,
            startup_timeout_sec=self._startup_timeout_sec,
        )
        self._adapter = adapter
        self._held = True
        return caps

    def stop_session(self) -> None:
        if not self._held:
            return
        adapter = self._adapter
        self._held = False
        self._adapter = None
        self._manager.release(adapter)

    def _require(self) -> NonokaExternalAdapter:
        if not self._held or self._adapter is None:
            raise NonokaSidecarError("not_running", "Nonoka sidecar session is not active")
        return self._adapter

    def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
        return self._require().start_task(req)

    def resume_task(self, task_id: str) -> dict[str, Any]:
        return self._require().resume_task(task_id)

    def retry_task(self, task_id: str) -> dict[str, Any]:
        return self._require().retry_task(task_id)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        return self._require().cancel_task(task_id)

    def list_knowledge_entries(self) -> list[dict[str, Any]]:
        return self._require().list_knowledge_entries()

    def list_tasks(self, limit: int = 100) -> dict[str, Any]:
        return self._require().list_tasks(limit=limit)

    def get_task_status(self, task_id: str) -> dict[str, Any]:
        return self._require().get_task_status(task_id)

    def get_task_events(self, task_id: str, after: int = 0) -> dict[str, Any]:
        return self._require().get_task_events(task_id, after=after)

    def get_document(self, video_id: str) -> dict[str, Any]:
        return self._require().get_document(video_id)

    def save_document(self, video_id: str, document: dict[str, Any]) -> dict[str, Any]:
        return self._require().save_document(video_id, document)

    def llm_complete(
        self,
        *,
        role: str,
        messages: list[dict[str, str]],
        max_tokens: int = 2048,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        return self._require().llm_complete(
            role=role,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
        )
