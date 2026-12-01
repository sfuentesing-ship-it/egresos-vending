"""Renovación automática de la sesión de Parrotfy.

Flujo (login sin contraseña, igual que la web):
  1. POST https://admin.parrotfy.com/identity/api/otp          {email}
  2. Leer el código de 6 dígitos desde el correo (IMAP)
  3. POST https://admin.parrotfy.com/identity/api/otp/verify   {email, otp} -> Bearer JWT
  4. GET  https://admin.parrotfy.com/identity/api/tenants      -> lista de tenants
  5. POST https://admin.parrotfy.com/identity/api/tenants/{id}/redirect_url
  6. Seguir la URL de redirect -> Parrotfy deja la cookie _parrotfy_session

Con esto la plataforma puede renovarse sola cada vez que la sesión expire.
"""
import email
import imaplib
import re
import time
from datetime import datetime, timedelta
from email.header import decode_header
from email.utils import parsedate_to_datetime

import requests

IDENTITY = "https://admin.parrotfy.com/identity/api"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/152.0 Safari/537.36")


class LoginError(Exception):
    pass


def _headers(jwt=None):
    h = {"Accept": "application/json", "Content-Type": "application/json",
         "User-Agent": UA, "Origin": "https://app.parrotfy.com",
         "Referer": "https://app.parrotfy.com/"}
    if jwt:
        h["Authorization"] = f"Bearer {jwt}"
    return h


def solicitar_codigo(email: str) -> datetime:
    r = requests.post(f"{IDENTITY}/otp", json={"email": email},
                      headers=_headers(), timeout=30)
    if r.status_code >= 400:
        raise LoginError(f"No se pudo pedir el código: HTTP {r.status_code} {r.text[:200]}")
    return datetime.now()


def _decode(s):
    if not s:
        return ""
    parts = decode_header(s)
    out = []
    for txt, enc in parts:
        out.append(txt.decode(enc or "utf-8", errors="ignore") if isinstance(txt, bytes) else txt)
    return "".join(out)


def _cuerpo(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() in ("text/plain", "text/html"):
                try:
                    return part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="ignore")
                except Exception:
                    continue
        return ""
    try:
        return msg.get_payload(decode=True).decode(
            msg.get_content_charset() or "utf-8", errors="ignore")
    except Exception:
        return ""


def leer_codigo_imap(host, usuario, password, desde: datetime,
                     puerto=993, timeout=120) -> str:
    """Busca en INBOX el correo de Parrotfy posterior a `desde` y extrae el código."""
    limite = time.time() + timeout
    ultimo_error = None
    vistos = set()
    while time.time() < limite:
        try:
            m = imaplib.IMAP4_SSL(host, puerto)
            try:
                m.login(usuario, password)
                m.select("INBOX")
                # Candidatos: correos de los últimos 2 días
                MESES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                         "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
                f = datetime.now() - timedelta(days=2)
                fecha = f"{f.day:02d}-{MESES[f.month - 1]}-{f.year}"
                typ, data = m.search(None, f'(SINCE "{fecha}")')
                if typ != "OK":
                    raise LoginError("Búsqueda IMAP fallida")
                ids = data[0].split()
                for uid in reversed(ids[-40:]):
                    if uid in vistos:
                        continue
                    typ, msg_data = m.fetch(uid, "(RFC822)")
                    if typ != "OK" or not msg_data or not msg_data[0]:
                        continue
                    msg = email.message_from_bytes(msg_data[0][1])
                    remitente = (_decode(msg.get("From", "")) + " " +
                                 _decode(msg.get("Reply-To", ""))).lower()
                    asunto = _decode(msg.get("Subject", "")).lower()
                    if "parrotfy" not in remitente and "parrotfy" not in asunto:
                        continue
                    try:
                        fecha_msg = parsedate_to_datetime(msg.get("Date"))
                        if fecha_msg.tzinfo is not None:
                            fecha_msg = fecha_msg.astimezone().replace(tzinfo=None)
                    except Exception:
                        fecha_msg = None
                    if fecha_msg and fecha_msg < desde - timedelta(minutes=2):
                        vistos.add(uid)
                        continue
                    cuerpo = _cuerpo(msg)
                    texto = re.sub(r"<[^>]+>", " ", cuerpo)
                    mcod = re.search(r"\b(\d{6})\b", texto)
                    if not mcod:
                        mcod = re.search(r"\b(\d{6})\b", asunto)
                    if mcod:
                        return mcod.group(1)
                    vistos.add(uid)
            finally:
                try:
                    m.logout()
                except Exception:
                    pass
        except Exception as e:
            ultimo_error = e
        time.sleep(4)
    raise LoginError(f"No llegó el código al correo en {timeout}s ({ultimo_error})")


def verificar_codigo(email: str, otp: str) -> str:
    r = requests.post(f"{IDENTITY}/otp/verify", json={"email": email, "otp": otp},
                      headers=_headers(), timeout=30)
    if r.status_code >= 400:
        raise LoginError(f"Código rechazado: HTTP {r.status_code} {r.text[:200]}")
    auth = r.headers.get("Authorization", "")
    jwt = auth.split("Bearer ", 1)[1].strip() if "Bearer " in auth else ""
    if not jwt:
        # Algunas versiones devuelven el token en el cuerpo
        try:
            jwt = r.json().get("token") or r.json().get("jwt") or ""
        except Exception:
            jwt = ""
    if not jwt:
        raise LoginError("El login no devolvió token JWT")
    return jwt


def obtener_redirect(tenant: str, jwt: str) -> str:
    r = requests.get(f"{IDENTITY}/tenants", headers=_headers(jwt), timeout=30)
    if r.status_code >= 400:
        raise LoginError(f"No se pudieron listar los tenants: HTTP {r.status_code}")
    tenants = r.json().get("tenants") or []
    elegido = None
    for t in tenants:
        nombre = str(t.get("subdomain") or t.get("slug") or t.get("name")
                     or t.get("tenant") or "").lower()
        if nombre == tenant.lower():
            elegido = t
            break
    if not elegido and len(tenants) == 1:
        elegido = tenants[0]
    if not elegido:
        raise LoginError(f"Tenant '{tenant}' no encontrado en {tenants}")
    tid = elegido.get("subdomain") or elegido.get("id") or elegido.get("tenant_id")
    r = requests.post(f"{IDENTITY}/tenants/{tid}/redirect_url",
                      headers=_headers(jwt), timeout=30)
    if r.status_code >= 400:
        raise LoginError(f"No se pudo obtener el redirect: HTTP {r.status_code} {r.text[:200]}")
    data = r.json()
    url = data.get("url") or data.get("redirect_url") or data.get("redirectUrl")
    if not url:
        raise LoginError(f"Respuesta de redirect sin URL: {data}")
    return url


def renovar_sesion(email: str, imap_host: str, imap_user: str, imap_password: str,
                   tenant: str = "vendingstore", imap_port: int = 993,
                   timeout_codigo: int = 120):
    """Devuelve (cookie, csrf) listos para ParrotfyClient."""
    desde = solicitar_codigo(email)
    otp = leer_codigo_imap(imap_host, imap_user, imap_password, desde,
                           puerto=imap_port, timeout=timeout_codigo)
    jwt = verificar_codigo(email, otp)
    url = obtener_redirect(tenant, jwt)

    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    r = s.get(url, timeout=60, allow_redirects=True)
    if r.status_code >= 400:
        raise LoginError(f"El redirect falló: HTTP {r.status_code}")

    cookie = "; ".join(f"{c.name}={c.value}" for c in s.cookies)
    if "_parrotfy_session" not in cookie:
        # A veces la cookie queda en el dominio del tenant tras un salto extra
        raise LoginError(f"No se obtuvo _parrotfy_session (cookies: {cookie[:200]})")

    csrf = ""
    m = re.search(r'name="csrf-token"\s+content="([^"]+)"', r.text)
    if m:
        csrf = m.group(1)
    if not csrf:
        csrf = s.cookies.get("XSRF-TOKEN", "") or s.cookies.get("csrf-token", "")
    return cookie, csrf
