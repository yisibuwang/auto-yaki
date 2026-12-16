"""On-demand HTTP client for the user's independently installed Nonoka Sub X sidecar."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx

from ..system.process import hidden_subprocess_kwargs
from .base import EngineDetectionResult, SubtitleEngineAdapter, SubtitleTaskRequest
from .nonoka_detector import NonokaDetector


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
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                cwd=str(Path(detection.sidecar_script).parent),
                **hidden_subprocess_kwargs(),
            )

            handshake_line = self._read_handshake(proc)
            try:
                handshake = json.loads(handshake_line)
                host = str(handshake["host"])
                port = int(handshake["port"])
                token = str(handshake["token"])
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                self._terminate_process(proc)
                raise NonokaSidecarError(
                    "invalid_handshake",
                    f"Nonoka sidecar returned invalid handshake: {handshake_line!r}",
                ) from exc

            self._proc = proc
            self._base_url = f"http://{host}:{port}"
            self._token = token
            self._start_pipe_drains(proc)
            self._client = httpx.Client(
                base_url=self._base_url,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=httpx.Timeout(30.0, connect=5.0),
                trust_env=False,
            )
            return self.get_capabilities()

    @staticmethod
    def _start_pipe_drains(proc: subprocess.Popen[str]) -> None:
        """Continuously drain stdout/stderr after handshake so long AI tasks never deadlock OS pipes."""
        def _drain(stream: Any) -> None:
            if stream is None:
                return
            try:
                for _ in stream:
                    pass
            except (OSError, ValueError):
                pass

        for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            if stream is not None:
                threading.Thread(
                    target=_drain,
                    args=(stream,),
                    name=f"nonoka-sidecar-drain-{name}",
                    daemon=True,
                ).start()

    def _read_handshake(self, proc: subprocess.Popen[str]) -> str:
        assert proc.stdout is not None
        result: list[str] = []
        error: list[BaseException] = []

        def _reader() -> None:
            try:
                line = proc.stdout.readline()  # type: ignore[union-attr]
                result.append(line.strip())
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
            stderr_text = ""
            if proc.stderr is not None:
                try:
                    stderr_text = proc.stderr.read(4096).strip()
                except OSError:
                    pass
            self._terminate_process(proc)
            raise NonokaSidecarError(
                "startup_failed",
                f"Nonoka sidecar exited before handshake. stderr: {stderr_text or '(empty)'}",
            )
        return line

    @staticmethod
    def _terminate_process(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=5.0)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except OSError:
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
        with self._lock:
            if not self.is_running or self._client is None:
                raise NonokaSidecarError("not_running", "Nonoka sidecar session is not active")
            client = self._client
        try:
            resp = client.request(method, path, json=json_body, params=params, timeout=timeout)
        except httpx.HTTPError as exc:
            raise NonokaSidecarError("http_error", f"Sidecar request failed: {exc}") from exc

        try:
            data = resp.json()
        except ValueError as exc:
            raise NonokaSidecarError(
                "invalid_response",
                f"Sidecar returned non-JSON body (HTTP {resp.status_code})",
                status_code=resp.status_code,
            ) from exc

        if resp.status_code >= 400:
            err = data.get("error") if isinstance(data, dict) else {}
            code = str((err or {}).get("code") or "sidecar_error")
            msg = str((err or {}).get("message") or f"HTTP {resp.status_code}")
            raise NonokaSidecarError(code, msg, status_code=resp.status_code)
        return data

    def get_capabilities(self) -> dict[str, Any]:
        return self._request("GET", "/v1/capabilities")

    def get_settings(self) -> dict[str, Any]:
        return self._request("GET", "/v1/settings")

    def update_settings_keys(self, keys: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/v1/settings/keys", json_body={"keys": keys})

    def start_task(self, req: SubtitleTaskRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": 1,
            "provider": "local",
            "source": {
                "kind": "local_file",
                "path": str(req.media_path.resolve()),
                "video_id": req.video_id,
            },
            "target": req.target,
            "language": req.language,
            "device": req.device,
            "gpu_tier": req.gpu_tier,
            "separate": req.separate,
            "diarization": req.diarization,
            "projection": req.projection,
            "knowledge": req.knowledge,
            "correction": {
                "media": req.correction_media,
                "difficulty": req.correction_difficulty,
                "fast": req.correction_fast,
            },
        }
        if req.knowledge_subjects:
            payload["knowledge_subjects"] = list(req.knowledge_subjects)
        if req.transcription_engine:
            payload["transcription"] = {"engine": req.transcription_engine}
        if req.llm_model:
            payload["llm_model"] = req.llm_model
        return self._request("POST", "/v1/tasks", json_body=payload, timeout=60.0)

    def get_task_status(self, task_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/tasks/{task_id}")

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
        payload: dict[str, Any] = {
            "role": role,
            "messages": messages,
            "maxTokens": max_tokens,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        return self._request("POST", "/v1/llm/complete", json_body=payload, timeout=300.0)
