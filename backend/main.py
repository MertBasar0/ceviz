import hmac
import json
import logging
import os
from functools import wraps
from pathlib import Path
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse
import uuid

logging.basicConfig(level=logging.INFO)

# Bos birakilirsa auth kapali (gelistirme kolayligi). Uretimde systemd
# unit'i WATCH_CEVIZ_AUTH_TOKEN ile calistirir; tum /api/* istekleri
# "Authorization: Bearer <token>" ister.
AUTH_TOKEN = os.environ.get("WATCH_CEVIZ_AUTH_TOKEN", "").strip()

CONTRACTS_DIR = Path(__file__).resolve().parents[1] / "contracts"

# Dynamic job store for real OpenClaw processes
jobs_db = {}
# Lock order: voice admission -> jobs state. Network ingestion, STT and push
# delivery never hold jobs state; polling stays available during slow work.
jobs_lock = threading.RLock()


def serialized_jobs(function):
    @wraps(function)
    def protected(*args, **kwargs):
        with jobs_lock:
            return function(*args, **kwargs)
    return protected

# Is gecmisi diske yazilir: servis yeniden baslayinca (guc kesintisi,
# makine reboot'u, deploy) gecmis ve konusma zinciri kaybolmasin.
STATE_DIR = Path(os.environ.get("WATCH_CEVIZ_STATE_DIR", str(Path.home() / ".openclaw" / "ceviz-state")))
JOBS_STATE_PATH = STATE_DIR / "jobs.json"
MAX_PERSISTED_JOBS = 50

from openclaw_client import OpenClawClient, OpenClawUnavailable, TaskResult, redact_secrets
from job_outcome import normalize_job_outcome
from push_notifier import PushNotifier
from stt import WatchSTT
from session_api import SessionError, handle_session_request
from watch_admission import WatchAdmission, audio_fingerprint, identity_metadata
from http_transport import (BoundedHTTPServer as HTTPServer, BoundedHTTPRequestHandler,
                            RequestReadError, discard_rejected_body, read_request_body)

openclaw_client = OpenClawClient()
stt_client = WatchSTT()
push_notifier = PushNotifier()
watch_admission = WatchAdmission(STATE_DIR / "conversations.sqlite")


USER_COPY = {
    "en": {
        "command_received": "Command received: {transcript}. Processing.",
        "transcript_received": "Transcript received: {transcript}. Processing.",
        "speech_unclear": "Audio received, but the command was unclear. Details and a retry suggestion are available on iPhone.",
        "audio_processing": "Audio received. Processing the command.",
        "job_running": "{name} is processing.",
        "job_running_elapsed": "{summary} ({seconds}s)",
        "command_unclear": "Command unclear: {error}",
        "job_failed": "The job could not be completed. Details are available on iPhone.",
        "result_ready": "Result ready.",
        "handoff_needs_clarification": "The command is unclear. Details and a retry option are available on iPhone.",
        "handoff_failure_diagnosis": "The issue needs more detail. Logs and the next step are available on iPhone.",
        "handoff_approval_required": "Approval is required. Continue safely on iPhone.",
        "handoff_too_many_actions": "There are several actions to choose from. Continue on iPhone.",
        "handoff_low_confidence": "Confidence is low. Details and guidance are available on iPhone.",
        "handoff_logs_and_code": "This result contains code or logs. Open it on iPhone to review.",
        "handoff_action_required": "Continue on iPhone to approve or choose the next action.",
        "handoff_long_detail": "The result is detailed. It is easier to review on iPhone.",
        "handoff_job_missing": "The job was not found. Try again on iPhone.",
        "handoff_default": "The details are clearer on iPhone.",
        "default_task": "Task",
        "default_category": "OpenClaw Assistant",
        "running_analysis": "This job is currently running on OpenClaw. Elapsed: {seconds} seconds. Tap Refresh for the latest status.",
        "running_next": "Wait briefly and refresh this screen, then review the updated report on iPhone.",
        "failed_analysis": "The job could not be completed and no details are available.",
        "failed_next": "Review the error details, then retry from your Watch or send a clearer command.",
        "completed_analysis": "No result data is available.",
        "completed_next_with_summary": "Use the Watch summary for the quick result and continue from the detailed analysis below if needed.",
        "completed_next": "Continue from the detailed result below.",
        "section_category": "Category",
        "section_watch_summary": "Watch summary",
        "section_analysis": "Expanded analysis",
        "section_next": "Suggested next action",
        "section_activity": "Subagents & tools",
        "activity_eyebrow": "AGENTS",
        "backend_restart_report": "Ceviz restarted before it could recover the result. The OpenClaw job may still have run. Check its state before sending the command again.",
        "backend_restart_summary": "Ceviz restarted; the job's result is unconfirmed. Check before retrying.",
        "result_unconfirmed": "The result could not be confirmed. Check on iPhone before retrying.",
        "check_before_retry": "Check the job in OpenClaw before sending it again to avoid repeating an action.",
        "fix_gateway": "Fix the OpenClaw Gateway on the computer, then send the command again.",
        "openclaw_started": "OpenClaw started processing the command.",
        "openclaw_started_no_transcript": "OpenClaw started, but no transcript was produced. The iPhone report will show the error and a retry suggestion.",
        "openclaw_waiting": "OpenClaw started processing; waiting for the result.",
        "command_name": "Command",
        "install_category": "Setup",
        "unknown_category": "Unknown",
        "detail_missing": "No details were found.",
        "task_missing": "Job not found.",
        "job_cancelled": "Ceviz stopped tracking this call. Cancellation in OpenClaw is not confirmed; check the job before sending it again.",
        "shortcut_missing": "Command text is empty. Send dictated or typed text to the backend from the Shortcut.",
    },
    "tr": {
        "command_received": "Komut alındı: {transcript}. İşleniyor.",
        "transcript_received": "Transkript alındı: {transcript}. İşleniyor.",
        "speech_unclear": "Ses alındı ama komut netleşmedi. Telefonda ayrıntı ve yeniden deneme önerisi var.",
        "audio_processing": "Ses alındı. Komut işleniyor.",
        "job_running": "{name} işleniyor.",
        "job_running_elapsed": "{summary} ({seconds} sn)",
        "command_unclear": "Komut netleşmedi: {error}",
        "job_failed": "Görev tamamlanamadı. Telefonda ayrıntı var.",
        "result_ready": "Sonuç hazır.",
        "handoff_needs_clarification": "Komut net değil. Telefonda ayrıntı ve yeniden deneme var.",
        "handoff_failure_diagnosis": "Sorun ayrıntılı görünüyor. Loglar ve sonraki adım telefonda.",
        "handoff_approval_required": "Onay gerekiyor. Telefonda devam etmek daha güvenli.",
        "handoff_too_many_actions": "Birden fazla aksiyon var. Telefonda seçim yapmak daha güvenli.",
        "handoff_low_confidence": "Yanıt güveni düşük. Telefonda ayrıntı ve yönlendirme var.",
        "handoff_logs_and_code": "Kod veya log var. Telefonda açıp inceleyelim.",
        "handoff_action_required": "Devam etmek için telefonda onay veya seçim gerekiyor.",
        "handoff_long_detail": "Detay uzun. Telefonda daha rahat inceleyebilirsin.",
        "handoff_job_missing": "Görev bulunamadı. Telefonda tekrar deneyebilirsin.",
        "handoff_default": "Detay telefonda daha net.",
        "default_task": "Görev",
        "default_category": "OpenClaw Asistan",
        "running_analysis": "Görev şu anda OpenClaw üzerinde işleniyor. Geçen süre: {seconds} saniye. Yenile ile güncel durumu çekebilirsin.",
        "running_next": "Biraz bekleyip bu ekranı yenile, ardından güncellenen raporu telefonda incele.",
        "failed_analysis": "Görev tamamlanamadı, ayrıntı bulunamadı.",
        "failed_next": "Hata detayını kontrol et, sonra saatten yeniden dene veya komutu daha net söyleyip tekrar gönder.",
        "completed_analysis": "Sonuç verisi bulunamadı.",
        "completed_next_with_summary": "Saat özetini hızlı sonuç olarak kullan, gerekiyorsa aşağıdaki ayrıntılı analize göre telefonda devam et.",
        "completed_next": "Aşağıdaki ayrıntılı sonuca göre telefonda devam et.",
        "section_category": "Kategori",
        "section_watch_summary": "Saat özeti",
        "section_analysis": "Ayrıntılı analiz",
        "section_next": "Önerilen sonraki adım",
        "section_activity": "Alt ajanlar & araçlar",
        "activity_eyebrow": "AJANLAR",
        "backend_restart_report": "Ceviz yeniden başlatıldığı için sonuç alınamadı. OpenClaw işi çalıştırmış olabilir. Komutu tekrar göndermeden önce durumunu kontrol et.",
        "backend_restart_summary": "Ceviz yeniden başlatıldı; sonuç doğrulanamadı. Yeniden denemeden önce kontrol et.",
        "result_unconfirmed": "Sonuç doğrulanamadı. Yeniden denemeden önce iPhone'da kontrol et.",
        "check_before_retry": "Aynı işlemi tekrarlamamak için komutu yeniden göndermeden önce OpenClaw'da işin durumunu kontrol et.",
        "fix_gateway": "Bilgisayarda OpenClaw Gateway'i düzelt, sonra komutu yeniden gönder.",
        "openclaw_started": "OpenClaw çağrısı başlatıldı.",
        "openclaw_started_no_transcript": "OpenClaw çağrısı başlatıldı ancak transkript üretilemedi. Telefonda hata notu ve yeniden deneme önerisi gösterilecek.",
        "openclaw_waiting": "OpenClaw çağrısı başlatıldı, sonuç bekleniyor.",
        "command_name": "Komut",
        "install_category": "Kurulum",
        "unknown_category": "Bilinmeyen",
        "detail_missing": "Detay bulunamadı.",
        "task_missing": "Görev bulunamadı.",
        "job_cancelled": "Ceviz bu çağrıyı takip etmeyi durdurdu. OpenClaw'da iptal edildiği doğrulanamadı; komutu tekrar göndermeden önce kontrol et.",
        "shortcut_missing": "Komut metni boş. Kısayolda dikte veya metin alanını backend'e gönder.",
    },
}


def locale_code(value: dict | str | None) -> str:
    locale = value.get("locale") if isinstance(value, dict) else value
    code = str(locale or "").strip().replace("_", "-").split("-")[0].lower()
    return code if code in USER_COPY else "en"


def user_copy(value: dict | str | None, key: str, **values) -> str:
    return USER_COPY[locale_code(value)][key].format(**values)


def load_contract(name: str) -> dict:
    with (CONTRACTS_DIR / name).open("r") as f:
        return json.load(f)


def _schema_pointer(schema: dict, ref: str) -> dict:
    if not ref.startswith("#/"):
        raise ValueError(f"Unsupported schema ref: {ref}")

    node: dict | list = schema
    for part in ref[2:].split("/"):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(f"Schema ref not found: {ref}")
        node = node[part]

    if not isinstance(node, dict):
        raise ValueError(f"Schema ref does not resolve to an object schema: {ref}")
    return node


def _matches_type(value, expected_type: str) -> bool:
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "null":
        return value is None
    return True


def _validate_against_schema(value, schema_node: dict, root_schema: dict, path: str) -> list[str]:
    errors: list[str] = []

    if "$ref" in schema_node:
        return _validate_against_schema(value, _schema_pointer(root_schema, schema_node["$ref"]), root_schema, path)

    if "allOf" in schema_node:
        for part in schema_node["allOf"]:
            errors.extend(_validate_against_schema(value, part, root_schema, path))
        return errors

    expected_type = schema_node.get("type")
    if isinstance(expected_type, list):
        if not any(_matches_type(value, type_name) for type_name in expected_type):
            errors.append(f"Invalid type for {path}, expected one of {expected_type}")
            return errors
    elif isinstance(expected_type, str) and not _matches_type(value, expected_type):
        errors.append(f"Invalid type for {path}, expected {expected_type}")
        return errors

    if "enum" in schema_node and value not in schema_node["enum"]:
        errors.append(f"Invalid enum value for {path}: {value}")

    if isinstance(value, dict):
        properties = schema_node.get("properties", {})
        required = schema_node.get("required", [])

        for req in required:
            if req not in value:
                errors.append(f"Missing required field: {path}.{req}" if path else f"Missing required field: {req}")

        if schema_node.get("additionalProperties") is False:
            for prop in value:
                if prop not in properties:
                    errors.append(f"Unexpected field: {path}.{prop}" if path else f"Unexpected field: {prop}")

        for prop, prop_schema in properties.items():
            if prop in value:
                child_path = f"{path}.{prop}" if path else prop
                errors.extend(_validate_against_schema(value[prop], prop_schema, root_schema, child_path))

    if isinstance(value, list) and "items" in schema_node:
        item_schema = schema_node["items"]
        for index, item in enumerate(value):
            errors.extend(_validate_against_schema(item, item_schema, root_schema, f"{path}[{index}]"))

    return errors


def validate_payload(payload: dict, schema: dict) -> list[str]:
    return _validate_against_schema(payload, schema, schema, "")


def trim_watch_text(text: str, max_len: int = 200) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


PHONE_HANDOFF_DETAIL_THRESHOLD = 140
PHONE_HANDOFF_ACTION_LIMIT = 3
LOW_CONFIDENCE_THRESHOLD = 0.55
CODE_OR_LOG_MARKERS = (
    "```",
    "traceback",
    "exception",
    "stack trace",
    "diff --git",
    "stderr",
    "stdout",
    "error:",
    "warn:",
    "info:",
    "log:",
    "logs:",
    "[error]",
    "[warn]",
    "[info]",
)
APPROVAL_MARKERS = (
    "onay",
    "approve",
    "approval",
    "izin gerekiyor",
    "requires approval",
)


def clean_text(value: str | None) -> str:
    return (value or "").strip()


def has_code_or_logs(text: str) -> bool:
    lowered = clean_text(text).lower()
    if not lowered:
        return False

    if any(marker in lowered for marker in CODE_OR_LOG_MARKERS):
        return True

    return any(token in lowered for token in (".py:", ".ts:", ".cs:", "line ", "stack", "terminal"))


def get_explicit_next_actions(job: dict) -> list[dict[str, str | None]]:
    raw_actions = job.get("next_actions")
    if not isinstance(raw_actions, list):
        return []

    normalized: list[dict[str, str | None]] = []
    for index, action in enumerate(raw_actions, start=1):
        if not isinstance(action, dict):
            continue

        label = clean_text(action.get("label") or action.get("title") or action.get("id") or f"Action {index}")
        kind = clean_text(action.get("kind") or "hint")
        action_id = clean_text(action.get("id") or f"action-{index}")
        target = clean_text(action.get("target")) or None

        normalized.append({
            "id": action_id,
            "label": label,
            "kind": kind,
            "target": target,
        })

    return normalized


def requires_phone_approval(job: dict) -> bool:
    if bool(job.get("requires_approval")) or bool(job.get("approval_required")):
        return True

    text_fragments = [
        clean_text(job.get("next_action")),
        clean_text(job.get("phone_report")),
        clean_text(job.get("canned_result")),
    ]
    text_fragments.extend(
        filter(
            None,
            [
                clean_text(action.get("label"))
                for action in get_explicit_next_actions(job)
            ],
        )
    )
    combined = " ".join(text_fragments).lower()
    return any(marker in combined for marker in APPROVAL_MARKERS)


def classify_handoff_reason(job: dict) -> str | None:
    status = clean_text(job.get("status")).lower()
    transcript = clean_text(job.get("transcript"))
    detail = clean_text(job.get("phone_report") or job.get("canned_result"))
    watch_summary = clean_text(job.get("watch_summary"))
    stt_error = clean_text(job.get("stt_error"))
    explicit_requires_handoff = job.get("requires_phone_handoff")
    explicit_actions = get_explicit_next_actions(job)
    confidence = job.get("confidence")
    low_confidence = bool(job.get("low_confidence"))

    outcome = normalize_job_outcome(status, job.get("outcome"))
    if status == "missing":
        return "job_missing"
    if status == "failed" or outcome == "blocked":
        return "failure_diagnosis"

    if outcome == "needs_input":
        return "needs_clarification"

    if stt_error or (status in {"running", "processing"} and not transcript):
        return "needs_clarification"

    if requires_phone_approval(job):
        return "approval_required"

    if len(explicit_actions) > PHONE_HANDOFF_ACTION_LIMIT:
        return "too_many_actions"

    if low_confidence:
        return "low_confidence"

    if isinstance(confidence, (int, float)) and confidence < LOW_CONFIDENCE_THRESHOLD:
        return "low_confidence"

    if has_code_or_logs(detail):
        return "logs_and_code"

    if len(detail) > PHONE_HANDOFF_DETAIL_THRESHOLD or len(watch_summary) > 200:
        return "long_detail"

    if explicit_requires_handoff is True and clean_text(job.get("next_action")):
        return "action_required"

    if explicit_requires_handoff is True:
        return "phone_review"

    return None


def build_processing_summary(
    stt_source: str,
    transcript: str,
    stt_error: str | None = None,
    locale: str = "",
) -> str:
    transcript = (transcript or "").strip()
    stt_error = (stt_error or "").strip()

    if transcript:
        transcript_preview = trim_watch_text(f'"{transcript}"', max_len=96)
        if stt_source == "openai":
            return trim_watch_text(user_copy(locale, "command_received", transcript=transcript_preview))
        return trim_watch_text(user_copy(locale, "transcript_received", transcript=transcript_preview))

    if stt_error:
        return trim_watch_text(user_copy(locale, "speech_unclear"))

    return user_copy(locale, "audio_processing")


def derive_job_handoff(job: dict) -> bool:
    return classify_handoff_reason(job) is not None


def build_job_watch_summary(job: dict) -> str:
    status = job.get("status")
    if status == "running":
        base = job.get("watch_summary") or user_copy(
            job, "job_running", name=job.get("name") or user_copy(job, "default_task")
        )
        return trim_watch_text(user_copy(
            job, "job_running_elapsed", summary=base, seconds=job.get("elapsed_seconds", 0)
        ))
    if status == "failed":
        stt_error = (job.get("stt_error") or "").strip()
        return trim_watch_text(job.get("watch_summary") or (
            user_copy(job, "command_unclear", error=stt_error) if stt_error else user_copy(job, "job_failed")
        ))
    return trim_watch_text(job.get("watch_summary") or job.get("canned_result") or user_copy(job, "result_ready"))


REPORT_META_FIELDS = (
    "title",
    "status",
    "severity",
    "category",
    "watch_summary",
    "requires_phone_handoff",
    "handoff_reason",
    "phone_report",
    "next_action",
    "retry_count",
    "failure_code",
    "failure_message",
    "outcome",
)

SECTION_FIELDS = (
    "id",
    "title",
    "eyebrow",
    "icon",
    "content",
)

PREVIEW_SECTION_IDS = (
    "category",
    "watch-summary",
    "suggested-next-action",
)


def build_handoff_deep_link(job_id: str | None) -> str | None:
    cleaned = (job_id or "").strip()
    if not cleaned:
        return None
    return f"ceviz://job/{cleaned}"


def derive_job_severity(job: dict) -> str:
    status = (job.get("status") or "").strip().lower()
    outcome = normalize_job_outcome(status, job.get("outcome"))
    if status == "failed" or outcome == "blocked":
        return "high"
    if status in {"running", "processing", "queued"} or outcome == "needs_input":
        return "medium"
    return "low"


def build_handoff_reason(job: dict) -> str | None:
    return classify_handoff_reason(job)


def build_handoff_copy(job: dict) -> str | None:
    reason = build_handoff_reason(job)
    if not reason:
        return None

    key = {
        "needs_clarification": "handoff_needs_clarification",
        "failure_diagnosis": "handoff_failure_diagnosis",
        "approval_required": "handoff_approval_required",
        "too_many_actions": "handoff_too_many_actions",
        "low_confidence": "handoff_low_confidence",
        "logs_and_code": "handoff_logs_and_code",
        "action_required": "handoff_action_required",
        "long_detail": "handoff_long_detail",
        "job_missing": "handoff_job_missing",
    }.get(reason, "handoff_default")
    return user_copy(job, key)


NO_OP_NEXT_ACTION_MARKERS = (
    "işlem gerekmiyor",
    "islem gerekmiyor",
    "ek işlem",
    "ek islem",
    "gerek yok",
    "gerekmiyor",
    "yapılacak bir şey yok",
    "yapilacak bir sey yok",
    "bir şey yapmaya gerek",
    "aksiyon gerekmiyor",
    "herhangi bir işlem",
    "no action",
    "not required",
)


def is_no_op_next_action(text: str) -> bool:
    """Ajan bazen 'Yok.' / 'Ek işlem gerekmiyor.' gibi dolgu cumleleri
    next_action olarak uretiyor ve kendini agent sanip tiklanabilir hale
    getiriyordu; dokununca bu metin komut olarak geri gonderilip kisir
    dongu yaratiyordu. Modele guvenme, deterministik sus."""
    compact = " ".join(clean_text(text).lower().split()).strip(" .!:;")
    if not compact:
        return True
    if compact in {"yok", "none", "-", "n/a", "na", "hayır", "hayir"}:
        return True
    if len(compact) < 12:
        return True
    return any(marker in compact for marker in NO_OP_NEXT_ACTION_MARKERS)


def choice_actions(job: dict) -> list[dict[str, str | None]]:
    """Answer buttons for the question a finished job asked; nothing else is a choice."""
    if clean_text(job.get("status")).lower() != "completed" or normalize_job_outcome(
        job.get("status"), job.get("outcome")
    ) != "needs_input":
        return []
    choices = job.get("choices")
    if not isinstance(choices, list):
        return []
    return [{"id": f"choice-{index}", "label": clean_text(label), "kind": "choice", "target": None}
            for index, label in enumerate(choices, start=1) if clean_text(label)]


def build_next_actions(job: dict) -> list[dict[str, str | None]]:
    actions: list[dict[str, str | None]] = []
    seen: set[tuple[str, str | None, str]] = set()
    job_id = clean_text(job.get("id"))
    deep_link = build_handoff_deep_link(job_id)
    next_action = clean_text(job.get("next_action"))
    status = clean_text(job.get("status")).lower()

    def append_action(action: dict[str, str | None]) -> None:
        action = {**action, "label": trim_watch_text(action["label"], max_len=80)}
        key = (action["kind"] or "", action.get("target"), action["label"] or "")
        if key in seen:
            return
        seen.add(key)
        actions.append(action)

    if derive_job_handoff(job) and deep_link:
        append_action({
            "id": "open-on-phone",
            "label": "Open on Phone",
            "kind": "deeplink",
            "target": deep_link,
        })

    if job_id and status in {"running", "queued"}:
        append_action({
            "id": "summarize-progress",
            "label": "Summarize Progress",
            "kind": "api_call",
            "target": f"/api/v1/jobs/{job_id}/summarize",
        })
        append_action({
            "id": "cancel-job",
            "label": "Stop Job",
            "kind": "api_call",
            "target": f"/api/v1/jobs/{job_id}/cancel",
        })

    for action in choice_actions(job):
        append_action(action)

    for action in get_explicit_next_actions(job):
        append_action(action)

    if next_action and not is_no_op_next_action(next_action):
        append_action({
            "id": "suggested-next-action",
            "label": trim_watch_text(next_action, max_len=80),
            "kind": "agent_command" if job.get("next_action_actor") == "agent" else "hint",
            "target": None,
        })

    return actions


def build_report_meta(job: dict) -> dict:
    meta = {
        "title": (job.get("name") or "OpenClaw Task").strip(),
        "status": (job.get("status") or "unknown").strip(),
        "severity": derive_job_severity(job),
        "category": (job.get("category") or user_copy(job, "default_category")).strip(),
        "watch_summary": build_job_watch_summary(job),
        "requires_phone_handoff": derive_job_handoff(job),
        "handoff_reason": build_handoff_reason(job),
        "phone_report": (job.get("phone_report") or "").strip(),
        "next_action": job.get("next_action") or None,
        "retry_count": job.get("retry_count") or 0,
        "failure_code": job.get("failure_code") or None,
        "failure_message": job.get("failure_message") or None,
        "outcome": normalize_job_outcome(job.get("status"), job.get("outcome")),
    }
    return {field: meta[field] for field in REPORT_META_FIELDS}


def build_section(*, section_id: str, title: str, eyebrow: str, icon: str, content: str) -> dict[str, str]:
    section = {
        "id": section_id,
        "title": title,
        "eyebrow": eyebrow,
        "icon": icon,
        "content": content,
    }
    return {field: section[field] for field in SECTION_FIELDS}


def build_structured_report_fields(job: dict) -> dict:
    return {
        "report_meta": build_report_meta(job),
        "preview_sections": build_preview_sections(job),
    }


def build_common_sections(job: dict) -> list[dict[str, str]]:
    report_meta = build_report_meta(job)
    watch_summary = report_meta["watch_summary"]
    detail = (job.get("phone_report") or job.get("canned_result") or "").strip()

    if job["status"] == "running":
        analysis_content = user_copy(job, "running_analysis", seconds=job["elapsed_seconds"])
        next_action_content = user_copy(job, "running_next")
    elif job["status"] == "failed":
        analysis_content = detail or user_copy(job, "failed_analysis")
        next_action_content = (
            job.get("next_action")
            or user_copy(job, "failed_next")
        )
    else:
        analysis_content = detail or user_copy(job, "completed_analysis")
        next_action_content = (
            job.get("next_action")
            or (
                user_copy(job, "completed_next_with_summary")
                if watch_summary
                else user_copy(job, "completed_next")
            )
        )

    sections: list[dict[str, str]] = []

    category = report_meta["category"]
    if category:
        sections.append(build_section(
            section_id="category",
            title=user_copy(job, "section_category"),
            eyebrow="META",
            icon="tag",
            content=category,
        ))

    if watch_summary:
        sections.append(build_section(
            section_id="watch-summary",
            title=user_copy(job, "section_watch_summary"),
            eyebrow="WATCH",
            icon="applewatch",
            content=watch_summary,
        ))

    sections.append(build_section(
        section_id="expanded-analysis",
        title=user_copy(job, "section_analysis"),
        eyebrow="IPHONE DETAIL",
        icon="text.alignleft",
        content=analysis_content,
    ))

    sections.append(build_section(
        section_id="suggested-next-action",
        title=user_copy(job, "section_next"),
        eyebrow="NEXT",
        icon="arrow.forward.circle",
        content=next_action_content,
    ))

    return sections


def build_report_sections(job: dict) -> list[dict[str, str]]:
    sections = [
        section
        for section in build_common_sections(job)
        if section["id"] != "category"
    ]
    activity = job.get("background_activity") or []
    if activity:
        sections.append(build_section(
            section_id="background-activity",
            title=user_copy(job, "section_activity"),
            eyebrow=user_copy(job, "activity_eyebrow"),
            icon="person.3",
            content="\n".join(activity),
        ))
    return sections


def build_preview_sections(job: dict) -> list[dict[str, str]]:
    common_sections = build_common_sections(job)
    sections = [
        {
            **section,
            "content": trim_watch_text(section["content"], max_len=80 if section["id"] == "category" else 120),
        }
        for section in common_sections
        if section["id"] in PREVIEW_SECTION_IDS
    ]

    if sections:
        return sections

    analysis_section = next((section for section in common_sections if section["id"] == "expanded-analysis"), None)
    if analysis_section:
        return [{
            **analysis_section,
            "content": trim_watch_text(analysis_section["content"], max_len=120),
        }]

    return [build_section(
        section_id="capture",
        title="Capture",
        eyebrow="WATCH",
        icon="waveform.badge.mic",
        content="Transcript unavailable",
    )]



# Rapor iskeleti kullanicinin dilinde uretilir; ajan icerigi zaten
# locale'e gore geliyor, cerceve de ona uymali.
REPORT_STRINGS = {
    "en": {
        "category": "Category", "watch_summary": "Watch summary",
        "handoff": "Hand off to phone", "yes": "Yes", "no": "No",
        "transcript": "Transcript", "none": "None", "stt_source": "STT source",
        "stt_note": "STT note", "running_title": "Job running",
        "running_body": "This job is currently running on OpenClaw.",
        "elapsed": "Elapsed", "seconds": "seconds",
        "refresh_hint": "Tap Refresh to see the latest status.",
        "failed_title": "Failed", "detail": "Detail",
        "no_error_detail": "No error detail available.",
        "report_title": "Report", "result": "Result",
        "no_result": "No result data.",
        "footer": "Note: this report was produced from a real OpenClaw CLI call via the backend.",
    },
    "tr": {
        "category": "Kategori", "watch_summary": "Saat özeti",
        "handoff": "Telefona devret", "yes": "Evet", "no": "Hayır",
        "transcript": "Transkript", "none": "Yok", "stt_source": "STT kaynağı",
        "stt_note": "STT notu", "running_title": "Görev Çalışıyor",
        "running_body": "Görev şu anda OpenClaw üzerinde işleniyor.",
        "elapsed": "Geçen süre", "seconds": "saniye",
        "refresh_hint": "Güncel durumu görmek için Yenile butonuna dokunun.",
        "failed_title": "Hata", "detail": "Detay",
        "no_error_detail": "Hata detayı bulunamadı.",
        "report_title": "Rapor", "result": "İşlem Sonucu",
        "no_result": "Sonuç verisi bulunamadı.",
        "footer": "Not: Bu rapor backend üzerinden gerçek OpenClaw CLI çağrısının çıktısından üretildi.",
    },
}


def report_strings(job: dict) -> dict:
    locale = str(job.get("locale") or "").strip()
    code = locale.replace("_", "-").split("-")[0].lower() if locale else "en"
    return REPORT_STRINGS.get(code, REPORT_STRINGS["en"])


def build_job_report(job: dict) -> tuple[str, str]:
    t = report_strings(job)
    report_meta = build_report_meta(job)
    category_text = f"[{report_meta['category']}]"
    watch_summary = report_meta["watch_summary"]
    requires_phone_handoff = report_meta["requires_phone_handoff"]
    transcript = (job.get("transcript") or "").strip() or t["none"]
    stt_source = job.get("stt_source") or "unknown"
    stt_error = (job.get("stt_error") or "").strip()
    elapsed = f"{t['elapsed']}: {job['elapsed_seconds']} {t['seconds']}."

    meta_lines = [
        f"{t['category']}: {category_text}",
        f"{t['watch_summary']}: {watch_summary}",
        f"{t['handoff']}: {t['yes'] if requires_phone_handoff else t['no']}",
        f"{t['transcript']}: {transcript}",
        f"{t['stt_source']}: {stt_source}",
    ]
    if stt_error:
        meta_lines.append(f"{t['stt_note']}: {stt_error}")

    if job["status"] == "running":
        return (
            f"{t['running_title']}: {job['name']}",
            "\n".join(meta_lines)
            + f"\n\n{t['running_body']}\n{elapsed}\n\n{t['refresh_hint']}",
        )

    if job["status"] == "failed":
        detail = job.get("phone_report") or job.get("canned_result") or t["no_error_detail"]
        return (
            f"{t['failed_title']}: {job['name']}",
            "\n".join(meta_lines)
            + f"\n\n{t['detail']}:\n"
            + detail
            + f"\n\n{elapsed}",
        )

    detail = job.get("phone_report") or job.get("canned_result") or t["no_result"]
    return (
        f"{t['report_title']}: {job['name']}",
        "\n".join(meta_lines)
        + f"\n\n{t['result']}:\n"
        + detail
        + f"\n\n{elapsed}\n\n{t['footer']}",
    )


@serialized_jobs
def sync_job_status(job: dict) -> None:
    now = time.time()
    previous_status = job.get("status")
    # A finished job keeps the duration it ended with; only a live one is still counting.
    if previous_status in {"running", "processing"} or "elapsed_seconds" not in job:
        job["elapsed_seconds"] = max(0, int(now - job["created_at"]))
    try:
        _sync_job_status_impl(job, now)
    finally:
        # Durum degistiyse gecmisi diske yaz (running -> completed/failed).
        if job.get("status") != previous_status:
            save_jobs()


def _sync_job_status_impl(job: dict, now: float) -> None:
    invocation = job.get("invocation")
    if not invocation or job["status"] not in {"running", "processing"}:
        return

    process = invocation["process"]
    return_code = process.poll()
    if return_code is None:
        job["status"] = "running"
        return

    if return_code == 0:
        try:
            result = openclaw_client.extract_result(invocation["log_path"], locale=job.get("locale", ""))
            try:
                job["background_activity"] = openclaw_client.collect_background_activity(
                    invocation["started_at"], invocation["log_path"], locale=job.get("locale", "")
                )
            except Exception:
                job["background_activity"] = []
            apply_task_result(job, result)
        except Exception as exc:
            logging.exception("Failed to parse OpenClaw result for job %s", job["id"])
            summary, detail = openclaw_client.parse_failure(
                invocation["log_path"],
                return_code=0,
                locale=job.get("locale", ""),
                parse_error=str(exc),
            )
            mark_result_unconfirmed(job, detail, summary=summary)
        return

    command = invocation.get("command") or []
    if (
        not invocation.get("unpinned_retry")
        and openclaw_client.is_pinned(command)
        and openclaw_client.is_pre_execution_failure(invocation["log_path"])
    ):
        # One retry on the agent default: a pinned model has no fallback chain in OpenClaw.
        try:
            retry = openclaw_client.relaunch_unpinned(command)
        except Exception:
            logging.exception("Unpinned retry could not start for job %s", job["id"])
        else:
            job["invocation"] = {
                "process": retry.process, "log_path": retry.log_path, "prompt": retry.prompt,
                "command": retry.command, "started_at": retry.started_at, "unpinned_retry": True,
            }
            job["status"] = "running"
            return

    summary, detail = openclaw_client.parse_failure(
        invocation["log_path"],
        return_code=return_code,
        locale=job.get("locale", ""),
    )
    mark_result_unconfirmed(job, detail, summary=summary)
    if openclaw_client.gateway_unavailable(invocation["log_path"]):
        # Nothing ran, so there is no earlier attempt to check before sending it again.
        job.update(next_action=user_copy(job, "fix_gateway"), outcome="blocked")


def apply_task_result(job: dict, result: TaskResult) -> None:
    # Publish the terminal lifecycle with its report, never before it: the push
    # monitor and request handler can observe the same job concurrently.
    job.update(
        category=result.category, canned_result=result.canned_result,
        watch_summary=result.watch_summary, requires_phone_handoff=result.requires_phone_handoff,
        phone_report=result.phone_report, next_action=result.next_action,
        outcome=normalize_job_outcome("completed", result.outcome),
        next_action_actor=result.next_action_actor, choices=list(result.choices), status="completed",
    )


def mark_result_unconfirmed(job: dict, detail: str, summary: str | None = None) -> None:
    job.update(
        canned_result=detail, phone_report=detail,
        watch_summary=summary or user_copy(job, "result_unconfirmed"),
        requires_phone_handoff=True, next_action=user_copy(job, "check_before_retry"),
        next_action_actor="user", outcome="unknown", status="failed",
    )


def _serializable_job(job: dict) -> dict:
    """Popen nesnesi JSON'a yazilamaz; invocation'in geri kalanini koru
    (log_path sayesinde servis kapaliyken biten is kurtarilabilir)."""
    out = {k: v for k, v in job.items() if k != "invocation"}
    invocation = job.get("invocation")
    if isinstance(invocation, dict):
        out["invocation"] = {
            k: v for k, v in invocation.items() if k != "process"
        }
    return out


@serialized_jobs
def save_jobs(*, strict=False) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        recent = sorted(jobs_db.values(), key=lambda j: j.get("created_at", 0))[-MAX_PERSISTED_JOBS:]
        payload = {"jobs": [_serializable_job(job) for job in recent]}
        tmp = JOBS_STATE_PATH.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            if strict:
                stream.flush()
                os.fsync(stream.fileno())
        tmp.replace(JOBS_STATE_PATH)
        if strict and os.name != "nt":
            descriptor = os.open(STATE_DIR, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except Exception as exc:
        logging.warning("İş geçmişi yazılamadı: %s", exc)
        if strict:
            raise SessionError("tracking_unavailable", "The job receipt could not be saved. Check Jobs before retrying.", 503, uncertain=True) from exc


@serialized_jobs
def load_jobs() -> None:
    """Diskteki gecmisi geri yukle. Servis kapaliyken tamamlanmis
    olabilecek isleri log dosyasindan sonuclandirmayi dene."""
    if not JOBS_STATE_PATH.exists():
        return
    try:
        data = json.loads(JOBS_STATE_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        logging.warning("İş geçmişi okunamadı: %s", exc)
        return

    restored = 0
    recovered = 0
    state_changed = False
    for job in data.get("jobs", []):
        if not isinstance(job, dict) or not job.get("id"):
            continue
        invocation = job.get("invocation")
        if job.get("status") in {"running", "processing", "queued"}:
            state_changed = True
            log_path = (invocation or {}).get("log_path")
            result = None
            if log_path and Path(log_path).exists():
                try:
                    result = openclaw_client.extract_result(log_path, locale=job.get("locale", ""))
                except Exception:
                    result = None
            if result is not None:
                apply_task_result(job, result)
                recovered += 1
            else:
                mark_result_unconfirmed(
                    job, user_copy(job, "backend_restart_report"), user_copy(job, "backend_restart_summary")
                )
        # Yeniden baslatma sonrasi canli process yok.
        job.pop("invocation", None)
        jobs_db[job["id"]] = job
        restored += 1

    if restored:
        logging.info("İş geçmişi yüklendi: %d iş (%d tanesi loglardan kurtarıldı)", restored, recovered)
    if state_changed:
        # Yeniden baslatmada canli process'i olmayan islerin duzeltilmis
        # durumunu hemen kalicilastir; sonraki acilista hayalet running olmasin.
        save_jobs()


@serialized_jobs
def job_snapshot(job):
    if job is None:
        return None
    sync_job_status(job)
    return dict(job)


@serialized_jobs
def all_job_snapshots():
    return [job_snapshot(job) for job in jobs_db.values()]


@serialized_jobs
def remember_job(job, *, strict=False):
    jobs_db[job["id"]] = job
    save_jobs(strict=strict)
    return job


def build_continuation_context(prev_job: dict, *, approved_suggestion: bool, chosen_option: bool = False) -> str:
    prev_summary = trim_watch_text(prev_job.get("watch_summary") or prev_job.get("canned_result") or "", 220)
    if chosen_option:
        directive = (
            "Kullanıcı önceki sorunun seçeneklerinden BİRİNİ SEÇTİ; transkript yalnızca seçtiği seçeneğin metnidir. "
            "Bu cevaba göre devam et. Seçim yalnızca seçeneğin açıkça söylediği şeyi onaylar; "
            "farklı işlemler ve gerekli güvenlik onayları için yeniden sor."
        )
    elif approved_suggestion:
        directive = (
            "Kullanıcı, rapordaki seçili öneriyi UYGULAMANI ONAYLADI; transkript yalnızca o önerinin metnidir. "
            "Onay bu işlemle sınırlıdır; farklı işlemler ve gerekli güvenlik onayları için yeniden sor."
        )
    else:
        directive = (
            "Kullanıcı bu işe devam mesajı gönderdi. Bu bağlantı önceki önerilerin uygulanmasına onay değildir. "
            "Yeni mesajdaki isteği yanıtla; kapsamı belirsiz veya transkript bozuksa işlem yapma, açıklama iste."
        )
    return (
        "BAĞLAM (devam eden konuşma):\n"
        f"- Önceki komut: {trim_watch_text(prev_job.get('transcript') or prev_job.get('name') or '', 160)}\n"
        f"- Önceki sonucun özeti: {prev_summary}\n"
        f"- {directive}"
    )


# A router may run a turn on another model. OpenClaw gives that model its own session, so it
# cannot see the conversation; these bound what the prompt carries for it.
RECENT_CONTEXT_WINDOW_SECONDS = 2 * 3600
RECENT_CONTEXT_JOBS = 5
RECENT_CONTEXT_REPORT_CHARS = 1500


@serialized_jobs
def recent_conversation_context(now: float | None = None) -> str:
    """The latest finished commands, oldest first; only the newest carries its report."""
    now = time.time() if now is None else now
    finished = sorted(
        (job for job in jobs_db.values()
         if job.get("status") in {"completed", "failed"}
         and now - job.get("created_at", 0) <= RECENT_CONTEXT_WINDOW_SECONDS),
        key=lambda job: job.get("created_at", 0),
    )[-RECENT_CONTEXT_JOBS:]
    lines = []
    for job in finished:
        minutes = max(0, int((now - job.get("created_at", now)) // 60))
        said = trim_watch_text(job.get("transcript") or job.get("name") or "", 300)
        answer = trim_watch_text(job.get("watch_summary") or "", 220)
        if job is finished[-1]:
            answer = (job.get("phone_report") or answer)[:RECENT_CONTEXT_REPORT_CHARS].strip()
        lines.append(f"- {minutes} dk önce, kullanıcı: {said}\n  sen: {answer}")
    return redact_secrets("\n".join(lines))


def create_openclaw_job(
    *,
    transcript: str,
    source: str,
    client_timestamp: str | None = None,
    stt_error: str = "",
    continue_job: dict | None = None,
    approved_suggestion: bool = False,
    chosen_option: bool = False,
    locale: str = "",
    audio_fingerprint: str | None = None,
    strict_save: bool = False,
) -> dict:
    effective_transcript = transcript.strip()

    # The caller owns the selected parent. A newer job, delayed delivery, or
    # long-running task must never silently change that choice.
    conversation_id = uuid.uuid4().hex[:8]
    if continue_job is not None:
        conversation_id = continue_job.get("conversation_id", conversation_id)

    invocation_payload = {
        "audio_data": "",
        "format": source,
        "client_timestamp": client_timestamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "transcript": effective_transcript,
        "_stt_source": source,
        "_stt_error": stt_error,
        "locale": locale,
    }
    if continue_job is not None:
        invocation_payload["_continuation_context"] = build_continuation_context(
            continue_job, approved_suggestion=approved_suggestion, chosen_option=chosen_option
        )
    invocation_payload["_recent_context"] = recent_conversation_context()
    new_job_id = f"job-{uuid.uuid4().hex[:8]}"
    try:
        invocation = openclaw_client.invoke_watch_command(invocation_payload)
    except OpenClawUnavailable as exc:
        # Kurulum hatasi: isi 500 ile dusurme, konusan bir "failed" is uret
        # ki kullanici saatte/telefonda sebebini gorsun.
        logging.error("OpenClaw çağrılamadı: %s", exc)
        failed_job = {
            "id": new_job_id,
            "conversation_id": conversation_id,
            "locale": locale,
            "name": effective_transcript or user_copy(locale, "command_name"),
            "status": "failed",
            "created_at": time.time(),
            "elapsed_seconds": 0,
            "category": user_copy(locale, "install_category"),
            "canned_result": str(exc),
            "watch_summary": trim_watch_text(str(exc), 160),
            "requires_phone_handoff": True,
            "phone_report": str(exc),
            "transcript": effective_transcript,
            "stt_source": source,
            "stt_error": stt_error,
            "next_action": None,
            "outcome": "blocked",
            "next_action_actor": None,
        }
        if audio_fingerprint is not None:
            failed_job["audio_fingerprint"] = audio_fingerprint
        return remember_job(failed_job, strict=strict_save)
    initial_requires_phone_handoff = not bool(effective_transcript)
    summary_text = build_processing_summary(source, effective_transcript, stt_error, locale)
    phone_report = (
        user_copy(locale, "openclaw_started")
        if effective_transcript
        else user_copy(locale, "openclaw_started_no_transcript")
    )

    job = {
        "id": new_job_id,
        "conversation_id": conversation_id,
        "locale": locale,
        "name": effective_transcript or client_timestamp or "Shortcut Command",
        "status": "running",
        "created_at": time.time(),
        "elapsed_seconds": 0,
        "category": user_copy(locale, "default_category"),
        "canned_result": user_copy(locale, "openclaw_waiting"),
        "watch_summary": summary_text,
        "requires_phone_handoff": initial_requires_phone_handoff,
        "phone_report": phone_report,
        "transcript": effective_transcript,
        "stt_source": source,
        "stt_error": stt_error,
        "next_action": None,
        "invocation": {
            "process": invocation.process,
            "log_path": invocation.log_path,
            "prompt": invocation.prompt,
            "command": invocation.command,
            "started_at": invocation.started_at,
        },
    }
    if audio_fingerprint is not None:
        job["audio_fingerprint"] = audio_fingerprint
    return remember_job(job, strict=strict_save)


def build_watch_command_response(job: dict) -> dict:
    structured_fields = build_structured_report_fields(job)
    requires_phone_handoff = derive_job_handoff(job)
    resp_payload = {
        "status": job["status"] if job["status"] in {"completed", "failed"} else "processing",
        "outcome": structured_fields["report_meta"]["outcome"],
        "transcript": (job.get("transcript") or "").strip(),
        "summary_text": build_job_watch_summary(job),
        "tts_audio_data": "UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA=",
        "tts_format": "aac",
        "requires_phone_handoff": requires_phone_handoff,
        "handoff_reason": build_handoff_reason(job),
        "job_id": job["id"],
        "phone_report": job.get("phone_report") or "",
        "next_actions": build_next_actions(job),
        **structured_fields,
    }
    if requires_phone_handoff:
        deep_link = build_handoff_deep_link(job["id"])
        resp_payload["deep_link"] = deep_link
        resp_payload["handoff_url"] = deep_link
    return resp_payload


def build_shortcut_response(job: dict) -> dict:
    job = job_snapshot(job)
    summary = build_job_watch_summary(job)
    job_id = job["id"]
    return {
        "status": job.get("status", "unknown"),
        "outcome": normalize_job_outcome(job.get("status"), job.get("outcome")),
        "done": job.get("status") in {"completed", "failed"},
        "job_id": job_id,
        "transcript": (job.get("transcript") or "").strip(),
        "summary": summary,
        "shortcut_text": summary,
        "requires_phone_handoff": derive_job_handoff(job),
        "handoff_reason": build_handoff_reason(job),
        "phone_report": job.get("phone_report") or "",
        "next_action": job.get("next_action") or None,
        "poll_url": f"/api/v1/shortcuts/jobs/{job_id}",
        "report_url": f"/api/v1/jobs/{job_id}/report",
    }


def accept_watch_command(payload: dict) -> dict:
    # Keep the existing audio+parent dedupe as one admission operation. Waiting
    # uploads do not monopolize all eight HTTP workers behind a slow model.
    if not watch_admission.lock.acquire(timeout=1):
        raise RequestReadError(503, "Another voice upload is being processed. Try again shortly.")
    try:
        previous = watch_admission.legacy_job(audio_fingerprint(payload), openclaw_client.agent)
        if previous is not None:
            with jobs_lock:
                job = job_snapshot(jobs_db.get(previous))
            if job is None:
                raise SessionError("delivery_unknown", "This audio was already accepted, but its report is unavailable. Do not resend it.", 409, uncertain=True)
        else:
            job = execute_watch_command(payload)
        return build_watch_command_response(job)
    finally:
        watch_admission.lock.release()


def execute_watch_command(payload: dict, *, strict_save=False) -> dict:
    # Called only under the canonical voice admission lock. A versioned
    # call has already committed its reservation before entering here.
    fingerprint = audio_fingerprint(payload)
    with jobs_lock:
        duplicate = next((job for job in sorted(jobs_db.values(),
                         key=lambda item: item.get("created_at", 0), reverse=True)
                         if job.get("audio_fingerprint") == fingerprint
                         and time.time() - job.get("created_at", 0) < 30 * 60), None)
        if duplicate is not None:
            logging.warning("Duplicate watch audio suppressed; returning %s", duplicate["id"])
            if strict_save:
                save_jobs(strict=True)
            return job_snapshot(duplicate)
    try:
        parent, _ = resolve_command_context(payload)
    except ValueError as exc:
        raise RequestReadError(400, str(exc)) from exc
    # No jobs lock during STT or command process startup. Polling and phone
    # conversations remain independent of this serial voice admission.
    openclaw_client.router.prepare()
    result = stt_client.transcribe_watch_payload(payload)
    job = create_openclaw_job(transcript=result.transcript.strip(), source=result.source,
                             client_timestamp=payload.get("client_timestamp"), stt_error=result.error or "",
                             continue_job=parent, locale=str(payload.get("locale") or ""),
                             audio_fingerprint=fingerprint, strict_save=strict_save)
    if result.source.startswith("iphone:") and stt_client.compare_with_whisper:
        compare_transcripts_later(job["id"], payload)
    with jobs_lock:
        # The initial receipt describes admission, as before; terminal
        # polling belongs to later queries or a duplicate request.
        return dict(job)


_compare_lock = threading.Lock()  # one comparison Whisper run at a time


def compare_transcripts_later(job_id: str, payload: dict) -> None:
    """Keeps each comparison engine's text for the same capture beside the phone's, after the job
    started: the comparison never delays a command. The first engine's result is stt_compare (as
    before), further engines' are listed in stt_compare_more, each saved as soon as it is done."""
    def run() -> None:
        with _compare_lock:
            for position, engine in enumerate(stt_client.compare_engines):
                heard = stt_client.whisper_transcript(payload, engine)
                with jobs_lock:
                    job = jobs_db.get(job_id)
                    if job is None:
                        return
                    if position == 0:
                        job["stt_compare"] = heard
                    else:
                        job.setdefault("stt_compare_more", []).append(heard)
                save_jobs()

    threading.Thread(target=run, name=f"stt-compare-{job_id}", daemon=True).start()


def parse_shortcut_text(payload: dict | str) -> tuple[str, str | None]:
    if isinstance(payload, str):
        return payload.strip(), None

    for key in ("text", "prompt", "transcript", "command"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), payload.get("client_timestamp")

    return "", payload.get("client_timestamp")


@serialized_jobs
def resolve_command_context(payload: dict | str, *, allow_approval: bool = False) -> tuple[dict | None, str | None]:
    """Resolve a named parent and, only for an explicit action, its full text."""
    if isinstance(payload, str):
        return None, None
    if not isinstance(payload, dict):
        raise ValueError("Expected a command object or text.")
    intent = payload.get("intent", "follow_up")
    if intent not in ("follow_up", "approve_suggestion", "choose_option"):
        raise ValueError("Unknown command intent.")
    parent_id = payload.get("continue_job_id")
    parent = None
    if "continue_job_id" in payload:
        if not isinstance(parent_id, str) or not parent_id.strip():
            raise ValueError("Invalid continuation job. Open the report and try again.")
        parent = jobs_db.get(parent_id)
        if parent is None:
            raise ValueError("Continuation job is unavailable. Open Jobs and choose an existing report.")
        sync_job_status(parent)
        if parent.get("status") not in {"completed", "failed"}:
            raise ValueError("The selected job is still running. Wait for its result before continuing.")
        parent = dict(parent)
    if intent == "follow_up":
        if "next_action_id" in payload:
            raise ValueError("An action selection requires explicit suggestion approval.")
        return parent, None
    if not allow_approval or parent is None or parent.get("status") != "completed":
        raise ValueError("Suggestion approval requires a completed job report.")
    action_id = payload.get("next_action_id")
    if intent == "choose_option":
        chosen = [action for action in choice_actions(parent) if action["id"] == action_id]
        if len(chosen) != 1:
            raise ValueError("This answer is no longer offered. Refresh the report.")
        return parent, clean_text(chosen[0]["label"])
    actions = get_explicit_next_actions(parent)
    if parent.get("next_action_actor") == "agent" and not is_no_op_next_action(parent.get("next_action") or ""):
        actions.append({"id": "suggested-next-action", "kind": "agent_command", "label": parent["next_action"]})
    selected = [action for action in actions if action["id"] == action_id and action["kind"] == "agent_command"]
    if len(selected) != 1:
        raise ValueError("This suggestion is unavailable or cannot be applied by the agent. Refresh the report.")
    return parent, clean_text(selected[0]["label"])


_choice_lock = threading.Lock()


def answer_choice(parent: dict, action_id: str, text: str, client_timestamp: str | None, locale: str) -> dict:
    """One continuation per (question, answer): a Watch-to-phone retry returns the first job."""
    with _choice_lock:
        with jobs_lock:
            answered = (jobs_db.get(parent["id"]) or {}).get("choice_jobs", {}).get(action_id)
            existing = jobs_db.get(answered) if answered else None
        if existing is not None:
            return existing
        job = create_openclaw_job(transcript=text, source="shortcut", client_timestamp=client_timestamp,
                                  continue_job=parent, chosen_option=True, locale=locale)
        with jobs_lock:
            stored = jobs_db.get(parent["id"])
            if stored is not None:
                stored.setdefault("choice_jobs", {})[action_id] = job["id"]
                save_jobs()
        return job


def parse_wait_seconds(payload: dict | str, query: dict[str, list[str]]) -> float:
    raw_value = None
    if isinstance(payload, dict):
        raw_value = payload.get("wait_seconds")
    if raw_value is None and "wait" in query:
        raw_value = query["wait"][0]
    if raw_value is None and "wait_seconds" in query:
        raw_value = query["wait_seconds"][0]

    try:
        wait_seconds = float(raw_value)
    except (TypeError, ValueError):
        return 0

    return max(0, min(wait_seconds, 45))


def wait_for_job_completion(job: dict, timeout_seconds: float, poll_interval: float = 1.0) -> None:
    if timeout_seconds <= 0:
        return

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        sync_job_status(job)
        if job.get("status") in {"completed", "failed"}:
            return
        time.sleep(poll_interval)

    sync_job_status(job)


class WatchCevizHandler(BoundedHTTPRequestHandler):
    def send_json(self, status, payload):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        if not AUTH_TOKEN:
            return True
        header = self.headers.get("Authorization", "")
        return hmac.compare_digest(header, f"Bearer {AUTH_TOKEN}")

    def _reject_unauthorized(self, path: str) -> bool:
        if not path.startswith("/api/") or self._authorized():
            return False
        discard_rejected_body(self)
        payload = b'{"error": "Unauthorized"}'
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        # Auth rejects before parsing the upload. Frame the error independently
        # of EOF: closing with unread bytes can finish with a TCP reset.
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(payload)
        return True

    def do_GET(self):
        import traceback
        try:
            self._do_GET_impl()
        except SessionError as exc:
            self.send_json(exc.status, {"code": exc.code, "error": str(exc)})
        except ConnectionError:
            self.close_connection = True
        except Exception as exc:
            logging.error("GET %s başarısız: %s", self.path, exc)
            traceback.print_exc()
            try:
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))
            except Exception:
                pass

    def _do_GET_impl(self):
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        if self._reject_unauthorized(path):
            return
        if path == "/api/v1/capabilities":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "continuation_v1": True, "suggestion_approval_v1": True, "choice_reply_v1": True,
                "conversations_v1": True,
                "watch_command_recovery_v1": True, "speech_on_phone": stt_client.on_phone,
            }).encode("utf-8"))
            return
        if path == "/api/v1/watch/command/capabilities":
            # speech_on_phone: this machine runs no Whisper; the iPhone sends each command's text,
            # expecting the proper nouns in speech_hints (Whisper's hotwords).
            capabilities = {**watch_admission.capabilities(), "speech_on_phone": stt_client.on_phone}
            if stt_client.on_phone:
                capabilities["speech_hints"] = stt_client.speech_hints()
            # The phone asks this right before it sends a command, so a router can get ready
            # while the words are still being recognized.
            openclaw_client.router.prepare()
            self.send_json(200, capabilities)
            return
        if path == "/api/v1/sessions" or path.startswith("/api/v1/sessions/"):
            handle_session_request(self, "GET", path, parse_qs(parsed_url.query))
            return
        if path in {"/", "/shortcuts", "/api/v1/shortcuts/command"}:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Watch Ceviz Shortcuts</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 32px; line-height: 1.45; max-width: 760px; }
    code, pre { background: #f4f4f5; border-radius: 6px; }
    code { padding: 2px 5px; }
    pre { padding: 14px; overflow-x: auto; }
    .ok { color: #166534; font-weight: 700; }
  </style>
</head>
<body>
  <h1>Watch Ceviz Shortcuts backend</h1>
  <p class="ok">The backend is running.</p>
  <p>This page is for status and setup only. Shortcut commands are sent as POST requests, not browser GET requests.</p>
  <h2>Shortcut URL</h2>
  <pre>POST /api/v1/shortcuts/command
Content-Type: application/json

{"text":"summarize today's jobs","wait_seconds":25,"locale":"en-US"}</pre>
  <h2>Poll URL</h2>
  <pre>GET /api/v1/shortcuts/jobs/&lt;job_id&gt;</pre>
  <h2>Health</h2>
  <p><a href="/api/v1/jobs/active">/api/v1/jobs/active</a></p>
</body>
</html>""")
        elif path == "/api/v1/jobs/active":
            active_jobs = []
            for job in all_job_snapshots():
                structured_fields = build_structured_report_fields(job)
                deep_link = build_handoff_deep_link(job["id"]) if derive_job_handoff(job) else None
                active_jobs.append({
                    "id": job["id"],
                    "conversation_id": job.get("conversation_id") or "",
                    "name": job["name"],
                    "status": job["status"],
                    "outcome": structured_fields["report_meta"]["outcome"],
                    "elapsed_seconds": job["elapsed_seconds"],
                    "summary_text": build_job_watch_summary(job),
                    "requires_phone_handoff": derive_job_handoff(job),
                    "transcript": (job.get("transcript") or "").strip(),
                    "phone_report": job.get("phone_report") or "",
                    "next_actions": build_next_actions(job),
                    **structured_fields,
                    **({"deep_link": deep_link} if deep_link else {}),
                })

            resp_payload = {
                "jobs": active_jobs
            }

            resp_schema = load_contract("active-jobs-response.schema.json")
            resp_errors = validate_payload(resp_payload, resp_schema)
            if resp_errors:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Response validation failed", "details": resp_errors}).encode("utf-8"))
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp_payload).encode("utf-8"))
        elif path.startswith("/api/v1/jobs/") and path.endswith("/report"):
            job_id = path.split("/")[4]
            now = time.time()

            job = jobs_db.get(job_id)
            if not job:
                job = {
                    "id": job_id,
                    "name": "Unknown Task",
                    "locale": "en",
                    "status": "missing",
                    "created_at": now - 30,
                    "elapsed_seconds": 30,
                    "category": user_copy("en", "unknown_category"),
                    "canned_result": user_copy("en", "detail_missing"),
                    "watch_summary": user_copy("en", "task_missing"),
                    "requires_phone_handoff": True,
                    "phone_report": user_copy("en", "detail_missing"),
                    "transcript": "",
                    "stt_source": "unknown",
                    "stt_error": "",
                    "next_action": None,
                }
            else:
                job = job_snapshot(job)

            report_title, report_content = build_job_report(job)
            structured_fields = build_structured_report_fields(job)
            deep_link = build_handoff_deep_link(job_id) if derive_job_handoff(job) else None
            resp_payload = {
                "job_id": job_id,
                "conversation_id": job.get("conversation_id") or "",
                "status": job["status"],
                "outcome": structured_fields["report_meta"]["outcome"],
                "report_title": report_title,
                "report_content": report_content,
                "report_sections": build_report_sections(job),
                "watch_summary": build_job_watch_summary(job),
                "requires_phone_handoff": derive_job_handoff(job),
                "handoff_reason": build_handoff_reason(job),
                "next_action": job.get("next_action") or None,
                "next_actions": build_next_actions(job),
                **structured_fields,
            }
            if deep_link:
                resp_payload["deep_link"] = deep_link

            resp_schema = load_contract("job-report-response.schema.json")
            resp_errors = validate_payload(resp_payload, resp_schema)
            if resp_errors:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Response validation failed", "details": resp_errors}).encode("utf-8"))
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp_payload).encode("utf-8"))
        elif path.startswith("/api/v1/shortcuts/jobs/"):
            job_id = path.split("/")[5]
            job = jobs_db.get(job_id)
            if not job:
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "error": "Job not found",
                    "job_id": job_id,
                    "shortcut_text": f"Job {job_id} was not found.",
                }).encode("utf-8"))
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(build_shortcut_response(job)).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error": "Not found"}')

    def do_POST(self):
        import traceback
        try:
            self._do_POST_impl()
        except RequestReadError as exc:
            self.send_input_error(exc)
        except SessionError as exc:
            self.send_json(exc.status, {"error": str(exc), "code": exc.code, "delivery_uncertain": exc.uncertain})
        except ConnectionError:
            self.close_connection = True
        except Exception as e:
            print(f"ERROR: {e}", flush=True)
            traceback.print_exc()
            self.send_response(500)
            self.end_headers()
    def _do_POST_impl(self):
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        query = parse_qs(parsed_url.query)
        if self._reject_unauthorized(path):
            return
        if path == "/api/v1/sessions" or path.startswith("/api/v1/sessions/"):
            handle_session_request(self, "POST", path, query)
            return
        if path == "/api/v1/push/register":
            payload = json.loads(read_request_body(self).decode("utf-8") or "{}")
            try:
                result = push_notifier.register(payload)
                status = 200
            except Exception as exc:
                logging.exception("Push registration failed")
                result = {"ok": False, "error": str(exc)}
                status = 502
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode("utf-8"))
            return

        if path.startswith("/api/v1/jobs/") and path.endswith("/cancel"):
            read_request_body(self)
            job_id = path.split("/")[4]
            job = jobs_db.get(job_id)
            if job:
                with jobs_lock:
                    sync_job_status(job)
                    invocation = job.get("invocation")
                    if invocation and invocation["process"].poll() is None:
                        invocation["process"].terminate()
                        mark_result_unconfirmed(job, user_copy(job, "job_cancelled"), user_copy(job, "job_cancelled"))
                        save_jobs()

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "cancelled", "job_id": job_id}).encode("utf-8"))
            return
        elif path.startswith("/api/v1/jobs/") and path.endswith("/summarize"):
            read_request_body(self)
            job_id = path.split("/")[4]
            job = job_snapshot(jobs_db.get(job_id))
            if not job:
                summary = f"Job {job_id} was not found."
                requires_phone_handoff = True
                handoff_url = None
                deep_link = None
                job_status = "missing"
                handoff_reason = "job_missing"
                next_actions = []
            else:
                summary = build_job_watch_summary(job)
                requires_phone_handoff = derive_job_handoff(job)
                deep_link = build_handoff_deep_link(job_id) if requires_phone_handoff else None
                handoff_url = deep_link
                job_status = job.get("status", "unknown")
                structured_fields = build_structured_report_fields(job)
                handoff_reason = build_handoff_reason(job)
                next_actions = build_next_actions(job)
                report_meta = structured_fields["report_meta"]
                preview_sections = structured_fields["preview_sections"]

            response_payload = {
                "summary": summary,
                "requires_phone_handoff": requires_phone_handoff,
                "status": job_status,
                "outcome": normalize_job_outcome(job_status, job.get("outcome") if job else None),
                "transcript": (job.get("transcript") or "").strip() if job else "",
                "phone_report": (job.get("phone_report") or "") if job else "",
                "handoff_reason": handoff_reason,
                "next_actions": next_actions,
                "report_meta": report_meta if job else build_report_meta({
                    "status": "missing",
                    "locale": "en",
                    "category": user_copy("en", "default_category"),
                    "watch_summary": summary,
                    "phone_report": summary,
                    "name": "Unknown Task"
                }),
                "preview_sections": preview_sections if job else build_preview_sections({
                    "status": "missing",
                    "locale": "en",
                    "category": user_copy("en", "default_category"),
                    "watch_summary": summary,
                    "phone_report": summary,
                }),
            }
            if deep_link:
                response_payload["deep_link"] = deep_link
            if handoff_url:
                response_payload["handoff_url"] = handoff_url

            resp_schema = load_contract("job-summary-response.schema.json")
            resp_errors = validate_payload(response_payload, resp_schema)
            if resp_errors:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Response validation failed", "details": resp_errors}).encode("utf-8"))
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response_payload).encode("utf-8"))
            return
        elif path == "/api/v1/shortcuts/command":
            body = read_request_body(self)
            content_type = self.headers.get("Content-Type", "")

            if "application/json" in content_type:
                try:
                    payload = json.loads(body)
                except json.JSONDecodeError:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error": "Invalid JSON"}')
                    return
            else:
                payload = body.decode("utf-8", errors="replace")

            try:
                continue_job, approved_text = resolve_command_context(payload, allow_approval=True)
            except ValueError as exc:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": str(exc), "shortcut_text": str(exc)}).encode("utf-8"))
                return
            transcript, client_timestamp = parse_shortcut_text(payload)
            if approved_text is not None:
                transcript = approved_text
            if not transcript:
                request_locale = str(payload.get("locale") or "") if isinstance(payload, dict) else ""
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "error": "Missing shortcut text",
                    "shortcut_text": user_copy(request_locale, "shortcut_missing"),
                }).encode("utf-8"))
                return

            chosen_option = isinstance(payload, dict) and payload.get("intent") == "choose_option"
            if chosen_option:
                job = answer_choice(continue_job, str(payload["next_action_id"]), transcript,
                                    client_timestamp, str(payload.get("locale") or ""))
            else:
                job = create_openclaw_job(
                    transcript=transcript,
                    source="shortcut",
                    client_timestamp=client_timestamp,
                    continue_job=continue_job,
                    approved_suggestion=approved_text is not None,
                    locale=str(payload.get("locale") or "") if isinstance(payload, dict) else "",
                )
            wait_for_job_completion(job, parse_wait_seconds(payload, query))

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(build_shortcut_response(job)).encode("utf-8"))
            return
        elif path in {"/api/v1/watch/command/submit", "/api/v1/watch/command/status"}:
            body = read_request_body(self, maximum=4096 if path.endswith("/status") else 1024 * 1024)
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise RequestReadError(400, "Expected a Watch command object.") from exc
            identity = identity_metadata(payload)
            try:
                if path.endswith("/status"):
                    status, result = 200, watch_admission.status(payload, openclaw_client.agent)
                else:
                    status, result = watch_admission.submit(payload, openclaw_client.agent,
                        lambda value: execute_watch_command(value, strict_save=True)["id"],
                        phone_transcript=stt_client.on_phone)
                if result.get("job_id"):
                    with jobs_lock:
                        job = job_snapshot(jobs_db.get(result["job_id"]))
                    if job is not None:
                        # Transient existing projection only; SQLite stores no
                        # audio, transcript, report or full response body.
                        result["response"] = build_watch_command_response(job)
            except SessionError as exc:
                status = exc.status
                result = {**identity, "delivery_state": "unknown", "error": str(exc), "code": exc.code}
            self.send_json(status, result)
            return
        elif path == "/api/v1/watch/command":
            body = read_request_body(self)
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error": "Invalid JSON"}')
                return

            req_schema = load_contract("watch-command-request.schema.json")
            errors = validate_payload(payload, req_schema)
            if errors:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Validation failed", "details": errors}).encode("utf-8"))
                return

            resp_payload = accept_watch_command(payload)

            resp_schema = load_contract("watch-command-response.schema.json")
            resp_errors = validate_payload(resp_payload, resp_schema)
            if resp_errors:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Response validation failed", "details": resp_errors}).encode("utf-8"))
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp_payload).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error": "Not found"}')


def _warmup_stt() -> None:
    if stt_client.on_phone:
        logging.info("STT: konuşmayı iPhone çözüyor; bu makinede Whisper yüklenmez")
        return
    try:
        import local_whisper
        device = local_whisper.warmup()
        logging.info("STT warmup tamam (cihaz=%s, model=%s)", device,
                     os.environ.get("WATCH_CEVIZ_WHISPER_MODEL", "small"))
    except Exception as exc:
        logging.warning("STT warmup atlandı: %s", exc)

# An unreachable relay must not be retried every monitor tick forever: each job backs off
# 30 s, 1 min, 2 min ... up to 15 min, and a job older than the window is never attempted.
# The window counts from job creation, so a restart cannot start the attempts again; it
# covers the longest command run (OPENCLAW_WATCH_COMMAND_TIMEOUT_SECONDS, 1 h by default).
PUSH_RETRY_BASE_SECONDS = 30
PUSH_RETRY_MAX_SECONDS = 15 * 60
PUSH_RETRY_WINDOW_SECONDS = 3 * 3600
_push_retry: dict[str, tuple[int, float]] = {}  # job id -> (failures, next attempt time)


def notify_jobs_once(now: float | None = None) -> None:
    # APNs may be slow: notify immutable HTTP/job snapshots, then merge only
    # notification receipt fields under the jobs owner, never an old job body.
    now = time.time() if now is None else now
    for snapshot in all_job_snapshots():
        job_id = snapshot.get("id")
        if now - float(snapshot.get("created_at") or 0) >= PUSH_RETRY_WINDOW_SECONDS:
            _push_retry.pop(job_id, None)
            continue
        failures, next_attempt = _push_retry.get(job_id, (0, 0.0))
        if now < next_attempt:
            continue
        try:
            if push_notifier.notify_terminal_job(snapshot):
                with jobs_lock:
                    job = jobs_db.get(snapshot["id"])
                    if job is not None:
                        for key in ("push_notification_sent_at", "push_notification_apns_id"):
                            job[key] = snapshot[key]
                        save_jobs()
            _push_retry.pop(job_id, None)
        except Exception as exc:
            failures += 1
            delay = min(PUSH_RETRY_MAX_SECONDS, PUSH_RETRY_BASE_SECONDS * 2 ** (failures - 1))
            _push_retry[job_id] = (failures, now + delay)
            logging.warning("Push delivery deferred for %s (attempt %d, next in %d s): %s",
                            job_id, failures, delay, exc)


def _monitor_jobs_for_push() -> None:
    """Observe terminal transitions even while the phone and watch are suspended."""
    while True:
        try:
            notify_jobs_once()
        except Exception:
            logging.exception("Push monitor iteration failed")
        time.sleep(5)



def run(port=8080):
    server_address = ('', port)
    httpd = HTTPServer(server_address, WatchCevizHandler)
    logging.info(f"Starting watch-ceviz stub server on port {port}...")
    load_jobs()
    # Modeli arka planda onden yukle: server hemen ayakta, ilk komut hizli.
    import threading
    threading.Thread(target=_warmup_stt, daemon=True).start()
    threading.Thread(target=_monitor_jobs_for_push, daemon=True).start()
    openclaw_client.router.preload()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    httpd.server_close()
    logging.info("Server stopped.")


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    run(port)
