"""Manda a Francisco UNA muestra de cada flyer. No lee ni cambia prospectos."""
import glob, sys, time
import robot_correos as r

DESTINO = "fae3pro@gmail.com"
NOMBRES = {"flyer5-giros": "General", "flyer6-citas": "Citas", "flyer7-pedidos": "Pedidos"}
pls = r.sb("GET", "/rest/v1/mensajes_plantillas?select=id,asunto,cuerpo&via=eq.Email&activo=eq.true&order=orden.asc")
cuentas = {int(c["slot"]): c["cuenta"] for c in r.sb("GET", "/rest/v1/robot_correos_cuentas?select=slot,cuenta&cuenta=not.is.null") or []}
flyers = sorted(glob.glob("flyers/*.jpg"))
gm = cuenta = None
for slot, tk in r.tokens().items():
    if slot not in cuentas:
        continue
    try:
        gm, cuenta = r.Gmail(tk), cuentas[slot]
        break
    except Exception as e:
        print("cuenta", slot, "no pudo:", type(e).__name__)
if not gm:
    sys.exit(1)
for i, f in enumerate(flyers):
    n = f.split("/")[-1][:-4]
    pl = pls[i % len(pls)]
    p = dict(pl, asunto=f"MUESTRA {i+1} de {len(flyers)} ({NOMBRES.get(n, n)}): {pl['asunto']}")
    gm.enviar(r.armar_correo(cuenta, DESTINO, p, f, {"negocio": "Tacos de don Juan", "rubro": "taqueria"}))
    print("ENVIADO", n, "plantilla", i % len(pls) + 1)
    time.sleep(5)
