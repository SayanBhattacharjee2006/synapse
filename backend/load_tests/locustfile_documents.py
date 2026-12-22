import mimetypes
import os
import threading
import time
from pathlib import Path

from locust import HttpUser, events, task
from locust.exception import StopUser

_doc_lock = threading.Lock()
_results_lock = threading.Lock()
_doc_index = 0
_upload_records: list[dict] = []
_benchmark_start_ts: float | None = None


def _get_required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _get_document_paths() -> list[Path]:
    raw = _get_required_env("TEST_DOCUMENT_PATHS")
    paths = [Path(p.strip()) for p in raw.split(",") if p.strip()]
    if not paths:
        raise RuntimeError("TEST_DOCUMENT_PATHS must list at least one document file")
    for p in paths:
        if not p.is_file():
            raise FileNotFoundError(f"Test document does not exist: {p}")
    return paths


def _claim_next_document() -> Path:
    global _doc_index
    paths = _get_document_paths()
    with _doc_lock:
        idx = _doc_index
        _doc_index += 1
    if idx >= len(paths):
        raise RuntimeError(
            f"All {len(paths)} configured TEST_DOCUMENT_PATHS have already been claimed."
        )
    return paths[idx]


@events.test_start.add_listener
def _on_test_start(environment, **kwargs):
    global _doc_index, _upload_records, _benchmark_start_ts
    _doc_index = 0
    _upload_records = []
    _benchmark_start_ts = time.perf_counter()


@events.quitting.add_listener
def _on_quitting(environment, **kwargs):
    total_wall_s = (
        time.perf_counter() - _benchmark_start_ts
        if _benchmark_start_ts is not None
        else 0.0
    )
    succeeded = [r for r in _upload_records if r.get("terminal_status") == "completed"]
    failed = [r for r in _upload_records if r.get("terminal_status") != "completed"]

    print("\n=== Three-Upload Ingestion Summary ===")
    print(f"Submissions recorded : {len(_upload_records)}")
    print(f"Successful ingestions: {len(succeeded)}")
    print(f"Failed/timeout cases : {len(failed)}")
    print(f"Total benchmark time : {total_wall_s:.2f}s")
    for rec in _upload_records:
        print(
            f"  - {rec['filename']} | doc_id={rec.get('document_id')} | "
            f"upload={rec.get('upload_latency_s', 0):.2f}s | "
            f"ingest={rec.get('ingestion_duration_s', 0):.2f}s | "
            f"status={rec.get('terminal_status')}"
        )

    summary_out = os.getenv("LOCUST_SUMMARY_JSON", "").strip()
    if summary_out:
        import json

        Path(summary_out).parent.mkdir(parents=True, exist_ok=True)
        Path(summary_out).write_text(
            json.dumps(
                {
                    "submissions": len(_upload_records),
                    "successful_ingestions": len(succeeded),
                    "failed_ingestions": len(failed),
                    "total_duration_s": total_wall_s,
                    "records": _upload_records,
                },
                indent=2,
            ),
            encoding="utf-8",
        )


class ConcurrentDocumentUploadUser(HttpUser):
    """One-shot Locust user that uploads a single distinct document and polls to terminal state."""

    host = os.getenv("API_BASE_URL", "http://localhost:8000")

    def on_start(self):
        self.auth_token = _get_required_env("AUTH_TOKEN")
        self.conversation_id = _get_required_env("CONVERSATION_ID")
        self.poll_interval = float(os.getenv("POLL_INTERVAL_SECONDS", "1.0"))
        self.ingestion_timeout = float(os.getenv("INGESTION_TIMEOUT_SECONDS", "300.0"))
        self.auth_headers = {"Authorization": f"Bearer {self.auth_token}"}

    @task
    def upload_once_and_wait_for_ingestion(self):
        doc_path = _claim_next_document()
        file_bytes = doc_path.read_bytes()
        content_type = (
            mimetypes.guess_type(doc_path.name)[0] or "application/octet-stream"
        )
        record = {
            "filename": doc_path.name,
            "file_size_bytes": len(file_bytes),
            "document_id": None,
            "upload_latency_s": None,
            "ingestion_duration_s": None,
            "terminal_status": "error",
            "error": None,
        }

        try:
            upload_started = time.perf_counter()

            # 1. Initiate presigned upload
            with self.client.post(
                f"/api/v1/conversations/{self.conversation_id}/documents/upload-init",
                json={
                    "filename": doc_path.name,
                    "content_type": content_type,
                    "file_size": len(file_bytes),
                },
                headers=self.auth_headers,
                name="/api/v1/conversations/[id]/documents/upload-init",
                catch_response=True,
            ) as init_resp:
                if init_resp.status_code != 201:
                    init_resp.failure(
                        f"upload-init failed ({init_resp.status_code}): {init_resp.text}"
                    )
                    record["error"] = f"upload-init HTTP {init_resp.status_code}"
                    return
                init_data = init_resp.json()
                init_resp.success()

            document_id = init_data["document_id"]
            record["document_id"] = document_id

            # 2. Direct binary PUT to S3 presigned URL (without Synapse Authorization header)
            with self.client.put(
                init_data["presigned_url"],
                data=file_bytes,
                headers=init_data["required_headers"],
                name="s3://presigned-put",
                catch_response=True,
            ) as put_resp:
                if put_resp.status_code not in (200, 204):
                    put_resp.failure(
                        f"S3 PUT failed ({put_resp.status_code}): {put_resp.text}"
                    )
                    record["error"] = f"S3 PUT HTTP {put_resp.status_code}"
                    return
                put_resp.success()

            # 3. Confirm upload to trigger FastAPI BackgroundTasks processing
            with self.client.post(
                f"/api/v1/conversations/{self.conversation_id}/documents/{document_id}/upload-confirm",
                json={},
                headers=self.auth_headers,
                name="/api/v1/conversations/[id]/documents/[doc_id]/upload-confirm",
                catch_response=True,
            ) as confirm_resp:
                if confirm_resp.status_code != 200:
                    confirm_resp.failure(
                        f"upload-confirm failed ({confirm_resp.status_code}): {confirm_resp.text}"
                    )
                    record["error"] = f"upload-confirm HTTP {confirm_resp.status_code}"
                    return
                confirm_resp.success()

            record["upload_latency_s"] = time.perf_counter() - upload_started

            # 4. Poll document status until terminal state
            ingest_started = time.perf_counter()
            while True:
                elapsed = time.perf_counter() - ingest_started
                if elapsed > self.ingestion_timeout:
                    record["ingestion_duration_s"] = elapsed
                    record["terminal_status"] = "timeout"
                    record["error"] = f"Timed out after {elapsed:.1f}s"
                    events.request.fire(
                        request_type="INGEST",
                        name="document.ingestion.terminal",
                        response_time=elapsed * 1000.0,
                        response_length=0,
                        exception=TimeoutError(record["error"]),
                    )
                    return

                with self.client.get(
                    f"/api/v1/conversations/{self.conversation_id}/documents/{document_id}",
                    headers=self.auth_headers,
                    name="/api/v1/conversations/[id]/documents/[doc_id]",
                    catch_response=True,
                ) as poll_resp:
                    if poll_resp.status_code != 200:
                        poll_resp.failure(
                            f"status poll failed ({poll_resp.status_code}): {poll_resp.text}"
                        )
                        record["error"] = f"status poll HTTP {poll_resp.status_code}"
                        return
                    proc_status = poll_resp.json()["processing_status"]
                    poll_resp.success()

                if proc_status in ("completed", "failed"):
                    duration = time.perf_counter() - ingest_started
                    record["ingestion_duration_s"] = duration
                    record["terminal_status"] = proc_status
                    exc = (
                        None
                        if proc_status == "completed"
                        else RuntimeError(f"Ingestion ended with status='{proc_status}'")
                    )
                    events.request.fire(
                        request_type="INGEST",
                        name="document.ingestion.terminal",
                        response_time=duration * 1000.0,
                        response_length=len(file_bytes),
                        exception=exc,
                    )
                    return

                time.sleep(self.poll_interval)
        finally:
            should_quit = False
            expected_count = len(_get_document_paths())
            with _results_lock:
                _upload_records.append(record)
                if len(_upload_records) >= expected_count:
                    should_quit = True
            if should_quit and self.environment.runner is not None:
                self.environment.runner.quit()
            raise StopUser()
