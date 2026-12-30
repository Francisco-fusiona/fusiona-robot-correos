"""Manda UN correo de prueba a Francisco. No lee ni cambia prospectos."""
import os, sys
import robot_correos as r

DESTINO = "fae3pro@gmail.com"
FLYER = "flyers/flyer5-giros.jpg"
pl = r.sb("GET", "/rest/v1/mensajes_plantillas?select=id,asunto,cuerpo&via=eq.Email&activo=eq.true&order=orden.asc")[0]
cuentas = {int(c["slot"]): c for c in r.sb("GET", "/rest/v1/robot_correos_cuentas?select=*") or []}
for slot, tk in r.tokens().items():
    try:
        gm = r.Gmail(tk)
        c = cuentas.get(slot, {})
        cuenta = c.get("cuenta") or c.get("email") or c.get("correo")
        if not cuenta:
            print("cuenta", slot, "sin direccion"); continue
        p = dict(pl, asunto="PRUEBA: " + (pl["asunto"] or ""))
        gm.enviar(r.armar_correo(cuenta, DESTINO, p, FLYER, {"negocio": "Tacos de don Juan", "rubro": "taqueria"}))
        print("ENVIADO desde la cuenta", slot); sys.exit(0)
    except Exception as e:
        print("cuenta", slot, "no pudo:", type(e).__name__)
sys.exit(1)
