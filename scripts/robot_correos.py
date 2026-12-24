#!/usr/bin/env python3
"""
Robot de correos — Fusiona Prospectos  (repo PÚBLICO: minutos de GitHub Actions gratis y sin límite)
Este repo es público: los registros (logs) nunca muestran datos de prospectos; el resumen se guarda en Supabase
y se ve en el Hub.
Manda correos de primer contacto desde varias cuentas de Gmail y limpia la lista
con lo que regresa (rebotes, bajas y respuestas). Se lanza a mano desde el Hub.

NUNCA borra prospectos. Al enviar, el prospecto pasa a Seguimiento (igual que en el
modo manual) y se anotan cuenta, plantilla, flyer y fecha.

MODO (variable de entorno):
  preparar  crea la corrida, revisa cuentas y reparte prospectos → asignacion.json
  enviar    manda los correos de UNA cuenta (SLOT), espaciados 3 a 6 minutos
  limpiar   lee las bandejas: ❌ REBOTÓ / 🚫 BAJA / 💬 RESPONDIÓ
  cerrar    limpiar + pausa cuentas con muchos rebotes + resumen para el Issue

Variables: SUPABASE_URL, SUPABASE_KEY (servicio), GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET,
GMAIL_TOKEN_1..GMAIL_TOKEN_6 (refresh tokens), POR_CUENTA, SLOT, CORRIDA_ID, RUN_ID
"""
import base64, glob, json, os, random, re, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
import html

MAX_SLOTS = 6
NOMBRE_REMITENTE = "Francisco Carreño | Fusiona"
LINEA_BAJA = "Si prefieres no recibir más información, solo responde BAJA a este correo."
ETIQUETA = "Fusiona-robot"
ESPERA_MIN, ESPERA_MAX = 180, 360      # segundos entre correos de una misma cuenta
LIMITE_REBOTES = 0.30                  # arriba de 30% de rebotes la cuenta se pausa (el Hub ya sugiere bajar desde 10%)
TZ_MX = timezone(timedelta(hours=-6))

SB_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SB_KEY = os.environ.get("SUPABASE_KEY", "").strip()
SB_HDR = {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Content-Type": "application/json"}


RE_CORREO_LOG = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def log(*a):
    """Imprime sin correos: este repo es público."""
    txt = " ".join(str(x) for x in a)
    print(RE_CORREO_LOG.sub("[correo]", txt), flush=True)


# ---------------- Red ----------------
def abrir(req, timeout):
    """Abre la conexión con reintentos si la red falla al conectar (no reintenta errores HTTP)."""
    for intento in range(5):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, ConnectionError) as e:
            if intento == 4:
                raise
            log(f"  ⚠ falla de red ({str(e)[:80]}), reintento en {10 * (intento + 1)} s")
            time.sleep(10 * (intento + 1))


# ---------------- Supabase ----------------
def sb(method, path, body=None, prefer=None):
    h = dict(SB_HDR)
    if prefer:
        h["Prefer"] = prefer
    req = urllib.request.Request(SB_URL + path, method=method, headers=h,
                                 data=json.dumps(body).encode() if body is not None else None)
    with abrir(req, 60) as r:
        txt = r.read().decode()
        return json.loads(txt) if txt else None


def q(v):
    return urllib.parse.quote(str(v), safe="")


def ahora_iso():
    return datetime.now(timezone.utc).isoformat()


def inicio_dia_mx_iso():
    hoy = datetime.now(TZ_MX).replace(hour=0, minute=0, second=0, microsecond=0)
    return hoy.astimezone(timezone.utc).isoformat()


# ---------------- Gmail ----------------
class GmailError(Exception):
    def __init__(self, status, texto):
        super().__init__(f"{status}: {texto[:300]}")
        self.status, self.texto = status, texto


def token_acceso(refresh):
    data = urllib.parse.urlencode({
        "client_id": os.environ["GMAIL_CLIENT_ID"].strip(),
        "client_secret": os.environ["GMAIL_CLIENT_SECRET"].strip(),
        "refresh_token": refresh.strip(),
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
    try:
        with abrir(req, 30) as r:
            return json.loads(r.read().decode())["access_token"]
    except urllib.error.HTTPError as e:
        raise GmailError(e.code, e.read().decode(errors="ignore"))


class Gmail:
    def __init__(self, refresh):
        self.refresh = refresh
        self.tok = token_acceso(refresh)
        self.desde = time.time()
        self._etiqueta = None

    def api(self, method, path, body=None, params=None):
        if time.time() - self.desde > 2700:          # el token dura 1 hora; se renueva antes
            self.tok, self.desde = token_acceso(self.refresh), time.time()
        url = "https://gmail.googleapis.com/gmail/v1/users/me" + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(url, method=method,
                                     headers={"Authorization": f"Bearer {self.tok}", "Content-Type": "application/json"},
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with abrir(req, 60) as r:
                txt = r.read().decode()
                return json.loads(txt) if txt else {}
        except urllib.error.HTTPError as e:
            raise GmailError(e.code, e.read().decode(errors="ignore"))

    def correo(self):
        return self.api("GET", "/profile")["emailAddress"].lower()

    def enviar(self, msg):
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        return self.api("POST", "/messages/send", {"raw": raw})

    def etiqueta(self):
        if self._etiqueta:
            return self._etiqueta
        for l in self.api("GET", "/labels").get("labels", []):
            if l["name"] == ETIQUETA:
                self._etiqueta = l["id"]
                return self._etiqueta
        self._etiqueta = self.api("POST", "/labels", {"name": ETIQUETA, "labelListVisibility": "labelShow",
                                                      "messageListVisibility": "show"})["id"]
        return self._etiqueta


HUB_PASOS = ("Abre fusionahub.netlify.app → tarjeta 🤖 Correos automáticos → toca 🔄 Reconectar junto a {c} "
             "→ elige {c} → Continuar → Continuar. Listo.")


def tokens():
    """Llaves de cada cuenta: primero las de Supabase (las pone el botón 🔄 Reconectar del Hub);
    si una cuenta no tiene, usa la de GitHub (GMAIL_TOKEN_N)."""
    out = {}
    for s in range(1, MAX_SLOTS + 1):
        t = os.environ.get(f"GMAIL_TOKEN_{s}", "").strip()
        if t:
            out[s] = t
    try:
        for r in sb("GET", "/rest/v1/robot_correos_cuentas?select=slot,refresh_token&refresh_token=not.is.null") or []:
            out[int(r["slot"])] = r["refresh_token"].strip()
    except Exception as e:
        log("No se pudieron leer las llaves de Supabase:", e)
    return dict(sorted(out.items()))


def marcar_cuenta(slot, estado, error=None):
    try:
        sb("PATCH", f"/rest/v1/robot_correos_cuentas?slot=eq.{slot}",
           {"estado": estado, "error": (error or "")[:300] or None, "actualizado_at": ahora_iso()})
    except Exception as e:
        log("No se pudo marcar la cuenta:", e)


def avisos_vencimiento():
    """Cuentas vencidas o que se vencen en menos de 1 día (modo prueba de Google: 7 días)."""
    out = []
    try:
        filas = sb("GET", "/rest/v1/robot_correos_cuentas?select=slot,cuenta,estado,conectada_at&cuenta=not.is.null&order=slot.asc") or []
    except Exception:
        return out
    ahora = datetime.now(timezone.utc)
    for f in filas:
        c = f.get("cuenta")
        if f.get("estado") == "VENCIDA":
            out.append(f"⛔ {c} está VENCIDA. " + HUB_PASOS.format(c=c))
        elif f.get("conectada_at"):
            vence = datetime.fromisoformat(f["conectada_at"].replace("Z", "+00:00")) + timedelta(days=7)
            horas = (vence - ahora).total_seconds() / 3600
            if horas <= 24:
                out.append(f"⏳ {c} se vence en {max(0, int(horas))} horas. " + HUB_PASOS.format(c=c))
    return out


# ---------------- textos ----------------
MINUSCULAS = {"de", "del", "la", "las", "los", "el", "y", "e", "en", "a", "con", "para", "por"}


def nombre_bonito(n):
    """'ESTETICA CANINA DE LA ROSA' → 'Estetica Canina de la Rosa'"""
    n = re.sub(r"\s+", " ", (n or "").strip())
    if not n:
        return ""
    if n != n.upper():          # ya viene con mayúsculas y minúsculas: se respeta
        return n
    pal = []
    for i, p in enumerate(n.lower().split(" ")):
        if i > 0 and p in MINUSCULAS:
            pal.append(p)
        elif re.fullmatch(r"([a-z]\.)+[a-z]?\.?", p):   # s.a., c.v.
            pal.append(p.upper())
        else:
            pal.append(p[:1].upper() + p[1:])
    return " ".join(pal)


def rellenar(texto, pr):
    neg = nombre_bonito(pr.get("negocio")) or "tu negocio"
    rub = (pr.get("rubro") or "").strip().lower() or "tu giro"
    return texto.replace("{negocio}", neg).replace("{rubro}", rub)


def armar_correo(cuenta, destino, plantilla, flyer_path, pr):
    m = EmailMessage()
    m["From"] = formataddr((NOMBRE_REMITENTE, cuenta))
    m["To"] = destino
    m["Subject"] = rellenar(plantilla["asunto"] or "", pr)
    texto = rellenar(plantilla["cuerpo"] or "", pr).rstrip()
    # Versión de solo texto (para correos que no muestran imágenes)
    m.set_content(texto + "\n\n" + LINEA_BAJA + "\n")
    # Versión normal: el texto y, abajo, el flyer DENTRO del mensaje (no como adjunto)
    with open(flyer_path, "rb") as f:
        datos = f.read()
    ext = os.path.splitext(flyer_path)[1].lower().lstrip(".")
    sub = "png" if ext == "png" else "jpeg"
    cid = make_msgid(domain="fusiona.mx")
    parrafos = "".join(
        f'<p style="margin:0 0 12px 0;">{html.escape(p).replace(chr(10), "<br>")}</p>'
        for p in re.split(r"\n\s*\n", texto) if p.strip())
    cuerpo_html = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#1f2933;max-width:600px;">'
        f'{parrafos}'
        f'<p style="margin:16px 0;"><img src="cid:{cid[1:-1]}" alt="Fusiona" width="560" '
        'style="display:block;width:100%;max-width:560px;height:auto;border:0;border-radius:8px;"></p>'
        f'<p style="margin:16px 0 0 0;font-size:12px;color:#6b7280;">{html.escape(LINEA_BAJA)}</p>'
        '</div>')
    m.add_alternative(cuerpo_html, subtype="html")
    m.get_payload()[1].add_related(datos, maintype="image", subtype=sub, cid=cid, disposition="inline",
                                   filename=f"Fusiona.{'png' if sub == 'png' else 'jpg'}")
    return m


RESPUESTA_AUTO = """¡Hola! Muchas gracias por responder, me da mucho gusto saber de ti.

En breve me comunico contigo personalmente para platicar sobre tu negocio y ver cómo te podemos acompañar desde Fusiona. Si prefieres adelantarte, aquí te atendemos al momento: https://fusionaresponde.netlify.app

Te deseo mucho éxito y un excelente día.
Cualquier duda, con toda confianza. Quedo a tus órdenes.

Francisco — Fusiona
"""


def contestar(gm, cuenta, destino, asunto, hdr, hilo):
    """Respuesta automática, una sola vez, en el mismo hilo y desde la misma cuenta."""
    m = EmailMessage()
    m["From"] = formataddr((NOMBRE_REMITENTE, cuenta))
    m["To"] = destino
    a = (asunto or "").strip()
    m["Subject"] = a if a.lower().startswith(("re:", "re ")) else f"Re: {a}" if a else "Gracias por responder"
    mid = hdr.get("message-id")
    if mid:
        m["In-Reply-To"] = mid
        m["References"] = (hdr.get("references", "") + " " + mid).strip()
    m.set_content(RESPUESTA_AUTO)
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
    body = {"raw": raw}
    if hilo:
        body["threadId"] = hilo
    return gm.api("POST", "/messages/send", body)


# Dominios mal escritos que vienen así del directorio (rebotan seguro): se corrigen antes de enviar
DOMINIOS_MAL = {
    "gmsil.com": "gmail.com", "gmil.com": "gmail.com", "gimail.com": "gmail.com", "gimeil.com": "gmail.com",
    "gmeil.com": "gmail.com", "gml.com": "gmail.com", "gmqil.com": "gmail.com", "gaimail.com": "gmail.com",
    "gilmail.com": "gmail.com", "glmail.com": "gmail.com", "gmamil.com": "gmail.com", "guimeil.com": "gmail.com",
    "gmail.mx": "gmail.com", "gmai.com": "gmail.com", "gmial.com": "gmail.com", "gamil.com": "gmail.com",
    "gmail.co": "gmail.com", "gmail.con": "gmail.com", "gmail.cm": "gmail.com", "gmaill.com": "gmail.com",
    "iclod.com": "icloud.com", "iclou.com": "icloud.com", "icloob.com": "icloud.com", "icoud.com": "icloud.com",
    "hotmailo.com": "hotmail.com", "hotmial.com": "hotmail.com", "hotmai.com": "hotmail.com", "hotmal.com": "hotmail.com",
    "hotmail.con": "hotmail.com", "homail.com": "hotmail.com", "homail.es": "hotmail.es",
    "yahho.com.mx": "yahoo.com.mx", "yahoo.c0m.mx": "yahoo.com.mx", "yahoo.mx": "yahoo.com.mx", "yahu.mx": "yahoo.com.mx",
    "yaho.com": "yahoo.com", "yahoo.con": "yahoo.com",
    "outlok.com": "outlook.com", "outllok.com": "outlook.com", "prodygy.net.com.mx": "prodigy.net.mx",
}


def corregir_correo(email):
    """Devuelve el correo con el dominio corregido, o None si no había nada que corregir."""
    e = (email or "").strip()
    if "@" not in e:
        return None
    usuario, dominio = e.rsplit("@", 1)
    bien = DOMINIOS_MAL.get(dominio.lower())
    return f"{usuario.lower()}@{bien}" if bien else None


def sin_acentos(t):
    return "".join(c for c in unicodedata.normalize("NFD", t or "") if unicodedata.category(c) != "Mn").lower()


PALABRAS_BAJA = ["baja", "no me interesa", "no nos interesa", "no estoy interesad", "no estamos interesad",
                 "no gracias", "no, gracias", "no me envie", "no me envien", "no envie", "no enviar", "no me manden",
                 "no manden", "dejen de", "deje de", "dejar de enviar", "quitar de", "quitenme", "eliminen",
                 "eliminar mi", "borrar mi", "borren mi", "unsubscribe", "spam", "no molest"]
PALABRAS_AUTO = ["respuesta automatica", "automatic reply", "auto-reply", "autoreply", "out of office",
                 "fuera de la oficina", "fuera de oficina", "de vacaciones", "on vacation", "acuse de recibo"]
# Frases típicas del CUERPO de un mensaje automático (bienvenida, acuse, cambio de cuenta)
PALABRAS_AUTO_CUERPO = ["gracias por tu mensaje", "gracias por su mensaje", "gracias por escribirnos",
                        "gracias por contactar", "agradecemos que haya contactado", "agradecemos que hayas contactado",
                        "agradecemos su mensaje", "agradecemos tu mensaje", "agradecemos su correo",
                        "hemos recibido su", "hemos recibido tu", "recibimos tu mensaje", "recibimos su mensaje",
                        "dejara de estar disponible", "ya no esta disponible", "ya no se encuentra disponible",
                        "envia tu mensaje a la nueva", "envie su mensaje a la nueva", "nueva direccion de correo",
                        "este buzon no", "buzon no monitoreado", "no responda a este correo", "mensaje automatico",
                        "correo automatico", "thank you for your message", "thank you for contacting"]


def sin_citado(t):
    """Quita el correo original citado ('El vie, 27 nov ... escribió:' / 'On ... wrote:')."""
    return re.split(r"\b(el|on)\s.{0,120}?(escribio|wrote)\s*:", t, maxsplit=1, flags=re.I)[0]


def es_baja(texto):
    t = sin_citado(sin_acentos(texto))
    t = re.sub(r"baja california( sur)?", " ", t)
    for p in PALABRAS_BAJA:
        if p == "baja":
            if re.search(r"\bbaja\b", t):
                return True
        elif p in t:
            return True
    return False


def es_retraso(asunto):
    t = sin_acentos(asunto)
    return any(p in t for p in ("delay", "retras", "demora", "temporal"))


def es_automatica(asunto, auto_submitted, cuerpo="", hdr=None):
    if auto_submitted and auto_submitted.strip().lower() != "no":
        return True
    hdr = hdr or {}
    if hdr.get("x-autoreply") or hdr.get("x-autorespond") or \
            hdr.get("precedence", "").strip().lower() in ("auto_reply", "bulk", "junk"):
        return True
    t = sin_acentos(asunto)
    if any(p in t for p in PALABRAS_AUTO):
        return True
    c = sin_citado(sin_acentos(cuerpo))
    return any(p in c for p in PALABRAS_AUTO + PALABRAS_AUTO_CUERPO)


def correo_nuevo(texto, de):
    """Si un mensaje automático avisa de una dirección nueva, la devuelve."""
    t = sin_acentos(texto)
    if "nueva" not in t and "new address" not in t:
        return None
    for e in RE_EMAIL.findall(texto):
        if e.lower() != de:
            return e.lower()
    return None


RE_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def correos_rebotados(gm, msg, cuenta):
    """Direcciones que no se entregaron, a partir de un aviso de mailer-daemon."""
    hdr = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
    if hdr.get("x-failed-recipients"):
        return {e.strip().lower() for e in hdr["x-failed-recipients"].split(",") if "@" in e}
    full = gm.api("GET", f"/messages/{msg['id']}", params={"format": "full"})
    textos = []

    def recorrer(p):
        b = p.get("body", {}).get("data")
        if b and (p.get("mimeType", "").startswith("text/") or "delivery-status" in p.get("mimeType", "")):
            textos.append(base64.urlsafe_b64decode(b + "==").decode(errors="ignore"))
        for h in p.get("parts", []) or []:
            recorrer(h)
    recorrer(full.get("payload", {}))
    txt = "\n".join(textos)
    m = re.findall(r"Final-Recipient:\s*rfc822;\s*(\S+@\S+)", txt, re.I)
    if m:
        return {x.strip("<>").lower() for x in m}
    fuera = {cuenta, "mailer-daemon@googlemail.com", "mailer-daemon@google.com"}
    return {e.lower() for e in RE_EMAIL.findall(txt)
            if e.lower() not in fuera and not e.lower().startswith(("mailer-daemon", "postmaster", "noreply", "no-reply"))
            and "google.com" not in e.lower()}


def prospectos_por_correo(email):
    e = email.strip()
    vs = sorted({e, e.lower(), e.upper()})
    filtro = ",".join(f"email.eq.{q(v)}" for v in vs)
    return sb("GET", f"/rest/v1/prospectos?select=id,email,telefono,tel_tipo,cuenta_envio,correo_estado,correo_corrida,correo_contestado_at&or=({filtro})") or []


# ---------------- PREPARAR ----------------
def preparar():
    por_cuenta = max(0, min(100, int(os.environ.get("POR_CUENTA", "100") or 100)))
    tks = tokens()
    corr = sb("POST", "/rest/v1/robot_correos_corridas",
              {"estado": "PREPARANDO", "por_cuenta": por_cuenta, "github_run_id": os.environ.get("RUN_ID")},
              prefer="return=representation")[0]
    cid = corr["id"]
    config = {c["slot"]: c for c in (sb("GET", "/rest/v1/robot_correos_cuentas?select=*") or [])}
    desde_hoy = inicio_dia_mx_iso()
    cuentas, avisos = {}, []
    for s, t in tks.items():
        cfg = config.get(s) or {}
        try:
            correo = Gmail(t).correo()
        except Exception as e:
            c = cfg.get("cuenta") or f"la cuenta {s}"
            marcar_cuenta(s, "VENCIDA", str(e))
            avisos.append(f"⛔ {c} DETENIDA: Google ya no acepta su permiso. " + HUB_PASOS.format(c=c))
            continue
        sb("POST", "/rest/v1/robot_correos_cuentas?on_conflict=slot",
           {"slot": s, "cuenta": correo, "estado": "CONECTADA", "error": None, "actualizado_at": ahora_iso()},
           prefer="resolution=merge-duplicates,return=minimal")
        if cfg.get("pausada"):
            avisos.append(f"⏸ CUENTA {s} PAUSADA ({correo}): {cfg.get('motivo') or 'pausada a mano'}. Se reactiva desde el Hub.")
            continue
        limite = int(cfg.get("limite_diario") or 50)
        ya = sb("GET", f"/rest/v1/prospectos?select=id&cuenta_envio=eq.{q(correo)}&correo_enviado_at=gte.{q(desde_hoy)}") or []
        # Cuidar la cuenta: ya en 100 al día, si en 7 días rebotó más de 15%, hoy manda 20% menos.
        # Mientras la cuenta va subiendo (menos de 100) se respeta el número que diga el Hub.
        st = (sb("GET", f"/rest/v1/robot_correos_stats?select=enviados_7d,rebotes_7d&cuenta=eq.{q(correo)}") or [{}])[0]
        env7, reb7 = int(st.get("enviados_7d") or 0), int(st.get("rebotes_7d") or 0)
        if limite >= 100 and env7 >= 50 and reb7 / env7 > 0.15:
            nuevo_lim = max(10, int(limite * 0.8))
            avisos.append(f"🛡 {correo}: rebotó {round(100 * reb7 / env7)}% en 7 días; hoy manda {nuevo_lim} en vez de {limite} para cuidar la cuenta.")
            limite = nuevo_lim
        meta = max(0, min(por_cuenta, limite - len(ya)))
        if meta == 0:
            if limite == 0:
                avisos.append(f"✋ {correo} está en 0 correos al día en el Hub: hoy no mandó.")
            else:
                avisos.append(f"✋ {correo} ya mandó {len(ya)} hoy y su número del día es {limite}.")
            continue
        cuentas[s] = {"cuenta": correo, "meta": meta, "ids": []}

    total = sum(c["meta"] for c in cuentas.values())
    candidatos, vistos = [], set()
    off = 0
    while len(candidatos) < total:
        lote = sb("GET", "/rest/v1/prospectos?select=id,email&estatus=eq.Nuevo&email_estado=eq.VALIDO"
                         "&correo_estado=is.null&or=(estrategia.is.null,estrategia.neq.PAUSADO)"
                         f"&order=created_at.asc&limit=1000&offset={off}") or []
        if not lote:
            break
        for p in lote:
            e = (p.get("email") or "").strip().lower()
            if e and e not in vistos:
                vistos.add(e)
                candidatos.append(p["id"])
        off += 1000
    candidatos = candidatos[:total]

    # reparto en turnos: cada cuenta toma uno hasta llenar su meta
    i = 0
    activos = [s for s in cuentas]
    while i < len(candidatos) and activos:
        for s in list(activos):
            if i >= len(candidatos):
                break
            if len(cuentas[s]["ids"]) >= cuentas[s]["meta"]:
                activos.remove(s)
                continue
            cuentas[s]["ids"].append(candidatos[i])
            i += 1
    for s in list(cuentas):
        cuentas[s]["meta"] = len(cuentas[s]["ids"])
        if not cuentas[s]["ids"]:
            del cuentas[s]
    for s, c in cuentas.items():
        sb("POST", "/rest/v1/robot_correos_avance",
           {"corrida_id": cid, "slot": s, "cuenta": c["cuenta"], "meta": c["meta"], "estado": "⏳ ESPERA"},
           prefer="return=minimal")
    if len(candidatos) < total:
        avisos.append(f"📭 Solo había {len(candidatos)} prospectos listos (Nuevo + correo VÁLIDO). "
                      "Corre el Limpia-contactos para tener más.")
    estado = "ENVIANDO" if cuentas else "SIN_ENVIOS"
    sb("PATCH", f"/rest/v1/robot_correos_corridas?id=eq.{cid}",
       {"estado": estado, "meta": sum(c["meta"] for c in cuentas.values()), "avisos": avisos})

    with open("asignacion.json", "w") as f:
        json.dump({str(k): v for k, v in cuentas.items()}, f)
    with open("avisos_preparar.txt", "w") as f:
        f.write("\n".join(avisos))
    for a in avisos:
        log(a)
    log(f"Corrida {cid}: {len(cuentas)} cuentas, {len(candidatos)} correos por mandar.")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"corrida={cid}\n")
            f.write(f"matriz={json.dumps(sorted(cuentas))}\n")


# ---------------- ENVIAR ----------------
def enviar():
    s = int(os.environ["SLOT"])
    cid = int(os.environ["CORRIDA_ID"])
    asig = json.load(open(os.environ.get("ASIGNACION", "asignacion.json")))[str(s)]
    refresh = tokens().get(s) or os.environ.get("GMAIL_TOKEN", "").strip()
    flyers = sorted(glob.glob("flyers/*.jpg") + glob.glob("flyers/*.jpeg") + glob.glob("flyers/*.png"))
    plantillas = sb("GET", "/rest/v1/mensajes_plantillas?select=id,asunto,cuerpo&via=eq.Email&activo=eq.true&order=orden.asc") or []
    av = f"/rest/v1/robot_correos_avance?corrida_id=eq.{cid}&slot=eq.{s}"

    def estado(e, extra=None):
        d = {"estado": e, "actualizado_at": ahora_iso()}
        d.update(extra or {})
        try:
            sb("PATCH", av, d)
        except Exception as ex:          # el avance del Hub no debe tumbar los envíos
            log(f"  ⚠ no se pudo actualizar el avance: {str(ex)[:80]}")

    if not flyers or not plantillas or not refresh:
        falta = "flyers" if not flyers else ("plantillas de correo activas" if not plantillas else "permiso de la cuenta")
        estado(f"⛔ DETENIDA: faltan {falta}")
        sys.exit(1)
    try:
        gm = Gmail(refresh)
    except Exception as e:
        marcar_cuenta(s, "VENCIDA", str(e))
        estado("⛔ DETENIDA: hay que reconectarla en el Hub (🔄 Reconectar)")
        sys.exit(1)
    cuenta = asig["cuenta"]
    estado("📤 ENVIANDO")
    enviados, errores_seguidos, ids = 0, 0, asig["ids"]
    # que quepa en el tiempo del robot (~5 horas): con muchos correos se espacian menos
    factor = min(1.0, 18000 / max(1, len(ids) * (ESPERA_MIN + ESPERA_MAX) / 2))
    e_min, e_max = int(ESPERA_MIN * factor), int(ESPERA_MAX * factor)
    for n, pid in enumerate(ids, 1):
        filas = sb("GET", f"/rest/v1/prospectos?select=id,negocio,rubro,email,estatus,correo_estado&id=eq.{pid}") or []
        if not filas or filas[0].get("estatus") != "Nuevo" or filas[0].get("correo_estado"):
            log(f"  {n}: ya no está en Nuevo, se salta")
            continue
        pr = filas[0]
        nuevo = corregir_correo(pr["email"])
        if nuevo:
            sb("PATCH", f"/rest/v1/prospectos?id=eq.{pid}",
               {"email": nuevo, "email_motivo": f"dominio corregido por el robot (antes: {pr['email'].rsplit('@', 1)[1].lower()})"})
            log(f"  {n}: dominio mal escrito, se corrigió antes de enviar")
            pr["email"] = nuevo
        otros = [o for o in prospectos_por_correo(pr["email"]) if o["id"] != pid]
        if any(o.get("correo_estado") or o.get("cuenta_envio") for o in otros):
            sb("PATCH", f"/rest/v1/prospectos?id=eq.{pid}", {"correo_estado": "DUPLICADO"})
            log(f"  {n}: ese correo ya se contactó en otro prospecto, se salta")
            continue
        pl = random.choice(plantillas)
        fl = random.choice(flyers)
        try:
            gm.enviar(armar_correo(cuenta, pr["email"].strip(), pl, fl, pr))
        except GmailError as e:
            t = e.texto.lower()
            if e.status in (429,) or "ratelimit" in t or "limit exceeded" in t or "quota" in t:
                estado("⛔ DETENIDA: Gmail frenó el envío por hoy", {"enviados": enviados})
                log("Gmail frenó la cuenta:", e)
                sys.exit(2)
            if e.status in (401, 403):
                if e.status == 401:
                    marcar_cuenta(s, "VENCIDA", str(e))
                estado(f"⛔ DETENIDA: Gmail no dejó enviar ({e.status})", {"enviados": enviados})
                log("Permiso rechazado:", e)
                sys.exit(2)
            if e.status == 400 and ("invalid" in t and ("to" in t or "recipient" in t or "address" in t)):
                sb("PATCH", f"/rest/v1/prospectos?id=eq.{pid}",
                   {"email_estado": "NO_SIRVE", "email_motivo": "Gmail no aceptó la dirección", "correo_estado": "REBOTO"})
                log(f"  {n}: dirección inválida, marcada")
                continue
            errores_seguidos += 1
            log(f"  {n}: error {e}")
            if errores_seguidos >= 3:
                estado("⛔ DETENIDA: 3 errores seguidos", {"enviados": enviados})
                sys.exit(2)
            continue
        except Exception as e:
            errores_seguidos += 1
            log(f"  {n}: error {e}")
            if errores_seguidos >= 3:
                estado("⛔ DETENIDA: 3 errores seguidos", {"enviados": enviados})
                sys.exit(2)
            continue
        errores_seguidos = 0
        enviados += 1
        sb("PATCH", f"/rest/v1/prospectos?id=eq.{pid}", {
            "estatus": "Seguimiento", "contacto_via": "Email", "cuenta_envio": cuenta, "plantilla_id": pl["id"],
            "correo_estado": "ENVIADO", "correo_enviado_at": ahora_iso(), "correo_flyer": os.path.basename(fl),
            "correo_auto": True, "correo_corrida": cid, "updated_at": ahora_iso()})
        estado("📤 ENVIANDO", {"enviados": enviados})
        log(f"  {n}/{len(ids)} ✅ enviado")
        if n < len(ids):
            time.sleep(random.randint(e_min, e_max))
    estado("✅ TERMINADO", {"enviados": enviados})
    log(f"Cuenta {s} ({cuenta}): {enviados} enviados.")


# ---------------- LIMPIAR ----------------
def limpiar():
    tks = tokens()
    tot = {"REBOTO": 0, "BAJA": 0, "RESPONDIO": 0, "SOLO_TEL": 0, "BASURA": 0, "RETRASO": 0, "AUTO": 0, "BORRADOS": 0, "CONTESTADOS": 0}
    respuestas, avisos = [], []
    contestados = {}
    for s, t in tks.items():
        try:
            gm = Gmail(t)
            cuenta = gm.correo()
            lab = gm.etiqueta()
        except GmailError as e:
            marcar_cuenta(s, "VENCIDA", str(e))
            avisos.append(f"⛔ La cuenta {s} no se pudo revisar: Google ya no acepta su permiso. "
                          "Reconéctala en el Hub (🤖 Correos automáticos → 🔄 Reconectar).")
            continue
        except Exception as e:
            avisos.append(f"⚠ CUENTA {s}: no se pudo leer la bandeja ({str(e)[:120]})")
            continue
        ids, token = [], None
        while len(ids) < 500:
            p = {"q": f"in:inbox -label:{ETIQUETA} newer_than:30d", "maxResults": 100}
            if token:
                p["pageToken"] = token
            r = gm.api("GET", "/messages", params=p)
            ids += [m["id"] for m in r.get("messages", [])]
            token = r.get("nextPageToken")
            if not token:
                break
        log(f"Cuenta {s} ({cuenta}): {len(ids)} correos nuevos en la bandeja")
        # Avisos de rebote que ya se habían anotado antes pero siguen en la bandeja → papelera
        try:
            viejos = gm.api("GET", "/messages", params={"q": f"in:inbox label:{ETIQUETA} (from:mailer-daemon OR from:postmaster)",
                                                       "maxResults": 500}).get("messages", [])
            for m in viejos:
                gm.api("POST", f"/messages/{m['id']}/trash")
                tot["BORRADOS"] += 1
        except Exception as e:
            log(f"  no se pudieron limpiar avisos viejos: {e}")
        for mid in ids:
            try:
                msg = gm.api("GET", f"/messages/{mid}", params={"format": "metadata",
                             "metadataHeaders": ["From", "Subject", "X-Failed-Recipients", "Auto-Submitted",
                                                 "X-Autoreply", "X-Autorespond", "Precedence",
                                                 "Message-ID", "References"]})
                hdr = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
                de = parseaddr(hdr.get("from", ""))[1].lower()
                asunto = hdr.get("subject", "")
                snippet = msg.get("snippet", "")
                accion = "etiquetar"   # etiquetar = se queda en la bandeja · papelera = basura · estrella = interesado
                if de.startswith(("mailer-daemon", "postmaster")):
                    accion = "papelera"
                    if es_retraso(asunto):
                        tot["RETRASO"] += 1      # Gmail sigue intentando; si al final falla, llega otro aviso
                    else:
                        for e in correos_rebotados(gm, msg, cuenta):
                            for pr in prospectos_por_correo(e):
                                if pr.get("correo_estado") in ("BAJA", "RESPONDIO"):
                                    continue
                                tiene_tel = bool((pr.get("telefono") or "").strip()) and pr.get("tel_tipo") != "NO_SIRVE"
                                sb("PATCH", f"/rest/v1/prospectos?id=eq.{pr['id']}",
                                   {"correo_estado": "REBOTO", "email_estado": "NO_SIRVE",
                                    "email_motivo": "rebotó al enviar correo",
                                    "estrategia": "SOLO TELEFONO" if tiene_tel else "BASURA"})
                                tot["REBOTO"] += 1
                                tot["SOLO_TEL" if tiene_tel else "BASURA"] += 1
                elif de and es_automatica(asunto, hdr.get("auto-submitted"), snippet, hdr):
                    prs = prospectos_por_correo(de)
                    if prs:
                        accion = "papelera"      # respuesta automática de un prospecto (vacaciones, acuse): no sirve
                        tot["AUTO"] += 1
                        nuevo = correo_nuevo(snippet, de)
                        if nuevo:                # avisa que cambió de correo: se guarda como sugerido
                            for pr in prs:
                                sb("PATCH", f"/rest/v1/prospectos?id=eq.{pr['id']}",
                                   {"email_sugerido": nuevo, "email_motivo": "su respuesta automática dio un correo nuevo"})
                elif de:
                    for pr in prospectos_por_correo(de):
                        texto = f"{asunto} {snippet}"
                        tipo = "BAJA" if es_baja(texto) else "RESPONDIO"
                        accion = "papelera" if tipo == "BAJA" else "estrella"
                        if pr.get("correo_estado") == "BAJA":
                            continue
                        sb("PATCH", f"/rest/v1/prospectos?id=eq.{pr['id']}",
                           {"correo_estado": tipo, "correo_respuesta": snippet[:400],
                            "correo_respuesta_at": ahora_iso()})
                        tot[tipo] += 1
                        if tipo == "RESPONDIO":
                            respuestas.append(f"- **{de}** (a {cuenta}): {snippet[:160]}")
                            if not pr.get("correo_contestado_at") and not contestados.get(de):
                                try:
                                    contestar(gm, cuenta, de, asunto, hdr, msg.get("threadId"))
                                    contestados[de] = True
                                    sb("PATCH", f"/rest/v1/prospectos?id=eq.{pr['id']}",
                                       {"correo_contestado_at": ahora_iso()})
                                    tot["CONTESTADOS"] += 1
                                except Exception as ex:
                                    log(f"  no se pudo mandar la respuesta automática: {str(ex)[:120]}")
                if accion == "papelera":
                    gm.api("POST", f"/messages/{mid}/modify", {"addLabelIds": [lab]})
                    gm.api("POST", f"/messages/{mid}/trash")
                    tot["BORRADOS"] += 1
                elif accion == "estrella":
                    gm.api("POST", f"/messages/{mid}/modify", {"addLabelIds": [lab, "STARRED"]})
                else:
                    gm.api("POST", f"/messages/{mid}/modify", {"addLabelIds": [lab]})
            except Exception as e:
                log(f"  no se pudo revisar {mid}: {e}")
    return tot, respuestas, avisos


def cerrar():
    cid = os.environ.get("CORRIDA_ID", "").strip()
    tot, respuestas, avisos = limpiar()
    partes = []
    if cid:
        cid = int(cid)
        avance = sb("GET", f"/rest/v1/robot_correos_avance?select=*&corrida_id=eq.{cid}&order=slot.asc") or []
        corr = (sb("GET", f"/rest/v1/robot_correos_corridas?select=*&id=eq.{cid}") or [{}])[0]
        partes.append("**Envío por cuenta:**")
        for a in avance:
            env = int(a.get("enviados") or 0)
            reb = len(sb("GET", f"/rest/v1/prospectos?select=id&correo_corrida=eq.{cid}"
                                f"&cuenta_envio=eq.{q(a['cuenta'])}&correo_estado=eq.REBOTO") or [])
            sb("PATCH", f"/rest/v1/robot_correos_avance?corrida_id=eq.{cid}&slot=eq.{a['slot']}", {"rebotes": reb})
            linea = f"- Cuenta {a['slot']} ({a['cuenta']}): {env} de {a['meta']} enviados · ❌ {reb} rebotes · {a['estado']}"
            if env >= 10 and reb / env > LIMITE_REBOTES:
                motivo = f"muchos rebotes ({reb} de {env}) el {datetime.now(TZ_MX):%d/%m}"
                sb("PATCH", f"/rest/v1/robot_correos_cuentas?slot=eq.{a['slot']}", {"pausada": True, "motivo": motivo})
                linea += f" → ⏸ CUENTA PAUSADA: {motivo}"
            partes.append(linea)
        avisos = list(corr.get("avisos") or []) + avisos
        total_env = sum(int(a.get("enviados") or 0) for a in avance)
        sb("PATCH", f"/rest/v1/robot_correos_corridas?id=eq.{cid}",
           {"estado": "TERMINADO", "fin": ahora_iso(), "enviados": total_env})
        partes.insert(0, f"📤 **{total_env} correos enviados** en esta tanda.\n")
    for a in avisos_vencimiento():
        if a not in avisos and not any(a.split(" ")[1] in x for x in avisos):
            avisos.append(a)
    partes += ["", f"**Limpieza de bandejas:** ❌ REBOTÓ {tot['REBOTO']} (📞 {tot['SOLO_TEL']} quedan para teléfono · "
                   f"🗑 {tot['BASURA']} sin teléfono, marcados BASURA) · 🚫 NO QUIERE CORREOS {tot['BAJA']} · "
                   f"💬 RESPONDIÓ {tot['RESPONDIO']} (con ⭐ en tu bandeja) · ✉ CONTESTADOS EN AUTOMÁTICO {tot['CONTESTADOS']}",
               f"🧹 Se mandaron a la papelera {tot['BORRADOS']} correos que no sirven "
               f"(avisos de rebote, retrasos, bajas y respuestas automáticas). Gmail los borra solo a los 30 días."]
    if respuestas:
        partes += ["", "**💬 Respondieron (contéstales tú):**"] + respuestas[:40]
    if avisos:
        partes += ["", "**Avisos:**"] + [f"- {a}" for a in avisos]
    partes += ["", "No se borró ningún prospecto."]
    resumen = "\n".join(partes)
    # el resumen (con quién respondió) va a Supabase y se ve en el Hub; nunca a los registros públicos
    try:
        if cid:
            sb("PATCH", f"/rest/v1/robot_correos_corridas?id=eq.{cid}", {"resumen": resumen})
        else:
            sb("POST", "/rest/v1/robot_correos_corridas",
               {"estado": "LIMPIEZA", "fin": ahora_iso(), "resumen": resumen, "github_run_id": os.environ.get("RUN_ID")},
               prefer="return=minimal")
    except Exception as e:
        log("No se pudo guardar el resumen:", e)
    log(f"Listo. Rebotes {tot['REBOTO']}, bajas {tot['BAJA']}, respuestas {tot['RESPONDIO']}, a la papelera {tot['BORRADOS']}.")


if __name__ == "__main__":
    modo = os.environ.get("MODO", "").strip()
    {"preparar": preparar, "enviar": enviar, "cerrar": cerrar, "limpiar": cerrar}[modo]()
