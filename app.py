import base64
import hmac
import logging
import os
import re
import threading
from collections import deque

import requests
from flask import Flask, request

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# --- Config (.strip() protects against stray spaces when pasting on a phone) ---
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

GROQ_VISION_MODELS = ["qwen/qwen3.8-27b"]
GROQ_TEXT_MODELS = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]
OPENROUTER_MODELS = ["openrouter/free"]

DEFAULT_IMAGE_PROMPT = (
    "Solve the question in this image step by step and clearly highlight the final answer. "
    "Use clean plain-text math notation (like x^2, sqrt(), /) instead of LaTeX code."
)

MAX_HISTORY = 6
user_histories: dict[int, list[dict[str, str]]] = {}
seen_updates: deque[int] = deque(maxlen=200)
state_lock = threading.Lock()

app = Flask(__name__)


def send_telegram_message(chat_id: int, text: str) -> None:
    for i in range(0, len(text), 4096):
        try:
            requests.post(
                f"{TG_API}/sendMessage",
                json={"chat_id": chat_id, "text": text[i : i + 4096]},
                timeout=20,
            )
        except Exception as e:
            logger.error(f"Telegram sendMessage failed: {e}")


def send_typing(chat_id: int) -> None:
    try:
        requests.post(
            f"{TG_API}/sendChatAction",
            json={"chat_id": chat_id, "action": "typing"},
            timeout=10,
        )
    except Exception:
        pass


def download_telegram_file(file_id: str) -> bytes | None:
    try:
        info = requests.get(f"{TG_API}/getFile", params={"file_id": file_id}, timeout=20).json()
        file_path = info.get("result", {}).get("file_path")
        if not file_path:
            return None
        file_resp = requests.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}",
            timeout=30,
        )
        return file_resp.content if file_resp.ok else None
    except Exception as e:
        logger.error(f"Telegram file download failed: {e}")
        return None


def call_gemini(history: list[dict[str, str]], prompt_text: str, image_b64: str | None, mime_type: str):
    if not GEMINI_API_KEY:
        return None, None

    contents = [
        {
            "role": "model" if m["role"] == "assistant" else "user",
            "parts": [{"text": m["content"]}],
        }
        for m in history[:-1]
    ]
    current_parts: list[dict] = [{"text": prompt_text}]
    if image_b64:
        current_parts.append({"inlineData": {"mimeType": mime_type, "data": image_b64}})
    contents.append({"role": "user", "parts": current_parts})

    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = requests.post(url, headers=headers, json={"contents": contents}, timeout=45)
            if r.status_code in (429, 500, 503):
                logger.warning(f"Gemini {model} returned {r.status_code}. Falling back...")
                continue
            if not r.ok:
                logger.error(f"Gemini {model} error {r.status_code}: {r.text[:250]}")
                continue
            candidates = r.json().get("candidates") or []
            if candidates:
                parts = candidates[0].get("content", {}).get("parts") or []
                text = "\n".join(
                    p["text"] for p in parts if "text" in p and not p.get("thought")
                ).strip()
                if text:
                    return text, f"Gemini ({model})"
        except Exception as e:
            logger.warning(f"Gemini {model} exception: {e}")
    return None, None


def call_openai_compatible(
    name: str,
    url: str,
    api_key: str,
    models: list[str],
    history: list[dict[str, str]],
    prompt_text: str,
    image_b64: str | None,
    mime_type: str,
):
    if not api_key:
        return None, None

    messages: list[dict] = list(history[:-1])
    if image_b64:
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{image_b64}"},
                    },
                ],
            }
        )
    else:
        messages.append({"role": "user", "content": prompt_text})

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    for model in models:
        try:
            r = requests.post(
                url,
                headers=headers,
                json={"model": model, "messages": messages},
                timeout=45,
            )
            if r.status_code in (429, 500, 503):
                logger.warning(f"{name} {model} returned {r.status_code}. Falling back...")
                continue
            if not r.ok:
                logger.error(f"{name} {model} error {r.status_code}: {r.text[:250]}")
                continue
            choices = r.json().get("choices") or []
            if choices:
                content = (choices[0].get("message", {}).get("content") or "").strip()
                content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                if content:
                    return content, f"{name} ({model})"
        except Exception as e:
            logger.warning(f"{name} {model} exception: {e}")
    return None, None


def generate_with_fallback(
    history: list[dict[str, str]],
    prompt_text: str,
    image_bytes: bytes | None,
    mime_type: str,
):
    image_b64 = base64.b64encode(image_bytes).decode("utf-8") if image_bytes else None

    reply, provider = call_gemini(history, prompt_text, image_b64, mime_type)
    if reply:
        return reply, provider

    groq_models = GROQ_VISION_MODELS if image_b64 else GROQ_TEXT_MODELS
    reply, provider = call_openai_compatible(
        "Groq",
        "https://api.groq.com/openai/v1/chat/completions",
        GROQ_API_KEY,
        groq_models,
        history,
        prompt_text,
        image_b64,
        mime_type,
    )
    if reply:
        return reply, provider

    return call_openai_compatible(
        "OpenRouter",
        "https://openrouter.ai/api/v1/chat/completions",
        OPENROUTER_API_KEY,
        OPENROUTER_MODELS,
        history,
        prompt_text,
        image_b64,
        mime_type,
    )


def handle_update(update: dict) -> None:
    update_id = update.get("update_id")
    if isinstance(update_id, int):
        with state_lock:
            if update_id in seen_updates:
                return
            seen_updates.append(update_id)

    msg = update.get("message")
    if not msg:
        return

    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        send_telegram_message(
            chat_id,
            "Send me a photo or screenshot of any question (with or without a caption) and I'll solve it!\n"
            "Use /reset to clear chat memory.",
        )
        return

    if text.startswith("/reset"):
        with state_lock:
            user_histories.pop(chat_id, None)
        send_telegram_message(chat_id, "Chat history cleared!")
        return

    image_bytes = None
    mime_type = "image/jpeg"
    caption = (msg.get("caption") or "").strip()

    if msg.get("photo"):
        file_id = msg["photo"][-1]["file_id"]
        send_typing(chat_id)
        image_bytes = download_telegram_file(file_id)
        prompt_text = caption if caption else DEFAULT_IMAGE_PROMPT
        history_label = f"[Question image sent] {caption}" if caption else "[Question image sent]"
    elif msg.get("document") and (msg["document"].get("mime_type") or "").startswith("image/"):
        file_id = msg["document"]["file_id"]
        mime_type = msg["document"]["mime_type"]
        send_typing(chat_id)
        image_bytes = download_telegram_file(file_id)
        prompt_text = caption if caption else DEFAULT_IMAGE_PROMPT
        history_label = f"[Question image sent] {caption}" if caption else "[Question image sent]"
    elif text:
        send_typing(chat_id)
        prompt_text = text
        history_label = text
    else:
        return

    if (msg.get("photo") or msg.get("document")) and not image_bytes:
        send_telegram_message(chat_id, "Could not download that image. Please resend it.")
        return

    with state_lock:
        history = list(user_histories.get(chat_id, []))
        history.append({"role": "user", "content": history_label})
        if len(history) > MAX_HISTORY:
            history = history[-MAX_HISTORY:]
            while history and history[0]["role"] != "user":
                history.pop(0)

    reply, provider = generate_with_fallback(history, prompt_text, image_bytes, mime_type)

    if reply:
        history.append({"role": "assistant", "content": reply})
        with state_lock:
            user_histories[chat_id] = history
        logger.info(f"Replied to {chat_id} via {provider}")
        send_telegram_message(chat_id, reply)
    else:
        send_telegram_message(chat_id, "All free providers hit limits right now. Try again in a minute!")


@app.get("/")
def health():
    return "Bot is alive!", 200


@app.post("/webhook")
def webhook():
    if not WEBHOOK_SECRET:
        logger.error("WEBHOOK_SECRET is not set.")
        return "Misconfigured", 500
    incoming = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(incoming, WEBHOOK_SECRET):
        return "Unauthorized", 401
    data = request.get_json(silent=True) or {}
    threading.Thread(target=handle_update, args=(data,), daemon=True).start()
    return "OK", 200
