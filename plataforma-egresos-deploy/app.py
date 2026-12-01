import gzip
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from collections import defaultdict

from flask import Flask, jsonify, render_template, request, Response

from parrotfy import ParrotfyClient, SessionExpiredError
try:
    from parrotfy_login import renovar_sesion, LoginError
except ImportError:  # opcional: sin este archivo la app funciona solo con la cookie
    renovar_sesion = None
    LoginError = Exception
from stock import build_stock, norm, tokens
from telegram_bot import TelegramBot

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")
CACHE_PATH = os.path.join(os.path.dirname(__file__), "cache.json")
PRODUCTOS_PATH = os.path.join(os.path.dirname(__file__), "productos.json")
CHATS_PATH = os.path.join(os.path.dirname(__file__), "telegram_chats.json")
NAYAX_PATH = os.path.join(os.path.dirname(__file__), "nayax_inventario.json")
UMBRAL_CRITICO = int(os.environ.get("UMBRAL_CRITICO", 20))

app = Flask(__name__)
# _details guarda el detalle de cada egreso (grupo) para siempre: no cambia una vez creado
_details = {}
_cache = {"key": None, "ids": None, "egresos": None, "ts": 0}
_ing = {"key": None, "lines": None, "ts": 0}
_stock = {"lines": None, "ts": 0}
_alertas = {}          # producto -> True si ya se avisó que está crítico
_alertas_init = False  # primera vez: se guarda el estado sin enviar avisos
_nayax = {"data": None}  # inventario Nayax recibido del puente
_fetch_lock = threading.Lock()

try:
    with open(NAYAX_PATH, encoding="utf-8") as f:
        _nayax["data"] = json.load(f)
except Exception:
    pass

try:
    with open(PRODUCTOS_PATH, encoding="utf-8") as f:
        _productos = json.load(f)
except Exception:
    _productos = []

# Cargar caché guardada en disco (para no perder datos al reiniciar)
try:
    with open(CACHE_PATH, encoding="utf-8") as f:
        _saved = json.load(f)
        _details = {int(k): v for k, v in _saved.get("details", {}).items()}
        if not _details and _saved.get("egresos"):
            # formato antiguo de caché
            _details = {int(e["group_id"]): e for e in _saved["egresos"]}
        key = tuple(_saved["key"]) if _saved.get("key") else None
        ids = _saved.get("ids") or list(_details.keys())
        egresos = [_details[i] for i in ids if i in _details]
        if egresos:
            _cache.update(key=key, ids=ids, egresos=egresos, ts=_saved.get("ts", 0))
        ing = _saved.get("ingresos")
        if ing and ing.get("lines"):
            _ing.update(
                key=tuple(ing["key"]) if ing.get("key") else None,
                lines=[_norm_line(l) for l in ing["lines"]],
                ts=ing.get("ts", 0),
            )
        st = _saved.get("stock")
        if st and st.get("lines"):
            _stock.update(lines=st["lines"], ts=st.get("ts", 0))
        if _saved.get("alertas"):
            _alertas.update(_saved["alertas"])
            _alertas_init = True
except Exception:
    pass


def _norm_line(l):
    # Al leer del caché en disco la fecha viene como texto "YYYY-MM-DD"
    f = l.get("fecha")
    if isinstance(f, str):
        try:
            l["fecha"] = datetime.strptime(f, "%Y-%m-%d").date()
        except Exception:
            pass
    return l


def _save_cache():
    try:
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "key": list(_cache["key"]) if _cache["key"] else None,
                "ids": _cache["ids"],
                "ts": _cache["ts"],
                "details": {str(k): v for k, v in _details.items()},
                "ingresos": {
                    "key": list(_ing["key"]) if _ing["key"] else None,
                    "lines": _ing["lines"],
                    "ts": _ing["ts"],
                },
                "stock": {
                    "lines": _stock["lines"],
                    "ts": _stock["ts"],
                },
                "alertas": _alertas,
            }, f, default=str)
        os.replace(tmp, CACHE_PATH)
    except Exception:
        pass


def load_config():
    # En la nube se usan variables de entorno; en local, config.json
    if os.environ.get("PARROTFY_COOKIE") or _sesion_auto["cookie"]:
        return {
            "tenant": os.environ.get("TENANT", "vendingstore"),
            "cookie": _sesion_auto["cookie"] or os.environ.get("PARROTFY_COOKIE", ""),
            "csrf": _sesion_auto["csrf"] or os.environ.get("PARROTFY_CSRF", ""),
        }
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    if _sesion_auto["cookie"]:
        cfg = {**cfg, "cookie": _sesion_auto["cookie"],
               "csrf": _sesion_auto["csrf"] or cfg.get("csrf", "")}
    return cfg


def get_client():
    cfg = load_config()
    return ParrotfyClient(cfg["tenant"], cfg["cookie"], cfg["csrf"]), cfg


# ---------------------------------------------------------------------------
# Renovación automática de la sesión de Parrotfy (login por código al correo)
# ---------------------------------------------------------------------------
SESION_AUTO_PATH = os.path.join(os.path.dirname(__file__), "parrotfy_session_auto.json")
_sesion_auto = {"cookie": "", "csrf": "", "ts": 0}
_sesion_lock = threading.Lock()
_hilo_auto_iniciado = False


def _cargar_sesion_auto():
    try:
        with open(SESION_AUTO_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("cookie") and time.time() - float(d.get("ts", 0)) < 6 * 24 * 3600:
            _sesion_auto.update(cookie=d["cookie"], csrf=d.get("csrf", ""), ts=float(d.get("ts", 0)))
    except Exception:
        pass


def _guardar_sesion_auto(cookie, csrf):
    try:
        tmp = SESION_AUTO_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"cookie": cookie, "csrf": csrf, "ts": time.time()}, f)
        os.replace(tmp, SESION_AUTO_PATH)
    except Exception:
        pass


def _credenciales_imap():
    cfg = {}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        pass
    email = os.environ.get("PARROTFY_EMAIL") or cfg.get("email")
    host = os.environ.get("IMAP_HOST") or cfg.get("imap_host")
    user = os.environ.get("IMAP_USER") or cfg.get("imap_user") or email
    pwd = os.environ.get("IMAP_PASSWORD") or cfg.get("imap_password")
    try:
        port = int(os.environ.get("IMAP_PORT") or cfg.get("imap_port") or 993)
    except ValueError:
        port = 993
    if not (email and host and user and pwd):
        return None
    return {"email": email, "host": host, "user": user, "pwd": pwd, "port": port}


def renovar_sesion_auto(force=False):
    """Pide un código nuevo al correo y renueva la cookie. Devuelve True si pudo."""
    cred = _credenciales_imap()
    if not cred or renovar_sesion is None:
        return False
    with _sesion_lock:
        if not force and time.time() - _sesion_auto["ts"] < 3600:
            return True
        try:
            cfg = {}
            try:
                with open(CONFIG_PATH, encoding="utf-8") as f:
                    cfg = json.load(f)
            except Exception:
                pass
            tenant = os.environ.get("TENANT") or cfg.get("tenant") or "vendingstore"
            cookie, csrf = renovar_sesion(
                cred["email"], cred["host"], cred["user"], cred["pwd"],
                tenant=tenant, imap_port=cred["port"], timeout_codigo=150,
            )
            _sesion_auto.update(cookie=cookie, csrf=csrf or _sesion_auto["csrf"], ts=time.time())
            _guardar_sesion_auto(cookie, _sesion_auto["csrf"])
            app.logger.warning("Sesión de Parrotfy renovada automáticamente")
            return True
        except Exception as e:
            app.logger.warning("No se pudo renovar la sesión de Parrotfy: %s", e)
            return False


def _bucle_auto_renovacion():
    # Revisa cada 6 horas; renueva si la sesión tiene más de 5 días.
    while True:
        try:
            if _credenciales_imap() and time.time() - _sesion_auto["ts"] > 5 * 24 * 3600:
                renovar_sesion_auto(force=True)
        except Exception:
            pass
        time.sleep(6 * 3600)


def _iniciar_auto_renovacion():
    global _hilo_auto_iniciado
    if _hilo_auto_iniciado:
        return
    _hilo_auto_iniciado = True
    _cargar_sesion_auto()
    threading.Thread(target=_bucle_auto_renovacion, daemon=True).start()


def _fetch_con_reintento(fn):
    """Ejecuta una consulta a Parrotfy; si la sesión venció, la renueva y reintenta."""
    client, _ = get_client()
    try:
        return fn(client)
    except SessionExpiredError:
        if not renovar_sesion_auto(force=True):
            raise
        client, _ = get_client()
        return fn(client)



def fetch_egresos(date_from: date, date_to: date, force=False):
    key = (date_from, date_to)
    now = datetime.now().timestamp()
    if not force and _cache["key"] == key and now - _cache["ts"] < 4 * 60 * 60:
        return _cache["egresos"]
    with _fetch_lock:
        # Si otra consulta acaba de actualizar (o se está actualizando), reutilizar
        now = datetime.now().timestamp()
        if _cache["key"] == key and now - _cache["ts"] < 60:
            return _cache["egresos"]
        client, _ = get_client()
        lines = _fetch_con_reintento(lambda c: c.fetch_movement_lines(date_from, date_to))
        client, _ = get_client()
        ids = []
        for ln in lines:
            if ln["group_id"] and ln["group_id"] not in ids:
                ids.append(ln["group_id"])
        # Solo se piden a Parrofy los egresos que aún no están guardados
        missing = [gid for gid in ids if gid not in _details]
        if missing:
            def _fetch(gid):
                try:
                    return gid, client.fetch_group_detail(gid)
                except Exception:
                    return gid, None
            with ThreadPoolExecutor(max_workers=8) as ex:
                for gid, det in ex.map(_fetch, missing):
                    if det:
                        _details[gid] = det
        egresos = [_details[gid] for gid in ids if gid in _details]
        if ids and not egresos:
            raise RuntimeError("No se pudo obtener el detalle de los egresos (límite de consultas de Parrofy).")
        egresos.sort(key=_cronologico, reverse=True)
        _cache.update(key=key, ids=ids, egresos=egresos, ts=now)
        _save_cache()
        return egresos


def _cronologico(e):
    try:
        return (datetime.strptime(e["fecha"], "%d/%m/%Y"), e.get("creado") or "")
    except Exception:
        return (datetime.min, "")


def _crono_line(l):
    return (l["fecha"], l.get("producto") or "")


def fetch_ingresos(date_from: date, date_to: date, force=False):
    key = (date_from, date_to)
    now = datetime.now().timestamp()
    if not force and _ing["key"] == key and now - _ing["ts"] < 4 * 60 * 60:
        return _ing["lines"]
    with _fetch_lock:
        now = datetime.now().timestamp()
        if _ing["key"] == key and now - _ing["ts"] < 60:
            return _ing["lines"]
        client, _ = get_client()
        lines = _fetch_con_reintento(
            lambda c: c.fetch_movement_lines(date_from, date_to, movement_type="entry"))
        lines.sort(key=_crono_line, reverse=True)
        _ing.update(key=key, lines=lines, ts=now)
        _save_cache()
        return lines


def fetch_stock(force=False):
    now = datetime.now().timestamp()
    if not force and _stock["lines"] and now - _stock["ts"] < 4 * 60 * 60:
        return _stock["lines"]
    with _fetch_lock:
        now = datetime.now().timestamp()
        if _stock["lines"] and now - _stock["ts"] < 60:
            return _stock["lines"]
        client, _ = get_client()
        lines = _fetch_con_reintento(lambda c: c.fetch_stock_lines())
        _stock.update(lines=lines, ts=now)
        _save_cache()
        return lines


def parse_d(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


@app.route("/")
def index():
    return render_template("index.html")


@app.before_request
def _auth():
    # El puente de Nayax publica con un token propio: no puede usar Basic auth.
    if request.path == "/api/nayax/inventario":
        esperado = _nayax_token()
        if esperado and request.headers.get("X-Token") == esperado:
            return
    # Protección con usuario/contraseña si se configuran (recomendado en la nube)
    user = os.environ.get("APP_USER")
    pwd = os.environ.get("APP_PASSWORD")
    if not user or not pwd:
        return
    a = request.authorization
    if not a or a.username != user or a.password != pwd:
        return Response("Acceso restringido", 401, {"WWW-Authenticate": 'Basic realm="Egresos"'})


@app.after_request
def no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/resumen")
def api_resumen():
    try:
        hoy = parse_d(request.args.get("hoy", date.today().strftime("%Y-%m-%d")))
    except ValueError:
        hoy = date.today()
    base_desde = min(hoy.replace(day=1), hoy - timedelta(days=30))
    base_hasta = hoy + timedelta(days=1)
    desde, hasta = base_desde, base_hasta
    r_desde = request.args.get("desde")
    r_hasta = request.args.get("hasta")
    if r_desde and r_hasta:
        try:
            desde = min(base_desde, parse_d(r_desde))
            hasta = max(base_hasta, parse_d(r_hasta) + timedelta(days=1))
        except ValueError:
            desde, hasta = base_desde, base_hasta
    # límite de seguridad: máximo 240 días por consulta
    if (hasta - desde).days > 240:
        desde = hasta - timedelta(days=240)
    force = request.args.get("refresh") == "1"
    aviso = None
    try:
        egresos = fetch_egresos(desde, hasta, force=force)
    except SessionExpiredError as e:
        return jsonify({"error": str(e)}), 401
    except Exception as e:
        # Si Parrofy limita o falla, mostrar los últimos datos guardados
        if _cache["egresos"]:
            egresos = _cache["egresos"]
            aviso = "Parrofy no respondió (límite de consultas). Mostrando los últimos datos guardados."
        else:
            msg = "Parrofy limitó las consultas temporalmente (error 429). Espera unos minutos e inténtalo de nuevo." if "429" in str(e) else str(e)
            return jsonify({"error": msg}), 500

    def e_fecha(e):
        try:
            return datetime.strptime(e["fecha"], "%d/%m/%Y").date()
        except Exception:
            return None

    hoy_total = sum(e["total"] for e in egresos if e_fecha(e) == hoy)
    mes_egresos = [e for e in egresos if e_fecha(e) and e_fecha(e).month == hoy.month and e_fecha(e).year == hoy.year]
    mes_total = sum(e["total"] for e in mes_egresos)
    prods_hoy = sum(e["n_productos"] for e in egresos if e_fecha(e) == hoy)
    egresos_hoy = [e for e in egresos if e_fecha(e) == hoy]
    reps_hoy = {e["documento"] for e in egresos_hoy}

    por_reponedor = defaultdict(float)
    for e in mes_egresos:
        por_reponedor[e["documento"]] += e["total"]
    participacion = sorted(
        [{"nombre": k, "total": v} for k, v in por_reponedor.items()],
        key=lambda x: x["total"], reverse=True,
    )

    diario = defaultdict(float)
    for e in egresos:
        f = e_fecha(e)
        if f and f <= hoy:
            diario[f.strftime("%d/%m")] += e["total"]
    daily = [{"fecha": k, "total": diario[k]} for k in sorted(diario, key=lambda x: datetime.strptime(x, "%d/%m"))][-30:]
    avg = (sum(d["total"] for d in daily) / len(daily)) if daily else 0

    return jsonify({
        "hoy": hoy.strftime("%Y-%m-%d"),
        "aviso": aviso,
        "egresado_hoy": hoy_total,
        "mes_actual": mes_total,
        "n_egresos_mes": len(mes_egresos),
        "productos_hoy": prods_hoy,
        "n_egresos_hoy": len(egresos_hoy),
        "n_reponedores_hoy": len(reps_hoy),
        "participacion": participacion,
        "diario": daily,
        "promedio_diario": avg,
        "egresos": [
            {"group_id": e["group_id"], "documento": e["documento"], "fecha": e["fecha"],
             "creado": e["creado"], "total": e["total"], "n_productos": e["n_productos"],
             "unidades": e.get("unidades") or _sum_unidades(e)}
            for e in egresos
        ],
    })


def _sum_unidades(e):
    import re as _re
    total = 0
    for p in e.get("productos", []):
        m = _re.search(r"[\d\.]+", str(p.get("cantidad", "")).replace(",", ""))
        if m:
            total += float(m.group())
    return total


@app.route("/api/ingresos")
def api_ingresos():
    try:
        hoy = parse_d(request.args.get("hoy", date.today().strftime("%Y-%m-%d")))
    except ValueError:
        hoy = date.today()
    base_desde = min(hoy.replace(day=1), hoy - timedelta(days=30))
    base_hasta = hoy + timedelta(days=1)
    desde, hasta = base_desde, base_hasta
    r_desde = request.args.get("desde")
    r_hasta = request.args.get("hasta")
    if r_desde and r_hasta:
        try:
            desde = min(base_desde, parse_d(r_desde))
            hasta = max(base_hasta, parse_d(r_hasta) + timedelta(days=1))
        except ValueError:
            desde, hasta = base_desde, base_hasta
    if (hasta - desde).days > 240:
        desde = hasta - timedelta(days=240)
    force = request.args.get("refresh") == "1"
    aviso = None
    try:
        lines = fetch_ingresos(desde, hasta, force=force)
    except SessionExpiredError as e:
        return jsonify({"error": str(e)}), 401
    except Exception as e:
        if _ing["lines"]:
            lines = _ing["lines"]
            aviso = "Parrofy no respondió (límite de consultas). Mostrando los últimos datos guardados."
        else:
            msg = "Parrofy limitó las consultas temporalmente (error 429). Espera unos minutos e inténtalo de nuevo." if "429" in str(e) else str(e)
            return jsonify({"error": msg}), 500

    hoy_lines = [l for l in lines if l["fecha"] == hoy]
    mes_lines = [l for l in lines if l["fecha"].month == hoy.month and l["fecha"].year == hoy.year]
    hoy_total = sum(l["total"] for l in hoy_lines)
    mes_total = sum(l["total"] for l in mes_lines)
    prods_hoy = sum(l["cantidad"] for l in hoy_lines)
    n_hoy = len({l["group_id"] for l in hoy_lines})
    n_mes = len({l["group_id"] for l in mes_lines})

    diario = defaultdict(float)
    for l in lines:
        if l["fecha"] <= hoy:
            diario[l["fecha"].strftime("%d/%m")] += l["total"]
    daily = [{"fecha": k, "total": diario[k]} for k in sorted(diario, key=lambda x: datetime.strptime(x, "%d/%m"))][-30:]
    avg = (sum(d["total"] for d in daily) / len(daily)) if daily else 0

    return jsonify({
        "hoy": hoy.strftime("%Y-%m-%d"),
        "aviso": aviso,
        "ingresado_hoy": hoy_total,
        "mes_actual": mes_total,
        "n_ingresos_mes": n_mes,
        "productos_hoy": prods_hoy,
        "n_ingresos_hoy": n_hoy,
        "diario": daily,
        "promedio_diario": avg,
        "lineas": [
            {
                "group_id": l["group_id"],
                "fecha": l["fecha"].strftime("%d/%m/%Y"),
                "producto": l["producto"],
                "documento": l["documento"],
                "usuario": l["usuario"],
                "valor_unitario": l["valor_unitario"],
                "cantidad": l["cantidad"],
                "disponible": l["disponible"],
                "saldo": l["saldo"],
                "total": l["total"],
            }
            for l in lines
        ],
    })


@app.route("/api/stock")
def api_stock():
    force = request.args.get("refresh") == "1"
    aviso = None
    try:
        parro = fetch_stock(force=force)
    except SessionExpiredError as e:
        return jsonify({"error": str(e)}), 401
    except Exception as e:
        if _stock["lines"]:
            parro = _stock["lines"]
            aviso = "Parrofy no respondió. Mostrando el último stock guardado."
        else:
            msg = "Parrofy limitó las consultas temporalmente (error 429). Espera unos minutos e inténtalo de nuevo." if "429" in str(e) else str(e)
            return jsonify({"error": msg}), 500

    items, sin_stock, sin_coincidencia = build_stock(_productos, parro)

    criticos = [i for i in items if i["stock"] < UMBRAL_CRITICO]
    unidades = sum(i["stock"] for i in items)

    return jsonify({
        "aviso": aviso,
        "umbral": UMBRAL_CRITICO,
        "actualizado": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "n_con_stock": len(items),
        "n_criticos": len(criticos),
        "n_sin_stock": len(sin_stock),
        "n_sin_coincidencia": len(sin_coincidencia),
        "unidades_totales": unidades,
        "items": items,
        "sin_stock": sin_stock,
        "sin_coincidencia": sin_coincidencia,
    })


@app.route("/api/egreso/<int:gid>")
def api_egreso(gid):
    det = _details.get(gid)
    if not det:
        # Puede ser un ingreso: se pide el detalle a Parrofy y se guarda
        try:
            client, _ = get_client()
            det = client.fetch_group_detail(gid)
            _details[gid] = det
            _save_cache()
        except Exception:
            return jsonify({"error": "Detalle no encontrado"}), 404
    if not det.get("unidades"):
        det["unidades"] = _sum_unidades(det)
    return jsonify(det)


# ---------------- Nayax: inventario y seguimiento de carga ----------------

def _save_nayax():
    try:
        tmp = NAYAX_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_nayax["data"], f, ensure_ascii=False)
        os.replace(tmp, NAYAX_PATH)
    except Exception:
        pass


def _parse_money_plataforma(s):
    """'$1.234' -> 1234.0"""
    s = re.sub(r"[^\d]", "", str(s or ""))
    return float(s) if s else 0.0


TOKEN_PUENTE = "vending-nayax-2026"


def _nayax_token():
    # En la nube load_config() devuelve solo tenant/cookie/csrf, así que el
    # token del puente se lee aparte para que el inventario siempre se acepte.
    if os.environ.get("NAYAX_TOKEN"):
        return os.environ["NAYAX_TOKEN"]
    try:
        tok = load_config().get("nayax_token") or ""
    except Exception:
        tok = ""
    if not tok:
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                tok = (json.load(f) or {}).get("nayax_token") or ""
        except Exception:
            tok = ""
    return tok or TOKEN_PUENTE


@app.route("/api/nayax/inventario", methods=["POST"])
def api_nayax_inventario():
    esperado = _nayax_token()
    if not esperado or request.headers.get("X-Token") != esperado:
        return jsonify({"error": "no autorizado"}), 401
    crudo = request.get_data()
    if request.headers.get("Content-Encoding", "").lower() == "gzip":
        try:
            crudo = gzip.decompress(crudo)
        except Exception:
            return jsonify({"error": "gzip inválido"}), 400
    try:
        data = json.loads(crudo.decode("utf-8")) if crudo else None
    except Exception:
        data = None
    if not data or "productos" not in data:
        return jsonify({"error": "payload inválido"}), 400
    data["recibido"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _nayax["data"] = data
    _save_nayax()
    return jsonify({"ok": True, "productos": len(data.get("productos", [])), "maquinas": len(data.get("maquinas", []))})


_STOP_LIGERO = {"de", "la", "el", "los", "las", "y", "con", "sin", "un", "una", "x",
                "gr", "grs", "g", "ml", "cc", "lts", "l", "kg", "un",
                "variedades", "variedad", "sabores", "sabor"}

MAPEO_PATH = os.path.join(os.path.dirname(__file__), "mapeo_nayax.json")
_mapeo_cache = {"mtime": 0, "data": {}}


def _mapeo():
    """Mapa manual Parrotfy -> Nayax (se recarga si cambia el archivo)."""
    try:
        mtime = os.path.getmtime(MAPEO_PATH)
        if mtime != _mapeo_cache["mtime"]:
            with open(MAPEO_PATH, encoding="utf-8") as f:
                crudo = json.load(f)
            _mapeo_cache["data"] = {norm(k): v for k, v in crudo.items() if not k.startswith("_")}
            _mapeo_cache["mtime"] = mtime
    except Exception:
        pass
    return _mapeo_cache["data"]


def _tok_ligero(s):
    return {t for t in norm(s).split() if t not in _STOP_LIGERO and len(t) > 1}


def _match_nayax(nombre_bodega, productos_ruta):
    """Busca el mejor producto Nayax para un producto de bodega."""
    import difflib
    # Quitar el código de barras entre paréntesis: "(7802220140602)Inkat" -> "Inkat"
    limpio = re.sub(r"\([^)]*\)", " ", str(nombre_bodega))
    en = norm(limpio)
    # 1) Mapa manual (tiene prioridad). El valor puede ser un nombre o una lista de nombres.
    mapa = _mapeo()
    if en in mapa:
        objetivo = mapa[en]
        if objetivo == "!ninguno":
            return None, 0
        objetivos = objetivo if isinstance(objetivo, list) else [objetivo]
        encontrados = []
        for obj in objetivos:
            for p in productos_ruta:
                if norm(p.get("nombre", "")) == norm(obj):
                    encontrados.append(p)
                    break
        if not encontrados:
            return None, 0
        if len(encontrados) == 1:
            return encontrados[0], 1000
        # Varios productos Nayax para un mismo producto de bodega: se suman
        merge = dict(encontrados[0])
        merge["nombre"] = " / ".join(p.get("nombre", "") for p in encontrados)
        for campo in ("on_hand", "par", "missing", "was_missing", "vendidos", "maquinas"):
            merge[campo] = sum((p.get(campo) or 0) for p in encontrados)
        return merge, 1000
    et = _tok_ligero(limpio)
    en_sq = en.replace(" ", "")
    if not et:
        return None, 0
    best, best_score = None, 0
    for p in productos_ruta:
        pn = norm(p.get("nombre", ""))
        pt = _tok_ligero(p.get("nombre", ""))
        pn_sq = pn.replace(" ", "")
        if en and en == pn:
            score = 1000
        elif en_sq and pn_sq:
            corto, largo = (en_sq, pn_sq) if len(en_sq) <= len(pn_sq) else (pn_sq, en_sq)
            if en_sq == pn_sq:
                score = 1000
            elif len(corto) >= 4 and corto in largo and len(corto) / len(largo) >= 0.6:
                score = 750
            elif difflib.SequenceMatcher(None, en_sq, pn_sq).ratio() >= 0.85:
                score = 650
            elif en and pn and (en in pn or pn in en) and min(len(en), len(pn)) >= 4 and min(len(en), len(pn)) / max(len(en), len(pn)) >= 0.6:
                score = 700 + min(len(en), len(pn))
            else:
                inter = et & pt
                if not inter:
                    continue
                jac = len(inter) / len(et | pt)
                score = jac * 300 + len(inter) * 10
        elif en and pn and (en in pn or pn in en) and min(len(en), len(pn)) >= 4 and min(len(en), len(pn)) / max(len(en), len(pn)) >= 0.6:
            score = 700 + min(len(en), len(pn))
        else:
            inter = et & pt
            if not inter:
                continue
            jac = len(inter) / len(et | pt)
            score = jac * 300 + len(inter) * 10
        if score > best_score:
            best, best_score = p, score
    if best_score < 80:
        return None, 0
    return best, best_score


TRABAJADORES_PATH = os.path.join(os.path.dirname(__file__), "trabajadores.json")
_trab_cache = {"mtime": 0, "data": {}}


def _trabajadores():
    try:
        mtime = os.path.getmtime(TRABAJADORES_PATH)
        if mtime != _trab_cache["mtime"]:
            with open(TRABAJADORES_PATH, encoding="utf-8") as f:
                crudo = json.load(f)
            _trab_cache["data"] = {
                "aliases": {norm(k): norm(v) for k, v in (crudo.get("aliases") or {}).items()},
                "global": [norm(x) for x in (crudo.get("global") or [])],
                "rutas_extra": {norm(k): [norm(p) for p in v] for k, v in (crudo.get("rutas_extra") or {}).items()},
                "ignorar": [norm(x) for x in (crudo.get("ignorar") or [])],
            }
            _trab_cache["mtime"] = mtime
    except Exception:
        pass
    return _trab_cache["data"]


_match_cache = {}


def _seguimiento_dia(fecha, trabajador, inv, egresos_all=None, ligero=False):
    """Cálculo del seguimiento de un día (sin jsonify). Devuelve dict o (json, code)."""
    # Egresos del día (si ya viene el rango completo, solo se filtra)
    if egresos_all is not None:
        egresos = [e for e in egresos_all if e.get("fecha") == fecha.strftime("%d/%m/%Y")]
    else:
        try:
            egresos = fetch_egresos(fecha, fecha + timedelta(days=1))
        except SessionExpiredError as e:
            return jsonify({"error": str(e)}), 401
        except Exception as e:
            if _cache["egresos"]:
                egresos = [x for x in _cache["egresos"] if x.get("fecha") == fecha.strftime("%d/%m/%Y")]
            else:
                return jsonify({"error": str(e)}), 500

    wt = norm(trabajador)
    wt0 = wt.split()[0] if wt else ""
    cfg_trab = _trabajadores()
    wt0 = cfg_trab.get("aliases", {}).get(wt0, wt0)
    es_global = wt0 in cfg_trab.get("global", [])
    patrones = cfg_trab.get("rutas_extra", {}).get(wt0, [])

    def del_trabajador(e):
        d = norm(e.get("documento") or "")
        t = d.split()[0] if d.split() else ""
        return bool(t) and cfg_trab.get("aliases", {}).get(t, t) == wt0

    egresos_dia = [e for e in egresos if e.get("fecha") == fecha.strftime("%d/%m/%Y") and del_trabajador(e)] if wt0 else []
    productos_bodega = {}
    for e in egresos_dia:
        for p in e.get("productos", []):
            nombre = (p.get("producto") or "").strip()
            m = re.search(r"[\d\.]+", str(p.get("cantidad", "")).replace(",", ""))
            cant = float(m.group()) if m else 0
            if not nombre:
                continue
            clave = norm(nombre)
            if clave in productos_bodega:
                productos_bodega[clave]["cantidad"] += cant
            else:
                productos_bodega[clave] = {
                    "nombre": nombre,
                    "cantidad": cant,
                    "valor_unitario": _parse_money_plataforma(p.get("valor_unitario")),
                }

    ruta = "ruta " + wt0 if wt0 else ""
    # La posible merma se calcula si el inventario está dentro de los 4 días siguientes
    # al egreso (o hasta 1 día antes, porque a veces el egreso se ingresa al día siguiente).
    actualizado = str(inv.get("actualizado") or inv.get("recibido") or "")
    try:
        fecha_inv = datetime.strptime(actualizado[:10], "%Y-%m-%d").date()
        dias_dif = (fecha_inv - fecha).days
    except Exception:
        dias_dif = 99
    dentro_ventana = -1 <= dias_dif <= 7

    # Seleccionar máquinas del trabajador:
    #  - su ruta principal ("Ruta X") o una jerarquía con su nombre
    #  - patrones extra (ej: UDLA BOLDAL para Mauricio, PRT para Alfredo)
    #  - trabajadores globales: todas las máquinas
    maquinas_ruta = []
    for m in inv.get("maquinas", []):
        nm = norm(m.get("nombre", ""))
        rt = norm(m.get("ruta", ""))
        if es_global or rt == ruta or rt == wt0 or any(p in nm for p in patrones):
            maquinas_ruta.append(m)
    nombres_maq = {m.get("nombre") for m in maquinas_ruta}

    # Productos de esas máquinas (agregados desde el detalle por máquina)
    agg = {}
    detalle_por_prod = {}
    for d_ in inv.get("detalle", []) or []:
        if d_.get("maquina") not in nombres_maq:
            continue
        clave = norm(d_.get("producto", ""))
        detalle_por_prod.setdefault(clave, []).append(d_)
        a = agg.setdefault(clave, {
            "ruta": ruta, "nombre": d_.get("producto"), "on_hand": 0, "par": 0,
            "missing": 0, "was_missing": 0, "maquinas": 0, "vendidos": 0,
        })
        a["on_hand"] += d_.get("on_hand") or 0
        a["par"] += d_.get("par") or 0
        a["missing"] += d_.get("missing") or 0
        a["was_missing"] += d_.get("was_missing") or 0
        a["vendidos"] += d_.get("vendidos") or 0
        a["maquinas"] += 1
    productos_ruta = list(agg.values())
    sin_ruta = not maquinas_ruta and bool(wt0)

    # Ajustes de stock (501) hechos por el propio trabajador en sus máquinas.
    # Se incluyen los de los últimos días (aunque sean posteriores al egreso), porque
    # a veces el egreso se registra un día y la carga se hace otro (ej: fin de semana).
    ajustes_por_prod = {}
    for a in inv.get("ajustes", []) or []:
        try:
            if a.get("maquina") not in nombres_maq:
                continue
            u = norm(a.get("usuario", ""))
            if wt0 and wt0 not in u:
                continue
            clave = norm(a.get("producto", ""))
            ajustes_por_prod.setdefault(clave, []).append(a)
        except Exception:
            continue

    def _ajustes_de(nombre_producto, maquina=None, fecha_ref=None):
        """Rellenado (unidades) y fecha de la última recarga para un producto (y máquina).

        Si se entrega fecha_ref, solo se consideran los 501 de ese día para que
        el desglose diario no cuente la misma carga en varios días del rango.
        """
        clave = norm(nombre_producto)
        lista = ajustes_por_prod.get(clave)
        if lista is None:
            # intento por tokens (nombres ligeramente distintos)
            lista = []
            tt = _tok_ligero(nombre_producto)
            for k, v in ajustes_por_prod.items():
                if tt & _tok_ligero(k):
                    lista.extend(v)
        if maquina:
            lista = [a for a in lista if a.get("maquina") == maquina]
        if fecha_ref is not None:
            f_iso = fecha_ref.strftime("%Y-%m-%d")
            lista = [a for a in lista if str(a.get("fecha") or "")[:10] == f_iso]
        if not lista:
            return 0, None
        total = sum(a.get("cantidad") or 0 for a in lista)
        fecha = max((a.get("fecha") or "") for a in lista) or None
        return total, fecha

    # Ventas por producto (contexto: para no confundir ventas con merma)
    ventas_mes_idx = {norm(k): v for k, v in (inv.get("ventas_mes") or {}).items()}
    ventas_hoy_idx = {norm(k): v for k, v in (inv.get("ventas_hoy") or {}).items()}

    def _ventas(nombre):
        clave = norm(nombre)
        return ventas_mes_idx.get(clave, 0), ventas_hoy_idx.get(clave, 0)

    # Cargas (501) de este trabajador en máquinas FUERA de su ruta
    # (se cruzan con el inventario para saber espiral y última visita; se excluyen las de café)
    ajustes_ajenos = []
    if not ligero:
        espiral_maq_prod = {}
        for d_ in inv.get("detalle", []) or []:
            espiral_maq_prod[(d_.get("maquina"), norm(d_.get("producto", "")))] = d_.get("espiral")
        visita_maq = {m.get("nombre"): m.get("ultima_visita") for m in inv.get("maquinas", [])}
        for a in inv.get("ajustes", []) or []:
            try:
                maq = a.get("maquina") or ""
                if maq in nombres_maq:
                    continue
                # Solo máquinas de snack (fuera las de café)
                if "cafe" in norm(maq):
                    continue
                # Solo las cargas hechas por ESTE trabajador (se compara el primer nombre)
                u = norm(a.get("usuario", ""))
                u0 = u.split()[0] if u.split() else ""
                if not wt0 or cfg_trab.get("aliases", {}).get(u0, u0) != wt0:
                    continue
                prod = a.get("producto")
                ajustes_ajenos.append({
                    "maquina": maq,
                    "producto": prod,
                    "cantidad": a.get("cantidad"),
                    "fecha": a.get("fecha"),
                    "usuario": a.get("usuario"),
                    "espiral": espiral_maq_prod.get((maq, norm(prod or ""))),
                    "ultima_visita": visita_maq.get(maq),
                })
            except Exception:
                continue
        ajustes_ajenos.sort(key=lambda x: x.get("fecha") or "", reverse=True)

    filas = []
    n_ok, n_no = 0, 0
    valor_en_maquinas_total = 0
    valor_faltante_total = 0
    valor_merma_total = 0
    merma_unidades_total = 0
    n_merma_exacta = 0
    n_merma_estimada = 0
    match_stamp = str(inv.get("actualizado") or inv.get("recibido") or "")
    for clave, pb in sorted(productos_bodega.items(), key=lambda x: norm(x[1]["nombre"])):
        ck = (match_stamp, wt0, norm(pb["nombre"]))
        if ck in _match_cache:
            match, score = _match_cache[ck]
        else:
            match, score = _match_nayax(pb["nombre"], productos_ruta)
            if len(_match_cache) > 20000:
                _match_cache.clear()
            _match_cache[ck] = (match, score)
        fila = {
            "bodega": pb["nombre"],
            "cantidad": pb["cantidad"],
            "nayax": match.get("nombre") if match else None,
            "on_hand": match.get("on_hand") if match else None,
            "par": match.get("par") if match else None,
            "faltante": match.get("missing") if match else None,
            "maquinas": match.get("maquinas") if match else None,
            "vendidos": match.get("vendidos") if match else None,
            "confianza": "alta" if score >= 700 else ("media" if score >= 150 else ("baja" if score else "ninguna")),
            "valor_unitario": pb.get("valor_unitario", 0),
        }
        # Estimación mixta de posible merma:
        #  - relleno observado = cuánto bajó el faltante desde la última visita
        #  - si las máquinas quedaron llenas (faltante 0) => llegó todo
        #  - si no, lo que no se explica por el relleno es posible merma (puede incluir ventas)
        if match:
            faltante = match.get("missing") or 0
            was = match.get("was_missing") or 0
            fila["relleno"] = max(0, was - faltante)
            # Desglose por máquina de la ruta (con número de espiral, rellenado 501 y fecha)
            if ligero:
                relleno501, fecha501 = _ajustes_de(match.get("nombre", ""), None, fecha)
                fila["maquinas_detalle"] = []
                fila["rellenado"] = relleno501 or 0
                fila["ultima_recarga"] = fecha501
            else:
                det = []
                for d_ in detalle_por_prod.get(norm(match.get("nombre", "")), []):
                    dfalt = d_.get("missing") or 0
                    dwas = d_.get("was_missing") or 0
                    relleno501, fecha501 = _ajustes_de(
                        d_.get("producto") or match.get("nombre", ""), d_.get("maquina"), fecha)
                    det.append({
                        "maquina": d_.get("maquina"),
                        "espiral": d_.get("espiral"),
                        "on_hand": d_.get("on_hand"),
                        "par": d_.get("par"),
                        "faltante": dfalt,
                        "relleno": relleno501 or max(0, dwas - dfalt),
                        "ultima_recarga": fecha501,
                    })
                det.sort(key=lambda x: (x["maquina"] or "", -(x["faltante"] or 0)))
                fila["maquinas_detalle"] = det
                fila["rellenado"] = sum(x["relleno"] or 0 for x in det)
                fila["ultima_recarga"] = max((x["ultima_recarga"] or "" for x in det), default="") or None
            # Ventas del producto (contexto)
            vm, vh = _ventas(match.get("nombre", ""))
            fila["ventas_mes"] = vm
            fila["ventas_hoy"] = vh
            # POSIBLE MERMA / DINERO EN EL FURGÓN:
            #  - si hay registros de carga (501): merma = sacado - puesto (válido para cualquier día del mes)
            #  - si no hay 501: se estima con el faltante actual (solo dentro de la ventana del inventario)
            if (fila["rellenado"] or 0) > 0:
                fila["posible_merma"] = max(0, pb["cantidad"] - fila["rellenado"])
                fila["merma_por_501"] = True
            elif dentro_ventana:
                fila["posible_merma"] = min(pb["cantidad"], faltante) if faltante > 0 else 0
                fila["merma_por_501"] = False
            else:
                fila["posible_merma"] = None
                fila["merma_por_501"] = False
            # Valores en dinero
            fila["valor_sacado"] = pb["cantidad"] * pb.get("valor_unitario", 0)
            fila["valor_en_maquinas"] = (match.get("on_hand") or 0) * pb.get("valor_unitario", 0)
        else:
            fila["relleno"] = None
            fila["posible_merma"] = None
            fila["merma_por_501"] = False
            fila["valor_sacado"] = pb["cantidad"] * pb.get("valor_unitario", 0)
            fila["valor_en_maquinas"] = None
            fila["maquinas_detalle"] = []
            fila["rellenado"] = None
            fila["ultima_recarga"] = None
            fila["ventas_mes"] = None
            fila["ventas_hoy"] = None
        if not match:
            fila["estado"] = "no_maquina"
            n_no += 1
        elif (match.get("on_hand") or 0) > 0:
            fila["estado"] = "en_maquinas"
            n_ok += 1
        elif (match.get("vendidos") or 0) > 0:
            fila["estado"] = "vendido"
            n_ok += 1
        else:
            fila["estado"] = "sin_stock"
            n_no += 1
        if fila.get("valor_en_maquinas"):
            valor_en_maquinas_total += fila["valor_en_maquinas"]
        if fila.get("faltante"):
            valor_faltante_total += (fila["faltante"] or 0) * pb.get("valor_unitario", 0)
        if fila.get("posible_merma"):
            valor_merma_total += (fila["posible_merma"] or 0) * pb.get("valor_unitario", 0)
            merma_unidades_total += fila["posible_merma"] or 0
            if fila.get("merma_por_501"):
                n_merma_exacta += 1
            else:
                n_merma_estimada += 1
        filas.append(fila)

    return {
        "fecha": fecha.strftime("%Y-%m-%d"),
        "trabajador": trabajador,
        "ruta": ruta.title() if ruta else "",
        "sin_ruta": sin_ruta,
        "dentro_ventana": dentro_ventana,
        "dias_dif": dias_dif,
        "valor_egreso": sum(e["total"] for e in egresos_dia),
        "valor_en_maquinas": valor_en_maquinas_total,
        "valor_faltante": valor_faltante_total,
        "valor_merma": valor_merma_total,
        "merma_unidades": merma_unidades_total,
        "n_merma_exacta": n_merma_exacta,
        "n_merma_estimada": n_merma_estimada,
        "inventario_actualizado": inv.get("actualizado") or inv.get("recibido"),
        "egresos": [
            {"documento": e["documento"], "total": e["total"], "n_productos": e["n_productos"]}
            for e in egresos_dia
        ],
        "maquinas": [
            {"nombre": m.get("nombre"), "operador": m.get("operador"), "ultima_visita": m.get("ultima_visita")}
            for m in maquinas_ruta
        ],
        "filas": filas,
        "ajustes_ajenos": [
            {"maquina": a.get("maquina"), "producto": a.get("producto"), "cantidad": a.get("cantidad"),
             "fecha": a.get("fecha"), "usuario": a.get("usuario"), "espiral": a.get("espiral"),
             "ultima_visita": a.get("ultima_visita")}
            for a in ajustes_ajenos[:200]
        ],
        "resumen": {"productos": len(filas), "ok": n_ok, "no_encontrados": n_no},
    }


@app.route("/api/estado")
def api_estado():
    """Diagnóstico sin exponer secretos: qué está configurado y qué tan frescos son los datos."""
    inv = _nayax["data"] or {}
    try:
        cfg = load_config()
        cookie = cfg.get("cookie", "") or ""
        csrf = cfg.get("csrf", "") or ""
    except Exception:
        cookie, csrf = "", ""
    return jsonify({
        "cookie_configurada": bool(cookie),
        "cookie_largo": len(cookie),
        "cookie_empieza": cookie[:28],
        "csrf_configurado": bool(csrf),
        "nayax_token_configurado": bool(_nayax_token()),
        "auto_renovacion": bool(_credenciales_imap()),
        "inventario_actualizado": inv.get("actualizado") or inv.get("recibido"),
        "inventario_maquinas": len(inv.get("maquinas") or []),
    })


@app.route("/api/seguimiento")
def api_seguimiento():
    try:
        fecha = parse_d(request.args.get("fecha", date.today().strftime("%Y-%m-%d")))
    except ValueError:
        fecha = date.today()
    trabajador = (request.args.get("trabajador") or "").strip()
    inv = _nayax["data"]
    if not inv:
        return jsonify({"error": "Aún no se ha recibido el inventario de Nayax. El puente debe estar corriendo en tu PC."}), 400
    res = _seguimiento_dia(fecha, trabajador, inv)
    if isinstance(res, tuple):
        return res
    return jsonify(res)


_mes_cache = {}


@app.route("/api/seguimiento/mes")
def api_seguimiento_mes():
    """Resumen por trabajador: egresos, merma $ y % de merma.

    Parámetros:
      - fecha: día de referencia (si no se envían desde/hasta, se usa su mes)
      - desde / hasta: rango personalizado (máx. 92 días)
    """
    try:
        fecha = parse_d(request.args.get("fecha", date.today().strftime("%Y-%m-%d")))
    except ValueError:
        fecha = date.today()
    trabajador = (request.args.get("trabajador") or "").strip()
    inv = _nayax["data"]
    if not inv:
        return jsonify({"error": "Aún no se ha recibido el inventario de Nayax."}), 400
    if not trabajador:
        return jsonify({"error": "Falta el trabajador"}), 400

    r_desde = request.args.get("desde")
    r_hasta = request.args.get("hasta")
    if r_desde and r_hasta:
        try:
            primer_dia = parse_d(r_desde)
            ultimo_dia = min(parse_d(r_hasta), date.today())
        except ValueError:
            return jsonify({"error": "Rango de fechas inválido"}), 400
    else:
        primer_dia = fecha.replace(day=1)
        # El resumen es del MES completo (hasta hoy si es el mes en curso)
        if fecha.month == 12:
            fin_mes = date(fecha.year, 12, 31)
        else:
            fin_mes = date(fecha.year, fecha.month + 1, 1) - timedelta(days=1)
        ultimo_dia = min(fin_mes, date.today())

    if ultimo_dia < primer_dia:
        return jsonify({"error": "La fecha 'hasta' es anterior a 'desde'"}), 400
    # Límite de seguridad: 92 días por consulta
    if (ultimo_dia - primer_dia).days > 92:
        primer_dia = ultimo_dia - timedelta(days=92)

    clave = (primer_dia, ultimo_dia, norm(trabajador),
             str(inv.get("actualizado") or inv.get("recibido") or ""))
    ahora = time.time()
    if clave in _mes_cache and ahora - _mes_cache[clave]["ts"] < 3600:
        return jsonify(_mes_cache[clave]["data"])

    dias = []
    total_egreso = 0.0
    total_merma = 0.0
    total_faltante = 0.0
    total_unidades = 0.0
    total_egresos_n = 0
    # Traer todo el rango de egresos de una sola vez (mucho más rápido que día por día)
    force = request.args.get("refresh") == "1"
    try:
        egresos_rango = fetch_egresos(primer_dia, ultimo_dia + timedelta(days=1), force=force)
    except SessionExpiredError as e:
        return jsonify({"error": str(e)}), 401
    except Exception:
        egresos_rango = None
    d = primer_dia
    while d <= ultimo_dia:
        try:
            r = _seguimiento_dia(d, trabajador, inv, egresos_all=egresos_rango, ligero=False)
        except Exception:
            r = None
        if isinstance(r, dict) and (r.get("egresos") or []):
            ve = r.get("valor_egreso") or 0
            vm = r.get("valor_merma") or 0
            vf = r.get("valor_faltante") or 0
            vu = r.get("merma_unidades") or 0
            total_egreso += ve
            total_merma += vm
            total_faltante += vf
            total_unidades += vu
            total_egresos_n += len(r.get("egresos") or [])
            dias.append({
                "fecha": d.strftime("%Y-%m-%d"),
                "valor_egreso": ve,
                "valor_merma": vm,
                "merma_unidades": vu,
                "valor_faltante": vf,
                "n_egresos": len(r.get("egresos") or []),
                "n_productos": len(r.get("filas") or []),
                "dentro_ventana": r.get("dentro_ventana"),
            })
        d += timedelta(days=1)

    pct = (total_merma / total_egreso * 100) if total_egreso else 0
    data = {
        "mes": fecha.strftime("%Y-%m"),
        "desde": primer_dia.strftime("%Y-%m-%d"),
        "hasta": ultimo_dia.strftime("%Y-%m-%d"),
        "trabajador": trabajador,
        "valor_egreso": total_egreso,
        "valor_merma": total_merma,
        "merma_unidades": total_unidades,
        "valor_faltante": total_faltante,
        "n_egresos": total_egresos_n,
        "n_dias": len(dias),
        "pct_merma": round(pct, 1),
        "dias": dias,
        "inventario_actualizado": inv.get("actualizado") or inv.get("recibido"),
    }
    _mes_cache[clave] = {"ts": ahora, "data": data}
    return jsonify(data)


@app.route("/api/seguimiento/opciones")
def api_seguimiento_opciones():
    """Trabajadores (desde egresos) y rutas (desde inventario Nayax)."""
    inv = _nayax["data"] or {}
    rutas = sorted({str(p.get("ruta") or "").strip() for p in inv.get("productos", []) if p.get("ruta")})
    trabajadores = []
    try:
        hoy = date.today()
        egresos = fetch_egresos(hoy - timedelta(days=7), hoy + timedelta(days=1))
        vistos = {}
        for e in egresos:
            d = norm(e.get("documento") or "")
            if not d:
                continue
            primera = d.split()[0]
            if primera and primera not in vistos:
                # Nombre corto del trabajador (primera palabra, como en la ruta Nayax)
                vistos[primera] = primera.upper()
        trabajadores = sorted(vistos.values(), key=lambda s: norm(s))
    except Exception:
        pass
    return jsonify({
        "trabajadores": trabajadores,
        "rutas": rutas,
        "inventario_actualizado": (inv.get("actualizado") or inv.get("recibido")) if inv else None,
    })


def _fmt_money(n):
    return "$" + f"{int(round(n)):,}".replace(",", ".")


def _fmt_num(n):
    return f"{int(round(n)):,}".replace(",", ".")


def _get_telegram_token():
    if os.environ.get("TELEGRAM_TOKEN"):
        return os.environ["TELEGRAM_TOKEN"]
    try:
        return load_config().get("telegram_token") or ""
    except Exception:
        return ""


def check_alerts():
    """Revisa el stock, avisa cuando algo entra en estado crítico y manda resumen diario."""
    global _alertas_init
    lines = fetch_stock(force=True)
    items, _, _ = build_stock(_productos, lines)
    nuevos = []
    for i in items:
        if i["stock"] is None or not i["parrotfy"]:
            continue
        nombre = i["parrotfy"]
        st = i["stock"]
        if st <= UMBRAL_CRITICO and not _alertas.get(nombre):
            if _alertas_init:
                nuevos.append((i["nombre"], st))
            _alertas[nombre] = True
        elif st > UMBRAL_CRITICO and _alertas.get(nombre):
            _alertas[nombre] = False
    if not _alertas_init:
        _alertas_init = True

    if _telegram:
        if nuevos:
            lineas = "\n".join(f"• <b>{n}</b>: {int(s)} unidades" for n, s in nuevos[:30])
            _telegram.notify_all(
                f"⚠️ <b>Stock crítico</b> ({UMBRAL_CRITICO} unidades o menos)\n{lineas}\n\nEscribe /criticos para ver todo."
            )
        # Resumen diario (a partir de las 9:00, una vez al día)
        hoy_str = date.today().strftime("%Y-%m-%d")
        if _alertas.get("_resumen_dia") != hoy_str and datetime.now().hour >= 9:
            _alertas["_resumen_dia"] = hoy_str
            criticos = sorted(
                [i for i in items if i["stock"] is not None and i["stock"] <= UMBRAL_CRITICO],
                key=lambda x: x["stock"],
            )
            if criticos:
                lineas = "\n".join(f"• {i['nombre']}: {_fmt_num(i['stock'])}" for i in criticos[:20])
                _telegram.notify_all(
                    f"☀️ <b>Resumen de stock</b>\n{len(criticos)} productos en estado crítico ({UMBRAL_CRITICO} o menos):\n{lineas}"
                )
    _save_cache()


def _cmd_stock(arg):
    lines = fetch_stock(force=not _stock["lines"])
    if arg:
        q = norm(arg)
        matches = [l for l in lines if q in norm(l["nombre"])]
        if not matches:
            return f"No encontré productos con «{arg}»."
        matches.sort(key=lambda l: (0 if l["stock"] > 0 else 1, norm(l["nombre"])))
        out = []
        for l in matches[:40]:
            st = l["stock"]
            emoji = "🔴" if st == 0 else ("🟠" if st < UMBRAL_CRITICO else "🟢")
            out.append(f"{emoji} {l['nombre']}: <b>{_fmt_num(st)}</b> unidades")
        if len(matches) > 40:
            out.append(f"…y {len(matches) - 40} más")
        return "\n".join(out)
    items, _, _ = build_stock(_productos, lines)
    con_stock = [i for i in items if i["stock"] and i["stock"] > 0]
    criticos = [i for i in items if i["stock"] is not None and i["stock"] < UMBRAL_CRITICO]
    total_u = sum(i["stock"] for i in items if i["stock"])
    return (f"📦 <b>Stock Bodega Vending</b>\n"
            f"Productos con stock: <b>{len(con_stock)}</b>\n"
            f"Críticos (menos de {UMBRAL_CRITICO}): <b>{len(criticos)}</b>\n"
            f"Unidades totales: <b>{_fmt_num(total_u)}</b>\n\n"
            f"Para buscar uno: /stock coca\n"
            f"Lista de críticos: /criticos")


def _cmd_criticos():
    lines = fetch_stock(force=not _stock["lines"])
    items, _, _ = build_stock(_productos, lines)
    criticos = sorted([i for i in items if i["stock"] is not None and i["stock"] < UMBRAL_CRITICO], key=lambda x: x["stock"])
    if not criticos:
        return "✅ No hay productos en estado crítico."
    out = [f"⚠️ <b>Productos críticos</b> (menos de {UMBRAL_CRITICO} unidades):"]
    for i in criticos[:25]:
        emoji = "🔴" if i["stock"] == 0 else "🟠"
        out.append(f"{emoji} {i['nombre']}: <b>{_fmt_num(i['stock'])}</b>")
    if len(criticos) > 25:
        out.append(f"…y {len(criticos) - 25} más")
    return "\n".join(out)


def _cmd_sin():
    lines = fetch_stock(force=not _stock["lines"])
    _, sin_stock, _ = build_stock(_productos, lines)
    if not sin_stock:
        return "✅ Ningún producto de tu lista está en 0."
    out = [f"🔴 <b>Sin stock (de tu lista)</b>: {len(sin_stock)} productos"]
    for i in sin_stock[:25]:
        out.append(f"• {i['nombre']}")
    if len(sin_stock) > 25:
        out.append(f"…y {len(sin_stock) - 25} más")
    return "\n".join(out)


def _cmd_periodo(hoy_only):
    hoy = date.today()
    desde = min(hoy.replace(day=1), hoy - timedelta(days=30))
    hasta = hoy + timedelta(days=1)
    egresos = fetch_egresos(desde, hasta)
    ingresos = fetch_ingresos(desde, hasta)
    if hoy_only:
        eh = [e for e in egresos if e["fecha"] == hoy.strftime("%d/%m/%Y")]
        ih = [l for l in ingresos if l["fecha"] == hoy]
        return (f"📅 <b>Hoy {hoy.strftime('%d/%m/%Y')}</b>\n"
                f"Egresos: <b>{_fmt_money(sum(e['total'] for e in eh))}</b> ({len(eh)})\n"
                f"Ingresos: <b>{_fmt_money(sum(l['total'] for l in ih))}</b> ({len({l['group_id'] for l in ih})})")
    em = [e for e in egresos if datetime.strptime(e["fecha"], "%d/%m/%Y").month == hoy.month and datetime.strptime(e["fecha"], "%d/%m/%Y").year == hoy.year]
    im = [l for l in ingresos if l["fecha"].month == hoy.month and l["fecha"].year == hoy.year]
    return (f"📆 <b>{hoy.strftime('%B %Y').capitalize()}</b>\n"
            f"Egresos: <b>{_fmt_money(sum(e['total'] for e in em))}</b> ({len(em)})\n"
            f"Ingresos: <b>{_fmt_money(sum(l['total'] for l in im))}</b> ({len({l['group_id'] for l in im})})")


def _buscar_producto(query):
    """Búsqueda flexible de productos por nombre (ignora acentos y mayúsculas)."""
    lines = fetch_stock(force=not _stock["lines"])
    q = norm(query)
    tokens_q = [t for t in q.split() if len(t) > 2]
    if not tokens_q:
        return "Dime el nombre de un producto, por ejemplo: stock de coca cola"
    exactos, parciales = [], []
    for l in lines:
        palabras = set(norm(l["nombre"]).split())
        ne = sum(1 for t in tokens_q if t in palabras)
        if ne:
            exactos.append((ne, l))
            continue
        np_ = sum(1 for t in tokens_q if any(w.startswith(t) for w in palabras if len(w) > 3))
        if np_:
            parciales.append((np_, l))
    resultados = exactos or parciales
    if not resultados:
        return f"No encontré productos parecidos a «{query}».\nPrueba con otra palabra, ej: /stock coca"
    resultados.sort(key=lambda x: (0 if x[1]["stock"] > 0 else 1, -x[0], norm(x[1]["nombre"])))
    out = [f"🔎 Resultados para «{query}» ({len(resultados)}):"]
    for score, l in resultados[:40]:
        st = l["stock"]
        emoji = "🔴" if st == 0 else ("🟠" if st < UMBRAL_CRITICO else "🟢")
        out.append(f"{emoji} {l['nombre']}: <b>{_fmt_num(st)}</b> unidades")
    if len(resultados) > 40:
        out.append(f"…y {len(resultados) - 40} más")
    return "\n".join(out)


def _respuesta_libre(text):
    """Interpreta mensajes sin comandos: 'stock de coca', 'cuanto queda de vital', etc."""
    t = norm(text)
    if any(w in t for w in ("critico", "criticos", "critica", "reponer", "comprar", "agotar")):
        return _cmd_criticos()
    if "sin stock" in t or "agotado" in t:
        return _cmd_sin()
    if "ingreso" in t and ("hoy" in t or "dia" in t):
        return _cmd_periodo(True)
    if "egreso" in t and ("hoy" in t or "dia" in t):
        return _cmd_periodo(True)
    if "mes" in t or "mensual" in t:
        return _cmd_periodo(False)
    if ("hoy" in t or "dia" in t) and "stock" not in t:
        return _cmd_periodo(True)
    if "stock" in t or "cuanto" in t or "queda" in t or "quedan" in t or "hay" in t or "unidades" in t:
        # Extraer el nombre del producto quitando las palabras de consulta
        relleno = {
            "stock", "de", "del", "la", "el", "los", "las", "cuanto", "cuantos", "cuanta",
            "cuantas", "queda", "quedan", "hay", "unidades", "unidad", "producto", "productos",
            "bodega", "vending", "me", "dime", "decir", "saber", "tiene", "tienen", "en",
            "quiero", "ver", "consultar", "por", "favor", "cuanto", "q", "y",
        }
        palabras = [p for p in t.split() if p not in relleno and len(p) > 2]
        if palabras:
            return _buscar_producto(" ".join(palabras))
        return _cmd_stock("")
    return ("No entendí ese mensaje 🤔\n\n"
            "Prueba con cosas como:\n"
            "• «stock de coca cola»\n"
            "• «cuánto queda de vital»\n"
            "• «productos críticos»\n"
            "• «egresos de hoy»\n\n"
            "O escribe /ayuda para ver los comandos.")


def telegram_command(text, chat_id):
    if not text.startswith("/"):
        try:
            return _respuesta_libre(text)
        except SessionExpiredError:
            return "⚠️ La sesión de Parrotfy expiró. Hay que actualizar la cookie en la plataforma."
        except Exception as e:
            return "⚠️ Error consultando datos: " + str(e)[:200]
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower().lstrip("/").split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""
    try:
        if cmd in ("start", "ayuda", "help"):
            return ("🤖 <b>Bot Bodega Vending</b>\n\n"
                    "<b>Puedes escribirme con tus palabras</b>, por ejemplo:\n"
                    "• «stock de coca cola»\n"
                    "• «cuánto queda de vital»\n"
                    "• «productos críticos»\n"
                    "• «sin stock»\n"
                    "• «egresos de hoy» / «ingresos de hoy»\n"
                    "• «totales del mes»\n\n"
                    "<b>Comandos:</b>\n"
                    "/stock — resumen de stock\n"
                    "/stock coca — busca un producto\n"
                    "/criticos — productos con menos de 20 unidades\n"
                    "/sin — productos de tu lista en 0\n"
                    "/hoy — egresos e ingresos de hoy\n"
                    "/mes — totales del mes\n\n"
                    "También te avisaré automáticamente cuando un producto quede en estado crítico.")
        if cmd == "stock":
            return _cmd_stock(arg)
        if cmd == "criticos":
            return _cmd_criticos()
        if cmd == "sin":
            return _cmd_sin()
        if cmd == "hoy":
            return _cmd_periodo(True)
        if cmd == "mes":
            return _cmd_periodo(False)
    except SessionExpiredError:
        return "⚠️ La sesión de Parrotfy expiró. Hay que actualizar la cookie en la plataforma."
    except Exception as e:
        return "⚠️ Error consultando datos: " + str(e)[:200]
    return "No reconozco ese comando. Escribe /ayuda"


_telegram = None


def _start_telegram():
    global _telegram
    token = _get_telegram_token()
    if not token:
        return
    # En local se puede desactivar con "telegram_activo": false (para que el bot
    # corra solo en la nube y no choquen los dos)
    if os.environ.get("TELEGRAM_TOKEN"):
        activo = True
    else:
        try:
            activo = load_config().get("telegram_activo", True)
        except Exception:
            activo = True
    if not activo:
        return
    _telegram = TelegramBot(token, CHATS_PATH, telegram_command, check_alerts)
    _telegram.start()


_start_telegram()
_iniciar_auto_renovacion()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", port=port, debug=False)
