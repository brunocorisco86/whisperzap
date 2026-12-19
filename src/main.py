import os
import time
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from src.config import settings

logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Evita vazar a chave da API (?key=...) nas URLs registradas pelo httpx em nível INFO
for _noisy_logger in ("httpx", "httpcore"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)

from src.transcriber.router import router as transcriber_router
from src.dictionary.router import router as dictionary_router
from src.memory.router import router as memory_router
from src.contacts.router import router as contacts_router
from src.web.router import router as web_router, STATIC_DIR, require_auth
from fastapi import Depends
from src.audit.router import router as audit_router
from src.whatsapp.router import router as whatsapp_router
from src.audit.service import log_event
from src.memory.database import init_db
from src.scheduler.cron_service import start_scheduler, stop_scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Executa a inicialização do banco de dados e rotinas de agendamento em background."""
    init_db()
    start_scheduler()
    yield
    stop_scheduler()


app = FastAPI(
    title=settings.API_TITLE,
    version=settings.API_VERSION,
    description="Hermes Voice Memory — Transformando comunicação não estruturada em memória e inteligência.",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.middleware("http")
async def audit_logging_middleware(request: Request, call_next):
    """Middleware de auditoria estruturada e telemetria de latência."""
    start_time = time.time()
    path = request.url.path
    try:
        response = await call_next(request)
        duration_ms = (time.time() - start_time) * 1000

        # Filtra ruídos de polling estático e docs
        if not path.startswith("/static") and path != "/health" and not path.startswith("/docs") and not path.startswith("/openapi"):
            status_str = "SUCCESS" if response.status_code < 400 else "ERROR"
            module = "WEB" if path.startswith("/api/auth") or path == "/" or path == "/whatsapp-qr" else (
                "TRANSCRIBER" if "transcribe" in path else (
                    "AI_GATEWAY" if "ai" in path else (
                        "MEMORY" if "memory" in path or "messages" in path or "tasks" in path else "SYSTEM"
                    )
                )
            )
            log_event(
                module=module,
                action=f"{request.method} {path}",
                speaker=request.client.host if request.client else "unknown",
                status=status_str,
                duration_ms=duration_ms,
                details={"status_code": response.status_code, "client_ip": request.client.host if request.client else None},
            )
        return response
    except Exception as exc:
        duration_ms = (time.time() - start_time) * 1000
        log_event(
            module="SYSTEM",
            action=f"{request.method} {path}",
            speaker=request.client.host if request.client else "unknown",
            status="ERROR",
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        raise exc


# Configuração de CORS para requisições do n8n / frontend / webhooks
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# Monta arquivos estáticos do frontend web (raiz e sub-caminho /mnemosine)
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.mount("/mnemosine/static", StaticFiles(directory=STATIC_DIR), name="mnemosine_static")

# Inclusão dos roteadores de microsserviços na raiz (protegidos por require_auth)
_protected = [Depends(require_auth)]
app.include_router(web_router)
app.include_router(transcriber_router, dependencies=_protected)
app.include_router(dictionary_router, dependencies=_protected)
app.include_router(memory_router, dependencies=_protected)
app.include_router(contacts_router, dependencies=_protected)
app.include_router(audit_router, dependencies=_protected)
app.include_router(audit_router, prefix="/api/audit", include_in_schema=False, dependencies=_protected)
app.include_router(whatsapp_router, dependencies=_protected)

# Inclusão dos roteadores sob o sub-caminho /mnemosine (protegidos por require_auth)
app.include_router(transcriber_router, prefix="/mnemosine", include_in_schema=False, dependencies=_protected)
app.include_router(dictionary_router, prefix="/mnemosine", include_in_schema=False, dependencies=_protected)
app.include_router(memory_router, prefix="/mnemosine", include_in_schema=False, dependencies=_protected)
app.include_router(contacts_router, prefix="/mnemosine", include_in_schema=False, dependencies=_protected)
app.include_router(audit_router, prefix="/mnemosine", include_in_schema=False, dependencies=_protected)
app.include_router(whatsapp_router, prefix="/mnemosine", include_in_schema=False, dependencies=_protected)




@app.get(
    "/health",
    status_code=status.HTTP_200_OK,
    tags=["Health"],
    summary="Verificação de integridade da API",
)
async def health_check():
    """Retorna o status de saúde da aplicação e configurações ativas."""
    return {
        "status": "healthy",
        "version": settings.API_VERSION,
        "environment": settings.ENVIRONMENT,
        "ai_provider": settings.AI_PROVIDER,
        "whisper_model": settings.WHISPER_MODEL,
        "whisper_device": settings.WHISPER_DEVICE,
    }


@app.get(
    "/health/tokens",
    status_code=status.HTTP_200_OK,
    tags=["Health"],
    summary="Auditoria de tokens de API e conectividade upstream",
)
@app.get(
    "/api/v1/health/tokens",
    status_code=status.HTTP_200_OK,
    tags=["Health"],
    include_in_schema=False,
)
async def health_tokens(_auth=Depends(require_auth)):
    """Valida formato, presença, mascaramento e conectividade ativa das credenciais de API."""
    from src.audit.router import check_tokens_health
    return await check_tokens_health()



@app.get(
    "/mnemosine/whatsapp-qr",
    response_class=Response,
    tags=["WhatsApp"],
    include_in_schema=False,
)
@app.get(
    "/whatsapp-qr",
    response_class=Response,
    tags=["WhatsApp"],
    summary="Exibe QR Code do WhatsApp para pareamento com celular",
)
async def whatsapp_qr_page(request: Request):
    """Gera página HTML com o QR Code ao vivo da Evolution API (ou login integrado se não autenticado)."""
    import urllib.request
    import json
    from fastapi.responses import HTMLResponse
    from src.web.router import verify_auth_token

    is_authed = not settings.DASHBOARD_AUTH_ENABLED
    if not is_authed:
        forwarded_for = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip")
        client_ip = request.client.host if request.client else ""
        if not forwarded_for and (client_ip in ("127.0.0.1", "::1", "localhost") or client_ip.startswith(("172.", "10.", "192.168."))):
            is_authed = True
        else:
            token_candidate = (
                request.headers.get("x-dashboard-token")
                or request.cookies.get("whisperzap_session")
                or request.query_params.get("token")
            )
            if token_candidate and verify_auth_token(token_candidate):
                is_authed = True

    if not is_authed:
        login_html = """<!DOCTYPE html>
<html lang="pt-br">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Mnemosine — Autenticação QR Code</title>
    <style>
        body { margin:0; background:linear-gradient(135deg,#0f172a,#1e293b); color:#f8fafc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; display:flex; align-items:center; justify-content:center; min-height:100vh; }
        .card { background:#1e293b; border:1px solid #334155; padding:36px; border-radius:20px; width:100%; max-width:380px; box-shadow:0 25px 50px -12px rgba(0,0,0,0.5); text-align:center; }
        h1 { font-size:22px; margin:0 0 8px; color:#38bdf8; }
        p { font-size:14px; color:#94a3b8; margin:0 0 20px; }
        input { width:100%; box-sizing:border-box; padding:12px 14px; border-radius:10px; border:1px solid #475569; background:#0f172a; color:#f8fafc; font-size:15px; margin-bottom:12px; }
        button { width:100%; padding:12px; border-radius:10px; border:none; font-size:15px; font-weight:600; cursor:pointer; margin-bottom:10px; }
        .btn-primary { background:#0284c7; color:white; }
        .btn-fido { background:#334155; color:#e2e8f0; border:1px solid #475569; }
        .err { color:#f87171; font-size:13px; min-height:18px; margin-top:6px; }
    </style>
</head>
<body>
    <div class="card">
        <h1>🔐 Mnemosine — QR WhatsApp</h1>
        <p>Autentique-se para visualizar e escanear o QR Code.</p>
        <input id="pw" type="password" placeholder="Senha do painel" autofocus />
        <button class="btn-primary" onclick="doLogin()">Entrar com Senha</button>
        <button class="btn-fido" onclick="doFido()">🔑 Entrar com Chave FIDO2</button>
        <div id="err" class="err"></div>
    </div>
    <script>
        async function doLogin() {
            const err = document.getElementById('err');
            err.textContent = '';
            const pw = document.getElementById('pw').value;
            try {
                const r = await fetch('/mnemosine/api/auth/login', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({password: pw})
                });
                const d = await r.json();
                if (!r.ok) { err.textContent = d.detail || 'Senha incorreta.'; return; }
                window.location.href = '/mnemosine/whatsapp-qr?token=' + encodeURIComponent(d.token);
            } catch (e) { err.textContent = 'Erro de conexão: ' + e; }
        }
        function b64urlToBuf(s) {
            s = s.replace(/-/g, '+').replace(/_/g, '/');
            while (s.length % 4) s += '=';
            const bin = atob(s);
            const buf = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
            return buf.buffer;
        }
        function bufToB64url(buf) {
            const bytes = new Uint8Array(buf);
            let bin = '';
            for (const b of bytes) bin += String.fromCharCode(b);
            return btoa(bin).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
        }
        async function doFido() {
            const err = document.getElementById('err');
            err.textContent = '';
            try {
                const optRes = await fetch('/mnemosine/api/auth/fido2/login/options', {method: 'POST'});
                const opts = await optRes.json();
                if (!optRes.ok) { err.textContent = opts.detail || 'Erro FIDO2.'; return; }
                opts.challenge = b64urlToBuf(opts.challenge);
                if (opts.allowCredentials) {
                    opts.allowCredentials = opts.allowCredentials.map(c => ({...c, id: b64urlToBuf(c.id)}));
                }
                const cred = await navigator.credentials.get({publicKey: opts});
                const payload = {
                    id: cred.id,
                    rawId: bufToB64url(cred.rawId),
                    type: cred.type,
                    response: {
                        authenticatorData: bufToB64url(cred.response.authenticatorData),
                        clientDataJSON: bufToB64url(cred.response.clientDataJSON),
                        signature: bufToB64url(cred.response.signature),
                        userHandle: cred.response.userHandle ? bufToB64url(cred.response.userHandle) : null
                    }
                };
                const verRes = await fetch('/mnemosine/api/auth/fido2/login/verify', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({credential_json: JSON.stringify(payload)})
                });
                const ver = await verRes.json();
                if (!verRes.ok) { err.textContent = ver.detail || 'Falha FIDO2.'; return; }
                window.location.href = '/mnemosine/whatsapp-qr?token=' + encodeURIComponent(ver.token);
            } catch (e) { err.textContent = 'Erro FIDO2: ' + e; }
        }
        document.getElementById('pw').addEventListener('keydown', e => { if (e.key === 'Enter') doLogin(); });
    </script>
</body>
</html>"""
        return HTMLResponse(content=login_html, status_code=401)

    token = settings.WHATSAPP_API_TOKEN or "seu_token_whatsapp_aqui"
    req = urllib.request.Request(
        "http://hermes-evolution-api:8080/instance/connect/hermes",
        headers={"apikey": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode())
            b64 = data.get("base64", "")
            if b64:
                img_tag = f'<img src="{b64}" style="border: 8px solid white; border-radius: 12px; width: 320px; height: 320px; box-shadow: 0 10px 30px rgba(0,0,0,0.5);" />'
            else:
                img_tag = '<p style="color:#4ade80;font-size:18px;font-weight:bold;">✅ WhatsApp já conectado com sucesso!</p>'
    except Exception as e:
        img_tag = f'<p style="color:#f87171;">⚠️ Não foi possível carregar o QR Code: {e}</p>'

    html = f"""<!DOCTYPE html>
<html lang="pt-br">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Hermes — Conectar WhatsApp</title>
    <style>
        body {{
            margin: 0;
            padding: 0;
            background: linear-gradient(135deg, #0f172a, #1e293b);
            color: #f8fafc;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            display: flex;
            align-items: center;
            justify-content: center;
            min-height: 100vh;
        }}
        .card {{
            background: #1e293b;
            border: 1px solid #334155;
            padding: 40px;
            border-radius: 20px;
            text-align: center;
            max-width: 440px;
            box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.5);
        }}
        h1 {{ font-size: 24px; margin-bottom: 8px; color: #38bdf8; }}
        p {{ font-size: 15px; color: #94a3b8; line-height: 1.5; margin-bottom: 24px; }}
        .step {{ background: #0f172a; padding: 12px 16px; border-radius: 8px; font-size: 13px; color: #cbd5e1; margin-bottom: 20px; text-align: left; }}
        .actions {{ display: flex; flex-direction: column; gap: 10px; margin-top: 20px; }}
        .btn {{ padding: 11px 16px; border-radius: 10px; border: 1px solid #334155; font-size: 14px; font-weight: 600; cursor: pointer; }}
        .btn-refresh {{ background: #0284c7; border-color: #0284c7; color: #fff; }}
        .btn-logout {{ background: transparent; border-color: #ef4444; color: #fca5a5; }}
        .btn-logout:hover {{ background: rgba(239, 68, 68, 0.15); }}
        .btn:disabled {{ opacity: 0.6; cursor: wait; }}
        .footer {{ font-size: 12px; color: #64748b; margin-top: 20px; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>📱 Parear WhatsApp com o Hermes</h1>
        <div class="step">
            1. Abra o WhatsApp no celular<br>
            2. Toque em <b>Menu / Configurações</b> ➔ <b>Aparelhos Conectados</b><br>
            3. Toque em <b>Conectar Aparelho</b> e aponte a câmera
        </div>
        {img_tag}
        <div class="actions">
            <button class="btn btn-refresh" onclick="window.location.reload()">↻ Atualizar QR Code</button>
            <button class="btn btn-logout" id="btn-logout-wa" onclick="logoutAndRefresh()">🔄 Desconectar e Gerar Novo QR Code</button>
        </div>
        <div id="wa-msg" style="margin-top:12px;font-size:13px;color:#cbd5e1;"></div>
        <div class="footer">Instância: hermes | Evolution API v2</div>
    </div>
    <script>
        async function logoutAndRefresh() {{
            if (!confirm('Desconectar a sessão atual do WhatsApp para gerar um novo QR Code? Seus contatos e configurações NÃO serão apagados.')) return;
            const btn = document.getElementById('btn-logout-wa');
            const msg = document.getElementById('wa-msg');
            btn.disabled = true;
            msg.textContent = 'Desconectando sessão atual...';
            const base = window.location.pathname.startsWith('/mnemosine') ? '/mnemosine' : '';
            try {{
                const res = await fetch(base + '/api/v1/whatsapp/logout', {{ method: 'POST' }});
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
                msg.textContent = '✅ Sessão encerrada! Gerando novo QR Code...';
                setTimeout(() => window.location.reload(), 2000);
            }} catch (err) {{
                msg.style.color = '#f87171';
                msg.textContent = '❌ Erro ao desconectar: ' + err.message;
                btn.disabled = false;
            }}
        }}
    </script>
</body>
</html>"""
    return HTMLResponse(content=html)
