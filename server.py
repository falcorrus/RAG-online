from fastapi import FastAPI, HTTPException, Depends, Header, Request, BackgroundTasks
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import httpx
import os
import json
import uuid
import re
from typing import Optional, List
from dotenv import load_dotenv
from passlib.context import CryptContext
import jwt
from datetime import datetime, timedelta
import tiktoken # Import tiktoken
import subprocess
import asyncio

load_dotenv(override=True)
API_KEY = os.getenv("OPENROUTER_API_KEY")
SECRET_KEY = os.getenv("JWT_SECRET", "super-secret-key-change-me")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
STORAGE_DIR = "storage"
TENANTS_FILE = os.path.join(STORAGE_DIR, "tenants.json")

# Define token limits
MAX_TOKENS = 300000
ENCODING_NAME = "cl100k_base" # This encoding works for gpt models, Gemini might use different one

def count_tokens(text: str) -> int:
    """Counts tokens using a tiktoken encoder."""
    encoding = tiktoken.get_encoding(ENCODING_NAME)
    return len(encoding.encode(text))

def limit_context_by_tokens(text: str, max_tokens: int) -> str:
    """Limits text by tokens, trying to keep whole words."""
    encoding = tiktoken.get_encoding(ENCODING_NAME)
    encoded = encoding.encode(text)
    
    if len(encoded) <= max_tokens:
        return text
    
    return encoding.decode(encoded[:max_tokens])

if not os.path.exists(STORAGE_DIR):
    os.makedirs(STORAGE_DIR)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Models ---
class UserAuth(BaseModel):
    email: str
    password: str
    subdomain: Optional[str] = None
class TenantSettings(BaseModel):
    initiallyOpen: bool
    theme: Optional[str] = "glass"
    sourceText: Optional[str] = None
    underAnswerText: Optional[str] = None

# --- Utils ---
class ChatRequest(BaseModel):
    query: str
    lang: Optional[str] = "ru"

# --- Utils ---
def get_tenants():
    if not os.path.exists(TENANTS_FILE):
        return {}
    with open(TENANTS_FILE, 'r') as f:
        try:
            return json.load(f)
        except:
            return {}

def save_tenants(tenants):
    with open(TENANTS_FILE, 'w') as f:
        json.dump(tenants, f, indent=4)

def get_subdomain_by_email(email: str):
    tenants = get_tenants()
    tenant = tenants.get(email)
    if tenant and tenant.get("subdomain"):
        return tenant["subdomain"]
    # Fallback for new registrations or legacy
    return re.sub(r'[^a-zA-Z0-9]', '_', email.lower())

def get_tenant_dir(subdomain: str):
    """Returns the path to the tenant's private directory, creating it if needed."""
    path = os.path.join(STORAGE_DIR, subdomain)
    if not os.path.exists(path):
        os.makedirs(path, exist_ok=True)
    return path

def get_tenant_log_path(email: str):
    sub = get_subdomain_by_email(email)
    return os.path.join(get_tenant_dir(sub), "logs.json")

def load_tenant_logs(email: str) -> List[dict]:
    path = get_tenant_log_path(email)
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            return []
    return []

def save_tenant_logs(email: str, logs: List[dict]):
    path = get_tenant_log_path(email)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(logs, f, indent=4, ensure_ascii=False)

def get_tenant_info_by_host(host: str):
    """Returns (owner_email, target_subdomain_or_folder) based on host."""
    if not host:
        return "ekirshin@gmail.com", "ekirshin"
    
    host = host.lower().split(':')[0]
    
    # 1. Main site - Always primary admin and primary folder
    if host in ["easyfaq.online", "rag.reloto.ru", "dev.rag.reloto.ru", "localhost", "127.0.0.1"]:
        return "ekirshin@gmail.com", "ekirshin"

    # 2. Project subdomains (*.easyfaq.online or *.rag.reloto.ru)
    for suffix in [".easyfaq.online", ".rag.reloto.ru"]:
        if host.endswith(suffix):
            subdomain = host[:-len(suffix)].split('.')[-1]
            
            tenants = get_tenants()
            for email, data in tenants.items():
                if data.get("subdomain") == subdomain:
                    return email, subdomain
            return None, None
    
    # 3. Fallback
    return "ekirshin@gmail.com", "ekirshin"

def create_token(email: str, is_admin: bool = False):
    payload = { "sub": email, "admin": is_admin, "exp": datetime.utcnow() + timedelta(days=30) }
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")

async def get_current_user(authorization: str = Header(None), required: bool = True):
    if authorization:
        print(f"DEBUG: get_current_user auth: {authorization[:20]}...", flush=True)
    if not authorization or not authorization.startswith("Bearer "):
        if required: raise HTTPException(status_code=401, detail="Missing or invalid token")
        return None
    token = authorization.split(" ")[1]
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    except:
        if required: raise HTTPException(status_code=401, detail="Invalid token")
        return None

LIMIT_FILE = "storage/aidev_limit.txt"

def is_aidev_limited() -> bool:
    if not os.path.exists(LIMIT_FILE):
        return False
    try:
        with open(LIMIT_FILE, "r") as f:
            content = f.read().strip()
        # If it's old date format (YYYY-MM-DD), migrate or check
        if "-" in content and len(content) == 10:
            today = datetime.now().strftime("%Y-%m-%d")
            return content == today
        # Timestamp format: reset after 15 minutes (900 seconds)
        saved_timestamp = float(content)
        return (time.time() - saved_timestamp) < 900
    except:
        return False

def mark_aidev_limited():
    try:
        os.makedirs(os.path.dirname(LIMIT_FILE), exist_ok=True)
        with open(LIMIT_FILE, "w") as f:
            f.write(str(time.time()))
        print(f"DEBUG: Marked ai.dev as limited for 15 minutes", flush=True)
    except Exception as e:
        print(f"ERROR: Failed to write {LIMIT_FILE}: {e}", flush=True)

async def call_gemini_api(payload: dict, headers: dict, timeout: float = 15.0):
    aidev_key = os.getenv("AIDEV_API_KEY")
    openrouter_key = os.getenv("OPENROUTER_API_KEY")
    
    use_openrouter = False
    if not aidev_key or is_aidev_limited():
        if openrouter_key:
            use_openrouter = True

    if use_openrouter:
        # --- OPENROUTER PATH ---
        api_url = "https://openrouter.ai/api/v1/chat/completions"
        primary_model = "google/gemini-2.0-flash-001"
        fallback_model = "google/gemini-2.0-flash-lite-001"
        
        headers_copy = headers.copy()
        headers_copy["Authorization"] = f"Bearer {openrouter_key}"
        
        payload_copy = payload.copy()
        payload_copy["model"] = primary_model
        
        async with httpx.AsyncClient() as client:
            try:
                print(f"DEBUG: [OpenRouter] Trying primary model '{primary_model}'...", flush=True)
                resp = await client.post(api_url, headers=headers_copy, json=payload_copy, timeout=timeout)
                if resp.status_code == 200:
                    return resp
                print(f"WARNING: [OpenRouter] Primary model '{primary_model}' failed with status {resp.status_code}: {resp.text}", flush=True)
            except Exception as e:
                print(f"WARNING: [OpenRouter] Primary model '{primary_model}' failed with exception: {e}", flush=True)
                
            payload_copy["model"] = fallback_model
            try:
                print(f"DEBUG: [OpenRouter] Trying fallback model '{fallback_model}'...", flush=True)
                resp = await client.post(api_url, headers=headers_copy, json=payload_copy, timeout=timeout)
                if resp.status_code == 200:
                    return resp
            except Exception as e:
                print(f"ERROR: [OpenRouter] Fallback model '{fallback_model}' failed: {e}", flush=True)
            
            # If OpenRouter failed and we have aidev_key, fallback to ai.dev
            if aidev_key:
                print("DEBUG: [OpenRouter] Failed. Fallback to ai.dev...", flush=True)
                resp = await _call_aidev_api_direct(payload, headers, timeout)
                if resp.status_code == 200:
                    return resp
            
            # Emergency fallback: Local Ollama model on VPS
            return await _call_ollama_api_fallback(payload, timeout)
    else:
        resp = await _call_aidev_api_direct(payload, headers, timeout)
        if resp and resp.status_code == 200:
            return resp
        # If ai.dev failed, try OpenRouter if key is present
        if openrouter_key:
            print("DEBUG: [ai.dev] Failed. Fallback to OpenRouter...", flush=True)
            return await call_gemini_api(payload, headers, timeout)
        # Emergency fallback: Local Ollama model on VPS
        return await _call_ollama_api_fallback(payload, timeout)

async def _call_ollama_api_fallback(payload: dict, timeout: float = 60.0):
    ollama_url = "http://127.0.0.1:11434/v1/chat/completions"
    model = "gemma4:e4b"
    payload_copy = payload.copy()
    payload_copy["model"] = model
    
    print(f"DEBUG: [Ollama Fallback] Trying local model '{model}'...", flush=True)
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(ollama_url, json=payload_copy, timeout=timeout)
            if resp.status_code == 200:
                return resp
            print(f"WARNING: [Ollama Fallback] Local model failed with status {resp.status_code}", flush=True)
            return resp
        except Exception as e:
            print(f"ERROR: [Ollama Fallback] Local model failed with exception: {e}", flush=True)
            raise e

async def _call_aidev_api_direct(payload: dict, headers: dict, timeout: float = 15.0):
    aidev_key = os.getenv("AIDEV_API_KEY")
    openrouter_key = os.getenv("OPENROUTER_API_KEY")
    api_url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    primary_model = "gemini-2.5-flash"
    fallback_model = "gemini-2.5-flash-lite"
    
    headers_copy = headers.copy()
    headers_copy["Authorization"] = f"Bearer {aidev_key}"
    
    payload_copy = payload.copy()
    payload_copy["model"] = primary_model
    
    async with httpx.AsyncClient() as client:
        try:
            print(f"DEBUG: [ai.dev] Trying primary model '{primary_model}'...", flush=True)
            resp = await client.post(api_url, headers=headers_copy, json=payload_copy, timeout=timeout)
            if resp.status_code == 200:
                return resp
            
            if resp.status_code == 429:
                print(f"WARNING: [ai.dev] Primary model hit 429. Marking ai.dev as limited.", flush=True)
                mark_aidev_limited()
                if openrouter_key:
                    print("DEBUG: Switching to OpenRouter fallback immediately...", flush=True)
                    return await call_gemini_api(payload, headers, timeout)
            
            print(f"WARNING: [ai.dev] Primary model failed with status {resp.status_code}: {resp.text}", flush=True)
        except Exception as e:
            print(f"WARNING: [ai.dev] Primary model failed with exception: {e}", flush=True)
            
        payload_copy["model"] = fallback_model
        try:
            print(f"DEBUG: [ai.dev] Trying fallback model '{fallback_model}'...", flush=True)
            resp = await client.post(api_url, headers=headers_copy, json=payload_copy, timeout=timeout)
            
            if resp.status_code == 429:
                print(f"WARNING: [ai.dev] Fallback model hit 429. Marking ai.dev as limited.", flush=True)
                mark_aidev_limited()
                if openrouter_key:
                    print("DEBUG: Switching to OpenRouter fallback immediately...", flush=True)
                    return await call_gemini_api(payload, headers, timeout)
                    
            return resp
        except Exception as e:
            print(f"ERROR: [ai.dev] Fallback model failed with exception: {e}", flush=True)
            if openrouter_key:
                print("DEBUG: Switching to OpenRouter fallback due to exception...", flush=True)
                return await call_gemini_api(payload, headers, timeout)
            raise e

def load_genui_rules_from_catalog() -> str:
    catalog_path = "components_catalog.json"
    if not os.path.exists(catalog_path):
        return ""
    try:
        with open(catalog_path, "r", encoding="utf-8") as f:
            catalog = json.load(f)
        
        rules = "GENERATIVE UI RULES:\n"
        rules += "You MUST use these custom components (HTML tags) to present rich layouts like products, actions, lists, images, badges, links, or collapsible sections. DO NOT output raw markdown list tables or generic lists where these tags fit.\n\n"
        
        for comp_name, config in catalog.items():
            desc = config.get("description", "")
            attrs = config.get("attributes", {})
            children = config.get("children", "Content")
            
            # Generate example tag
            attr_str = ""
            for attr_name, attr_desc in attrs.items():
                attr_str += f' {attr_name}="Value"'
                
            rules += f"- <{comp_name}{attr_str}>{children}</{comp_name}> : {desc}\n"
            if attrs:
                rules += "  Attributes:\n"
                for attr_name, attr_desc in attrs.items():
                    rules += f"    * {attr_name}: {attr_desc}\n"
                    
        rules += "\nExample output:\n"
        rules += "\"Вот наши тарифы:\n"
        rules += "<ui-card title='Старт' price='Бесплатно'><ui-badge>Выгодно</ui-badge> Базовая функциональность.</ui-card>\n"
        rules += "Для деталей кликните:\n"
        rules += "<ui-accordion title='Технические требования'>Требуется браузер с поддержкой HTML5.</ui-accordion>\n"
        rules += "Для заказа нажмите: <ui-button>Записаться</ui-button> или пишите в <ui-link href='https://t.me/example'>Telegram</ui-link>\"\n"
        
        return rules
    except Exception as e:
        print(f"Error generating GenUI rules from catalog: {e}", flush=True)
        return ""

async def _call_ollama_stream_fallback(payload: dict, timeout: float = 60.0):
    ollama_url = "http://127.0.0.1:11434/v1/chat/completions"
    model = "gemma4:e4b"
    payload_copy = payload.copy()
    payload_copy["model"] = model
    payload_copy["stream"] = True
    
    print(f"DEBUG: [Ollama Stream Fallback] Trying local model '{model}'...", flush=True)
    async with httpx.AsyncClient() as client:
        try:
            async with client.stream("POST", ollama_url, json=payload_copy, timeout=timeout) as response:
                if response.status_code == 200:
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            yield line + "\n\n"
                    return
                print(f"WARNING: [Ollama Stream] Local model failed with status {response.status_code}", flush=True)
        except Exception as e:
            print(f"WARNING: [Ollama Stream] Local model failed with exception: {e}", flush=True)

async def call_gemini_api_stream(payload: dict, headers: dict, timeout: float = 30.0):
    payload = payload.copy()
    payload["stream"] = True
    
    aidev_key = os.getenv("AIDEV_API_KEY")
    openrouter_key = os.getenv("OPENROUTER_API_KEY")
    
    use_openrouter = False
    if not aidev_key or is_aidev_limited():
        if openrouter_key:
            use_openrouter = True

    chunk_yielded = False

    if use_openrouter:
        api_url = "https://openrouter.ai/api/v1/chat/completions"
        primary_model = "google/gemini-2.0-flash-001"
        fallback_model = "google/gemini-2.0-flash-lite-001"
        
        headers_copy = headers.copy()
        headers_copy["Authorization"] = f"Bearer {openrouter_key}"
        
        payload_copy = payload.copy()
        payload_copy["model"] = primary_model
        
        async with httpx.AsyncClient() as client:
            try:
                print(f"DEBUG: [OpenRouter Stream] Trying primary model '{primary_model}'...", flush=True)
                async with client.stream("POST", api_url, headers=headers_copy, json=payload_copy, timeout=timeout) as response:
                    if response.status_code == 200:
                        async for line in response.aiter_lines():
                            if line.startswith("data: "):
                                yield line + "\n\n"
                                chunk_yielded = True
                        return
                    print(f"WARNING: [OpenRouter Stream] Primary model failed with status {response.status_code}", flush=True)
            except Exception as e:
                print(f"WARNING: [OpenRouter Stream] Primary model failed with exception: {e}", flush=True)
                
            payload_copy["model"] = fallback_model
            try:
                print(f"DEBUG: [OpenRouter Stream] Trying fallback model '{fallback_model}'...", flush=True)
                async with client.stream("POST", api_url, headers=headers_copy, json=payload_copy, timeout=timeout) as response:
                    if response.status_code == 200:
                        async for line in response.aiter_lines():
                            if line.startswith("data: "):
                                yield line + "\n\n"
                                chunk_yielded = True
                        return
                    print(f"WARNING: [OpenRouter Stream] Fallback model failed with status {response.status_code}", flush=True)
            except Exception as e:
                print(f"ERROR: [OpenRouter Stream] Fallback model '{fallback_model}' failed: {e}", flush=True)

        # If OpenRouter failed and we have aidev_key, attempt fallback to ai.dev
        if aidev_key and not chunk_yielded:
            print("DEBUG: [OpenRouter Stream] Failed. Attempting fallback to ai.dev...", flush=True)
            async for chunk in _call_aidev_api_stream_direct(payload, headers, timeout):
                yield chunk
                chunk_yielded = True
            if chunk_yielded:
                return

    else:
        async for chunk in _call_aidev_api_stream_direct(payload, headers, timeout):
            yield chunk
            chunk_yielded = True
        if chunk_yielded:
            return

    # Emergency fallback: Local Ollama model on VPS
    if not chunk_yielded:
        print("DEBUG: Cloud AI streaming providers failed. Trying local VPS Ollama model...", flush=True)
        async for chunk in _call_ollama_stream_fallback(payload, timeout=60.0):
            yield chunk
            chunk_yielded = True

    if not chunk_yielded:
        print("ERROR: All AI streaming providers failed. Emitting fallback error message.", flush=True)
        yield f"data: {json.dumps({'choices': [{'delta': {'content': 'Сервис временного ответа ИИ недоступен. Попробуйте еще раз через минуту.'}}]})}\n\n"

async def _call_aidev_api_stream_direct(payload: dict, headers: dict, timeout: float = 30.0):
    aidev_key = os.getenv("AIDEV_API_KEY")
    openrouter_key = os.getenv("OPENROUTER_API_KEY")
    api_url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    primary_model = "gemini-2.5-flash"
    fallback_model = "gemini-2.5-flash-lite"
    
    headers_copy = headers.copy()
    headers_copy["Authorization"] = f"Bearer {aidev_key}"
    
    payload_copy = payload.copy()
    payload_copy["model"] = primary_model
    
    chunk_yielded = False
    async with httpx.AsyncClient() as client:
        try:
            print(f"DEBUG: [ai.dev Stream] Trying primary model '{primary_model}'...", flush=True)
            async with client.stream("POST", api_url, headers=headers_copy, json=payload_copy, timeout=timeout) as response:
                if response.status_code == 200:
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            yield line + "\n\n"
                            chunk_yielded = True
                    return
                if response.status_code == 429:
                    print(f"WARNING: [ai.dev Stream] Hit 429. Marking limited.", flush=True)
                    mark_aidev_limited()
                    if openrouter_key:
                        async for chunk in call_gemini_api_stream(payload, headers, timeout):
                            yield chunk
                        return
        except Exception as e:
            print(f"WARNING: [ai.dev Stream] Primary model failed with exception: {e}", flush=True)
            
        payload_copy["model"] = fallback_model
        try:
            print(f"DEBUG: [ai.dev Stream] Trying fallback model '{fallback_model}'...", flush=True)
            async with client.stream("POST", api_url, headers=headers_copy, json=payload_copy, timeout=timeout) as response:
                if response.status_code == 200:
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            yield line + "\n\n"
                            chunk_yielded = True
                    return
                if response.status_code == 429:
                    print(f"WARNING: [ai.dev Stream] Fallback hit 429. Marking limited.", flush=True)
                    mark_aidev_limited()
                    if openrouter_key:
                        async for chunk in call_gemini_api_stream(payload, headers, timeout):
                            yield chunk
                        return
        except Exception as e:
            print(f"ERROR: [ai.dev Stream] Fallback failed: {e}", flush=True)
            if openrouter_key:
                async for chunk in call_gemini_api_stream(payload, headers, timeout):
                    yield chunk
                return
                yield f"data: {json.dumps({'choices': [{'delta': {'content': 'AI connection error'}}]})}\n\n"

async def generate_kb_suggestions(owner_email: str, content: str):
    """Automatically generate suggested questions and business name from KB content using AI."""
    print(f"DEBUG: Starting generate_kb_suggestions for {owner_email}", flush=True)
    
    tenants = get_tenants()
    if owner_email not in tenants: return

    if not content.strip():
        print(f"DEBUG: Empty content for {owner_email}, clearing caches", flush=True)
        tenants[owner_email]["suggestions_cache"] = {}
        tenants[owner_email]["business_names_cache"] = {}
        tenants[owner_email]["underAnswer_cache"] = {}
        save_tenants(tenants)
        return

    lang_map = {"ru": "Russian", "en": "English", "pt": "Portuguese"}
    all_suggestions = {}
    all_names = {}
    detected_lang_code = "ru" # Default to Russian if detection fails
    # Heuristic for language detection of KB content via OpenRouter
    try:
        prompt = f"Detect the primary language of the following text. Return ONLY the 2-letter ISO 639-1 code (e.g., 'en', 'ru', 'pt'). Text: {content[:1000]}"
        print(f"DEBUG: Sending lang detection prompt for {owner_email}", flush=True)
        headers = {
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://easyfaq.online",
            "X-Title": "easyFAQ"
        }
        payload = {
            "messages": [
                {"role": "user", "content": prompt}
            ],
            "temperature": 0.1
        }
        resp = await call_gemini_api(payload, headers, timeout=5.0)
        if resp.status_code == 200:
            code = resp.json()['choices'][0]['message']['content'].strip().lower()
            if code in lang_map:
                detected_lang_code = code
                print(f"DEBUG: Detected language for {owner_email}: {detected_lang_code}", flush=True)
        else:
            print(f"ERROR: Lang detection API call failed with status {resp.status_code}: {resp.text}", flush=True)
    except Exception as e:
        print(f"ERROR: Error detecting language for {owner_email}: {e}", flush=True)

    # Simple heuristic if AI fails
    found_q = re.findall(r'\*\*(.*?\?)\*\*', content)
    
    # Clean content from HTML comments before sending to AI
    clean_content_for_ai = re.sub(r'<!--.*?-->', '', content, flags=re.DOTALL)
    
    for code, lang_name in lang_map.items():
        print(f"DEBUG: Generating suggestions for {owner_email} in language {code}", flush=True)
        try:
            # Apply token limit to content for prompt
            limited_content = limit_context_by_tokens(clean_content_for_ai, 20000) # Use 20000 tokens for suggestions/name extraction
            
            prompt = f"""Analyze this Knowledge Base content. 
IMPORTANT: You MUST generate the output in {lang_name} language. Even if the KB text below is in another language, you MUST TRANSLATE your generated questions and the Business Name into {lang_name}.

1. Generate 3 typical short questions in {lang_name}. The questions MUST be directly and comprehensively answerable using ONLY the provided KB text.
2. Extract the Business Name from the "## Название" section under "Общие настройки" and TRANSLATE it into {lang_name}.
3. Extract the Under-Answer Text (signature) from the "## Подпись" section under "Общие настройки". Keep it EXACTLY as it appears, but translated to {lang_name} ONLY if it contains descriptive labels (e.g., "Contact:"). 

Return ONLY a JSON object: {{"suggestions": ["q1", "q2", "q3"], "businessName": "Name", "underAnswerText": "Contact info"}}.
KB content: 
---
{limited_content}
---"""
            
            headers = {
                "Authorization": f"Bearer {API_KEY}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://easyfaq.online",
                "X-Title": "easyFAQ"
            }
            payload = {
                "messages": [
                    {"role": "user", "content": prompt}
                ],
                "temperature": 0.2
            }
            resp = await call_gemini_api(payload, headers, timeout=15.0)
            if resp.status_code == 200:
                text = resp.json()['choices'][0]['message']['content']
                clean_text = re.sub(r'```json\s*|\s*```', '', text).strip()
                try:
                    data = json.loads(clean_text)
                    all_suggestions[code] = data.get("suggestions", [])
                    
                    b_name = data.get("businessName", "").strip()
                    # If English name still contains Cyrillic, try to strip it or use fallback
                    if code == "en" and any('\u0400' <= c <= '\u04FF' for c in b_name):
                        b_name = re.sub(r'\s*\([\u0400-\u04FF\s]+\)', '', b_name)
                        if any('\u0400' <= c <= '\u04FF' for c in b_name):
                            b_name = "AI Knowledge Base" 
                    all_names[code] = b_name
                    
                    if "under_answers" not in locals(): under_answers = {}
                    under_answers[code] = data.get("underAnswerText", "").strip()
                    
                    print(f"DEBUG: Generated for {owner_email}, {code}: suggestions={len(all_suggestions[code])}, name={all_names[code]}, underAnswer={under_answers[code]}", flush=True)
                except json.JSONDecodeError as json_err:
                    print(f"ERROR: JSONDecodeError for {code}: {json_err}")
                    all_suggestions[code] = found_q[:3]
        except Exception as e:
            print(f"ERROR: Error generating suggestions for {code}: {e}")
    
    tenants = get_tenants()
    if owner_email in tenants:
        tenants[owner_email]["suggestions_cache"] = all_suggestions
        tenants[owner_email]["business_names_cache"] = all_names
        if "under_answers" in locals():
            tenants[owner_email]["underAnswer_cache"] = under_answers
        tenants[owner_email]["settings"]["defaultLang"] = detected_lang_code 
        save_tenants(tenants)

async def send_telegram_notification(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("DEBUG: Telegram notification skipped (missing config)", flush=True)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
    async with httpx.AsyncClient() as client:
        try:
            await client.post(url, json=payload, timeout=5.0)
        except Exception as e:
            print(f"ERROR: Failed to send Telegram notification: {e}", flush=True)

async def run_ssl_setup(subdomain: str):
    """Runs the SSL setup script for a new subdomain."""
    try:
        script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "setup_ssl.sh")
        if os.path.exists(script_path):
            print(f"DEBUG: Starting SSL setup for {subdomain}...", flush=True)
            # Run the script. It requires sudo, so ensure the server process has rights or script handles it.
            # In your setup_ssl.sh, there is a check for EUID -ne 0.
            process = await asyncio.create_subprocess_exec(
                "bash", script_path, subdomain,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            stdout, stderr = await process.communicate()
            
            if process.returncode == 0:
                print(f"DEBUG: SSL setup successful for {subdomain}", flush=True)
            else:
                print(f"ERROR: SSL setup failed for {subdomain}: {stderr.decode()}", flush=True)
        else:
            print(f"ERROR: setup_ssl.sh not found at {script_path}", flush=True)
    except Exception as e:
        print(f"ERROR: Exception during SSL setup for {subdomain}: {e}", flush=True)

def update_kb_file(subdomain: str, owner_email: str, under_answer_text: str):
    """Updates the underAnswerText (Signature) in the tenant's base.md file inside the General Settings section."""
    kb_path = os.path.join(get_tenant_dir(subdomain), "base.md")
    if not os.path.exists(kb_path):
        print(f"DEBUG: KB file does not exist at {kb_path}, skipping file update", flush=True)
        return

    try:
        with open(kb_path, 'r', encoding='utf-8') as f:
            content = f.read()
    except Exception as e:
        print(f"ERROR: Failed to read {kb_path}: {e}", flush=True)
        return

    # Find the General Settings section
    # Matches "# Общие настройки", "# General Settings", "# Configurações", "# Настройки" (case-insensitive)
    # and everything up to the next "# " heading or end of file
    pattern_section = re.compile(
        r'(?i)(#\s*(?:Общие настройки|General Settings|Configurações|Настройки).*?)(?=\n#\s|\Z)', 
        re.DOTALL
    )
    
    match_section = pattern_section.search(content)
    
    if match_section:
        section_text = match_section.group(1)
        # Find "## Подпись", "## Signature", "## Assinatura", "## underAnswerText" (case-insensitive)
        # and replace the content under it until the next "## " subheading or end of section
        pattern_signature = re.compile(
            r'(?i)(##\s*(?:Подпись|Signature|Assinatura|underAnswerText)[:\s]*\n)(.*?)(?=\n##|\Z)',
            re.DOTALL
        )
        match_sig = pattern_signature.search(section_text)
        if match_sig:
            new_sig_section = f"{match_sig.group(1)}{under_answer_text}\n"
            updated_section = section_text.replace(match_sig.group(0), new_sig_section)
        else:
            # If subheading not found, append it to the section
            updated_section = section_text.rstrip() + f"\n\n## Подпись\n{under_answer_text}\n"
        
        content = content.replace(section_text, updated_section)
    else:
        # If section not found, prepending it to the file
        tenants = get_tenants()
        tenant = tenants.get(owner_email, {})
        business_names = tenant.get("business_names_cache", {})
        business_name = next(iter(business_names.values()), "AI Knowledge Base") if business_names else "AI Knowledge Base"
        
        new_section = (
            f"# Общие настройки\n\n"
            f"## Название\n"
            f"{business_name}\n\n"
            f"## Подпись\n"
            f"{under_answer_text}\n\n"
        )
        content = new_section + content

    try:
        with open(kb_path, 'w', encoding='utf-8') as f:
            f.write(content)
        print(f"DEBUG: Successfully updated underAnswerText in {kb_path}", flush=True)
    except Exception as e:
        print(f"ERROR: Failed to write updated KB file {kb_path}: {e}", flush=True)

# --- Routes ---
@app.post("/api/auth/register")
async def register(auth: UserAuth, background_tasks: BackgroundTasks):
    email = auth.email.strip().lower() if auth.email else ""
    password = auth.password if auth.password else ""
    subdomain = auth.subdomain.strip().lower() if auth.subdomain else ""

    print(f"DEBUG: Registration attempt for email: '{email}', subdomain: '{subdomain}'", flush=True)

    if not email or not password or not subdomain:
        print(f"DEBUG: Registration failed - missing required fields", flush=True)
        raise HTTPException(status_code=400, detail="Email, password, and subdomain are required")

    tenants = get_tenants()
    if email in tenants:
        print(f"DEBUG: Registration failed - user '{email}' already exists", flush=True)
        raise HTTPException(status_code=400, detail="User already exists")
    
    # Cleanup subdomain (alphanumeric and hyphens only)
    sub = re.sub(r'[^a-zA-Z0-9-]', '', subdomain)
    
    if not sub:
        raise HTTPException(status_code=400, detail="Invalid subdomain format")
    
    # Check for subdomain uniqueness
    for existing_email, data in tenants.items():
        if data.get("subdomain") == sub:
            print(f"DEBUG: Registration failed - subdomain '{sub}' taken", flush=True)
            raise HTTPException(status_code=400, detail=f"Subdomain '{sub}' is already taken")
    
    # Create directory immediately
    get_tenant_dir(sub)
    
    tenants[email] = {
        "password": pwd_context.hash(auth.password),
        "is_admin": email == "ekirshin@gmail.com",
        "subdomain": sub,
        "settings": {"initiallyOpen": True, "theme": "glass"},
        "suggestions_cache": {}
    }
    save_tenants(tenants)
    
    # Send notification
    now = datetime.now().strftime("%d.%m.%Y %H:%M")
    notif_msg = f"🚀 *Новая регистрация в RAG-online!*\n\n📧 *Email:* `{email}`\n🌐 *Поддомен:* `{sub}`\n⏰ *Время:* {now}"
    background_tasks.add_task(send_telegram_notification, notif_msg)
    background_tasks.add_task(run_ssl_setup, sub)
    
    print(f"DEBUG: Registration successful for '{email}'", flush=True)
    return { "token": create_token(email, tenants[email]["is_admin"]), "subdomain": sub }

@app.get("/api/settings")
async def get_public_settings(request: Request, lang: str = "ru"):
    host = request.headers.get("host", "").lower().split(':')[0]
    is_main_site = host in ["easyfaq.online", "rag.reloto.ru", "dev.rag.reloto.ru", "localhost", "127.0.0.1"]
    
    owner_email, subdomain = get_tenant_info_by_host(host)
    if not owner_email:
        return {"initiallyOpen": True, "businessName": "AI Knowledge Base", "kb_exists": False, "subdomain": "", "underAnswerText": "", "is_main_site": is_main_site}
    
    tenants = get_tenants()
    if owner_email in tenants:
        tenant = tenants[owner_email]
        settings = tenant.get("settings", {}).copy()
        
        # Priority 1: Use cached translated business name from KB
        kb_name = tenant.get("business_names_cache", {}).get(lang)
        if kb_name:
            settings["businessName"] = kb_name
            
        # Priority 1: Use manually set under-answer text from settings
        # Priority 2: Use automated under-answer text from KB
        manual_under = settings.get("underAnswerText")
        if manual_under:
             settings["underAnswerText"] = manual_under
        else:
             settings["underAnswerText"] = tenant.get("underAnswer_cache", {}).get(lang, "")
            
        settings["subdomain"] = subdomain
        kb_path = os.path.join(get_tenant_dir(subdomain), "base.md")
        settings["kb_exists"] = os.path.exists(kb_path) and os.path.getsize(kb_path) > 0
        settings["is_main_site"] = is_main_site
        return settings
    return {"initiallyOpen": True, "businessName": "AI Knowledge Base", "kb_exists": False, "subdomain": "", "underAnswerText": "", "is_main_site": is_main_site}

@app.post("/api/tenant/settings")
async def save_settings_route(settings: TenantSettings, user=Depends(get_current_user)):
    try:
        user_email = user.get("sub")
        if not user_email:
            print("DEBUG: No email in token", flush=True)
            raise HTTPException(status_code=401, detail="Invalid token payload")
            
        print(f"DEBUG: Saving settings for {user_email}: {settings.dict()}", flush=True)
        tenants = get_tenants()
        if user_email in tenants:
            # Update initiallyOpen, theme and underAnswerText
            tenants[user_email]["settings"]["initiallyOpen"] = settings.initiallyOpen
            tenants[user_email]["settings"]["theme"] = settings.theme
            tenants[user_email]["settings"]["underAnswerText"] = settings.underAnswerText
            
            # Immediately update the underAnswer_cache for all languages to ensure the cache stays fresh
            if "underAnswer_cache" not in tenants[user_email]:
                tenants[user_email]["underAnswer_cache"] = {}
            for lang in ["ru", "en", "pt"]:
                tenants[user_email]["underAnswer_cache"][lang] = settings.underAnswerText or ""
                
            save_tenants(tenants)
            
            # Update the base.md file with the new signature (so downloading file has the edits)
            subdomain = get_subdomain_by_email(user_email)
            update_kb_file(subdomain, user_email, settings.underAnswerText or "")
            
            print(f"DEBUG: Settings saved successfully for {user_email}", flush=True)
            return {"status": "ok"}
        
        print(f"DEBUG: Tenant {user_email} not found in database", flush=True)
        raise HTTPException(status_code=404, detail="Tenant not found")
    except Exception as e:
        print(f"DEBUG: Error in save_settings_route: {e}", flush=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/auth/login")
async def login(auth: UserAuth, request: Request):
    email = auth.email.strip().lower()
    host = request.headers.get("host", "")
    print(f"DEBUG: Login attempt for email: '{email}' on host: '{host}'", flush=True)
    
    tenants = get_tenants()
    user = tenants.get(email)
    if not user:
        print(f"DEBUG: Login failed - user '{email}' not found in tenants", flush=True)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    
    if not pwd_context.verify(auth.password, user["password"]):
        print(f"DEBUG: Login failed - password mismatch for '{email}'", flush=True)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Domain restriction check
    expected_owner, _ = get_tenant_info_by_host(host)
    # Special case: allow admin/default tenant on localhost or raw IP for debugging
    is_local = "localhost" in host or "127.0.0.1" in host or re.match(r"^\d+\.\d+\.\d+\.\d+", host)
    
    # Each user can only login to their own subdomain
    if not is_local and email != expected_owner:
        print(f"DEBUG: Login blocked - User '{email}' cannot login on host '{host}' (belongs to '{expected_owner}')", flush=True)
        raise HTTPException(status_code=403, detail="Access denied for this domain")
        
    print(f"DEBUG: Login successful for '{email}'", flush=True)
    return { "token": create_token(email, user.get("is_admin", False)), "subdomain": user.get("subdomain") }

@app.post("/api/tenant/kb")
async def upload_kb(data: dict, background_tasks: BackgroundTasks, user=Depends(get_current_user)):
    owner_email = user["sub"]
    tenants = get_tenants()
    print(f"DEBUG: upload_kb attempt for {owner_email}. Tenants keys: {list(tenants.keys())}", flush=True)
    if owner_email not in tenants:
        print(f"ERROR: Tenant {owner_email} not found in tenants list!", flush=True)
        raise HTTPException(status_code=404, detail="Tenant not found")

    content = data.get("content", "")
    sub = get_subdomain_by_email(owner_email)
    kb_path = os.path.join(get_tenant_dir(sub), "base.md")

    print(f"DEBUG: Attempting to save KB for {owner_email} to {kb_path} (content length: {len(content)})", flush=True)
    try:
        with open(kb_path, 'w', encoding='utf-8') as f:
            f.write(content)
        print(f"DEBUG: KB file saved successfully: {kb_path}", flush=True)
    except Exception as e:
        print(f"ERROR: Failed to write KB file {kb_path}: {e}", flush=True)
        raise HTTPException(status_code=500, detail=f"Failed to save knowledge base file: {e}")

    # Immediately clear caches if content is empty
    if not content.strip():
        tenants[owner_email]["suggestions_cache"] = {}
        tenants[owner_email]["business_names_cache"] = {}
        tenants[owner_email]["underAnswer_cache"] = {}
        save_tenants(tenants)

    # Generate new suggestions in background
    background_tasks.add_task(generate_kb_suggestions, owner_email, content)
    return {"status": "ok"}

@app.get("/api/suggestions")
async def get_suggestions(request: Request, lang: str = "ru", authorization: str = Header(None)):
    user = await get_current_user(authorization, False)
    owner_email, host_subdomain = get_tenant_info_by_host(request.headers.get("host"))
    
    # Logic similar to chat_proxy
    if user:
        logged_email = user["sub"]
        is_admin = user.get("admin", False)
        if logged_email == owner_email or is_admin:
            owner_email = logged_email
    
    if not owner_email:
        return {"suggestions": ["Как оформить отпуск?", "График работы", "Контакты HR"]}
    
    print(f"DEBUG: get_suggestions for {owner_email}, requested lang: {lang}", flush=True)
    
    tenants = get_tenants()
    if owner_email in tenants:
        cache = tenants[owner_email].get("suggestions_cache", {})
        if cache.get(lang): 
            print(f"DEBUG: Returning cached suggestions for {lang}", flush=True)
            return {"suggestions": cache[lang]}
    
    print(f"DEBUG: No cache for {lang}, returning fallbacks", flush=True)
    fallbacks = {
        "ru": ["Как оформить отпуск?", "График работы", "Контакты HR"],
        "en": ["How to apply for leave?", "Work schedule", "HR Contacts"],
        "pt": ["Como solicitar férias?", "Horário de trabalho", "Contatos de RH"]
    }
    return {"suggestions": fallbacks.get(lang, fallbacks["ru"])}

@app.post("/api/chat")
async def chat_proxy(request: ChatRequest, req: Request, authorization: str = Header(None)):
    user = await get_current_user(authorization, False)
    owner_email, subdomain = get_tenant_info_by_host(req.headers.get("host"))
    
    if user:
        logged_email = user["sub"]
        is_admin = user.get("admin", False)
        
        if logged_email == owner_email or is_admin:
            owner_email = logged_email
            subdomain = get_subdomain_by_email(owner_email)
    
    if not owner_email or not subdomain:
        return {"answer": "Knowledge base not configured."}
    
    lang_map = {"ru": "Russian", "en": "English", "pt": "Portuguese"}
    target_lang = lang_map.get(request.lang, "Russian")
    
    print(f"Chat request: email={owner_email}, subdomain={subdomain}, lang={request.lang} ({target_lang})", flush=True)
    
    tenants = get_tenants()
    if owner_email not in tenants: return {"answer": "Knowledge base not configured."}
    
    kb_path = os.path.join(get_tenant_dir(subdomain), "base.md")
    context = ""
    if os.path.exists(kb_path):
        with open(kb_path, 'r', encoding='utf-8') as f: 
            context = f.read()
            
    context = re.sub(r'(?i)#\s*(Общие настройки|General Settings|Configurações|Служебная информация).*?(?=#|\Z)', '', context, flags=re.DOTALL)
    context = re.sub(r'<!--.*?-->', '', context, flags=re.DOTALL)

    if not context.strip():
        msg = {
            "Russian": "База знаний еще не настроена. Пожалуйста, загрузите информацию в настройках.",
            "English": "Knowledge base is not configured yet. Please upload information in settings.",
            "Portuguese": "A base de conhecimento ainda não está configurada. Por favor, carregue as informações nas configurações."
        }
        return {"answer": msg.get(target_lang, msg["English"])}

    default_prompt = """You are a helpful and professional Knowledge Base assistant.
Your goal is to provide accurate information based on the provided context.

MANDATORY RULES:
1. Detect the language of the user's query. You MUST answer EXCLUSIVELY in that language. Translate the context information to match the question's language naturally.
2. If the language of the query is ambiguous, cannot be determined, or is a code/nonsense block, you MUST answer EXCLUSIVELY in {target_lang}.
3. NEVER output text in any language other than the detected query language (or {target_lang} as fallback).
4. EXCLUDE SIGNATURES: Do NOT include contact info, telegram handles, or "General Settings" data from the context in your answer. This info is already displayed in the UI.
5. Maintain a helpful and professional tone.

{genui_rules}

CONTEXT:
---
{context}
---"""

    try:
        with open("MAIN_PROMPT.md", "r", encoding="utf-8") as f:
            prompt_template = f.read()
    except Exception as e:
        print(f"Error reading MAIN_PROMPT.md: {e}, using fallback", flush=True)
        prompt_template = default_prompt

    genui_rules_text = load_genui_rules_from_catalog()
    if not genui_rules_text:
        genui_rules_text = """GENERATIVE UI RULES:
You MUST use these custom tags when presenting options, pricing, images, badges or links. DO NOT use plain lists for services.
- <ui-button>Label</ui-button> : Use for EVERY internal action (e.g. "Записаться", "Узнать больше").
- <ui-card title="Name" price="Value">Description</ui-card> : Use for EACH service or product. Include price only if explicitly mentioned in the context (do NOT invent it).
- <ui-link href="URL">Label</ui-link> : Use for ALL external links (WhatsApp, Telegram, Website, Maps).
- <ui-image src="URL">Caption</ui-image> : Use to show photos of products, interior or team.
- <ui-badge>Label</ui-badge> : Use for highlights (e.g. "NEW", "HOT", "Акция", "В наличии")."""

    system_content = prompt_template.replace("{target_lang}", target_lang)\
                                     .replace("{genui_rules}", genui_rules_text)\
                                     .replace("{context}", limit_context_by_tokens(context, MAX_TOKENS))

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://easyfaq.online",
        "X-Title": "easyFAQ"
    }

    payload = {
        "messages": [
            {"role": "system", "content": system_content},
            {"role": "user", "content": request.query}
        ],
        "temperature": 0.2
    }

    async def event_generator():
        full_answer = ""
        try:
            async for chunk in call_gemini_api_stream(payload, headers):
                if chunk.strip().startswith("data: "):
                    data_str = chunk.strip()[6:]
                    if data_str == "[DONE]":
                        pass
                    else:
                        try:
                            data_json = json.loads(data_str)
                            delta = data_json.get("choices", [{}])[0].get("delta", {}).get("content", "")
                            full_answer += delta
                        except:
                            pass
                yield chunk
        finally:
            if full_answer:
                try:
                    logs = load_tenant_logs(owner_email)
                    logs.append({
                        "timestamp": datetime.now().isoformat(),
                        "lang": request.lang,
                        "query": request.query,
                        "answer": full_answer
                    })
                    save_tenant_logs(owner_email, logs)
                    print(f"AI response received ({len(full_answer)} chars) for {target_lang} (saved to logs)", flush=True)
                except Exception as ex:
                    print(f"Error saving chat log from stream: {ex}", flush=True)

    return StreamingResponse(event_generator(), media_type="text/event-stream")

@app.get("/api/tenant/logs")
async def get_conversation_logs(user=Depends(get_current_user)):
    owner_email = user["sub"]
    return {"logs": load_tenant_logs(owner_email)}

@app.delete("/api/tenant/logs")
async def clear_conversation_logs(user=Depends(get_current_user)):
    owner_email = user["sub"]
    save_tenant_logs(owner_email, [])
    return {"status": "ok"}

# Proxy other tenant routes
@app.get("/api/tenant/settings")
async def get_settings(user=Depends(get_current_user)):
    return get_tenants().get(user["sub"], {}).get("settings", {})

@app.get("/api/tenant/kb")
async def get_kb(user=Depends(get_current_user)):
    owner_email = user["sub"]
    sub = get_subdomain_by_email(owner_email)
    kb_path = os.path.join(get_tenant_dir(sub), "base.md")
    if os.path.exists(kb_path):
        try:
            with open(kb_path, 'r', encoding='utf-8') as f:
                return {"content": f.read()}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to read KB: {e}")
    return {"content": ""}

app.mount("/", StaticFiles(directory=".", html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8006)
