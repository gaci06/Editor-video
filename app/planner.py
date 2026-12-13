"""Convierte lo que pide el usuario en un plan de edición (JSON) usando la API de Claude.

La IA no toca el vídeo: solo decide parámetros. Luego montaje.py y media.py los ejecutan.
Sin API key se usa un plan automático razonable.
"""
import json
import os
import re
import time
from pathlib import Path

from .subtitles import ESTILO_POR_DEFECTO, FUENTES, PRESETS

MODELO = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")

SISTEMA = """Eres el director creativo de un editor de vídeo para Reels y TikTok.
Recibes los clips del usuario, el análisis de la canción (BPM, beats, energía por segundo y la letra con tiempos)
y lo que el usuario pide. Devuelves SOLO un objeto JSON (sin texto alrededor, sin ```), con esta forma:

{
  "inicio_cancion": número de segundos donde empieza a sonar la canción (elige el trozo que mejor encaje: p. ej. el estribillo o la subida de energía),
  "duracion": segundos del vídeo final,
  "encuadre": "llenar" (recorta para ocupar toda la pantalla) o "ajustar" (vídeo entero con fondo desenfocado),
  "orden_clips": [índices de clips en el orden en que deben aparecer; puedes omitir clips que no encajen],
  "rangos_clips": [{"clip": índice, "desde": s, "hasta": s}]  (casi siempre []: ver reglas),
  "ritmo": [{"hasta": segundo del vídeo final, "cada_beats": cada cuántos beats se corta en ese tramo}],
       (más cortes = más energía: 1-2 beats en partes intensas, 4-8 en partes tranquilas; sin canción usa {"cada_segundos": n} o [] para clips enteros)
  "subtitulos": true/false,
  "estilo": {
     "preset": uno de PRESETS,
     "fuente": una de FUENTES,
     "tamano": 60-160 (px para 1080 de ancho),
     "color": "#RRGGBB", "resaltado": "#RRGGBB", "borde_color": "#RRGGBB",
     "borde": 0-12, "sombra": 0-8,
     "posicion": "abajo" | "centro" | "arriba",
     "mayusculas": true/false,
     "animacion": "pop" | "fade" | "ninguna",
     "palabras_por_bloque": 1-5
  },
  "explicacion": "1-2 frases en español contando qué has decidido y por qué"
}

Reglas:
- Respeta lo que el usuario pida aunque contradiga estas sugerencias.
- JSON estricto: en los campos numéricos pon solo números (nada de cuentas ni texto), sin comentarios.
- Ajusta el estilo a la canción: canción enérgica -> cortes rápidos, preset tiktok o palabra, colores intensos; balada -> cortes lentos, karaoke o frase, fade.
- Si hay letra, colócala en un tramo donde haya letra que se entienda (salvo que pida otra cosa).
- Nunca pongas inicio_cancion + duracion por encima de la duración de la canción.
- Si te pasan un plan actual y una petición de cambio, modifica solo lo necesario y conserva el resto.
- No ves las imágenes de los clips. El editor ya elige solo los mejores trozos de cada uno (evita negros, intros y créditos).
  Por eso deja "rangos_clips" vacío salvo que el usuario pida un momento concreto de un clip (p. ej. «del clip 2 usa del minuto 1:20 al 1:35»)."""


def _resumen(clips, analisis, peticion, formato, duracion, plan_actual):
    datos = {
        "peticion_del_usuario": peticion or "(sin indicaciones: hazlo atractivo para redes)",
        "formato": formato,
        "duracion_pedida": duracion or "la que mejor encaje (entre 10 y 60 s si no se dice nada)",
        "clips": [
            {"indice": i, "nombre": c["nombre"], "duracion": c["duracion"],
             "orientacion": "vertical" if c.get("alto", 0) > c.get("ancho", 0) else "horizontal",
             "tiene_audio": c.get("tiene_audio")}
            for i, c in enumerate(clips)
        ],
        "PRESETS": PRESETS,
        "FUENTES": FUENTES,
    }
    can = analisis.get("cancion")
    if can:
        e = can["energia"]
        datos["cancion"] = {
            "duracion": can["duracion"],
            "bpm": can["bpm"],
            "energia_cada_2s": [round(max(e[i:i + 2]), 2) for i in range(0, len(e), 2)],
            "letra_con_tiempos": [
                {"inicio": round(l["inicio"], 1), "fin": round(l["fin"], 1), "texto": l["texto"]}
                for l in analisis.get("lineas_cancion", [])
            ][:120],
        }
    if plan_actual:
        datos["plan_actual"] = {k: plan_actual.get(k) for k in
                                ("inicio_cancion", "duracion", "encuadre", "orden_clips", "rangos_clips",
                                 "ritmo", "subtitulos", "estilo")}
    return json.dumps(datos, ensure_ascii=False)


def _extraer_json(texto):
    texto = re.sub(r"^```(json)?|```$", "", (texto or "").strip(), flags=re.M)
    ini, fin = texto.find("{"), texto.rfind("}")
    if ini < 0 or fin < 0:
        raise ValueError("La IA no devolvió JSON")
    bloque = texto[ini:fin + 1]
    try:
        return json.loads(bloque)
    except json.JSONDecodeError:
        # Arreglos típicos: comentarios // al final de línea y comas sobrantes antes de } o ]
        limpio = re.sub(r'(?m)\s//[^"\n]*$', "", bloque)
        limpio = re.sub(r",\s*([}\]])", r"\1", limpio)
        return json.loads(limpio)


LOGS = Path(__file__).resolve().parent.parent / "logs"


def _log(titulo, texto):
    """Guarda las últimas respuestas de la IA para poder ver qué falló."""
    try:
        LOGS.mkdir(exist_ok=True)
        f = LOGS / "ia_respuestas.txt"
        previo = f.read_text(encoding="utf-8")[-40000:] if f.exists() else ""
        f.write_text(previo + f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} · {titulo} =====\n{texto}\n",
                     encoding="utf-8")
    except OSError:
        pass


def _pedir_json(sistema, contenido, max_tokens):
    """Llama a Claude y devuelve el JSON. Si viene mal, le enseña el error y le pide que lo corrija una vez."""
    import anthropic
    cliente = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"].strip())
    mensajes = [{"role": "user", "content": contenido}]
    error = None
    for intento in (1, 2):
        resp = cliente.messages.create(model=MODELO, max_tokens=max_tokens, system=sistema, messages=mensajes)
        texto = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        _log(f"intento {intento} · stop_reason={resp.stop_reason}", texto)
        try:
            return _extraer_json(texto)
        except (ValueError, json.JSONDecodeError) as e:
            error = e
            aviso = (f"Tu respuesta no es JSON válido ({e}). "
                     + ("Se cortó por longitud: sé más breve. " if resp.stop_reason == "max_tokens" else "")
                     + "Responde SOLO con el objeto JSON completo y corregido: sin texto alrededor, "
                       "sin comentarios, sin ``` y solo con números en los campos numéricos.")
            mensajes += [{"role": "assistant", "content": texto.strip() or "(respuesta vacía)"},
                         {"role": "user", "content": aviso}]
    raise ValueError(f"La IA no devolvió un JSON válido tras 2 intentos ({error})")


def _hex(v, defecto):
    return v if isinstance(v, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", v) else defecto


def validar(plan, clips, analisis, base=None):
    """Limpia lo que venga de la IA para que nunca rompa el render."""
    base = base or {}
    out = {**base}
    can = analisis.get("cancion")
    n = len(clips)
    orden = [int(i) for i in plan.get("orden_clips", base.get("orden_clips") or []) if str(i).isdigit() and int(i) < n]
    out["orden_clips"] = orden or list(range(n))
    out["rangos_clips"] = [r for r in plan.get("rangos_clips", base.get("rangos_clips")) or []
                           if isinstance(r, dict) and str(r.get("clip", "")).isdigit() and int(r["clip"]) < n]
    out["encuadre"] = plan.get("encuadre") if plan.get("encuadre") in ("llenar", "ajustar") else base.get("encuadre", "llenar")
    out["subtitulos"] = bool(plan.get("subtitulos", base.get("subtitulos", True)))
    ritmo = plan.get("ritmo", base.get("ritmo") or [])
    out["ritmo"] = [r for r in ritmo if isinstance(r, dict)] if isinstance(ritmo, list) else []
    dur = plan.get("duracion", base.get("duracion"))
    try:
        dur = float(dur)
    except (TypeError, ValueError):
        dur = 0
    ini = float(plan.get("inicio_cancion", base.get("inicio_cancion", 0)) or 0)
    if can:
        total = can["duracion"]
        if dur:
            dur = min(dur, total)
            ini = min(max(0.0, ini), total - dur)  # si se sale, adelantamos el inicio
        else:
            ini = min(max(0.0, ini), max(0.0, total - 3))
            dur = total - ini
    out["inicio_cancion"] = round(ini, 2)
    out["duracion"] = round(dur, 2) if dur else 0

    e = {**ESTILO_POR_DEFECTO, **(base.get("estilo") or {}), **(plan.get("estilo") or {})}
    e["preset"] = e["preset"] if e["preset"] in PRESETS else "tiktok"
    e["fuente"] = e["fuente"] if e["fuente"] in FUENTES else "Anton"
    for k in ("color", "resaltado", "borde_color"):
        e[k] = _hex(e[k], ESTILO_POR_DEFECTO[k])
    e["tamano"] = int(min(200, max(30, float(e["tamano"]))))
    e["borde"] = min(15, max(0, float(e["borde"])))
    e["sombra"] = min(10, max(0, float(e["sombra"])))
    e["posicion"] = e["posicion"] if e["posicion"] in ("abajo", "centro", "arriba") else "centro"
    e["animacion"] = e["animacion"] if e["animacion"] in ("pop", "fade", "ninguna") else "pop"
    e["palabras_por_bloque"] = int(min(6, max(1, int(e["palabras_por_bloque"]))))
    e["mayusculas"] = bool(e["mayusculas"])
    out["estilo"] = e
    out["explicacion"] = str(plan.get("explicacion", ""))[:500]
    return out


def plan_automatico(clips, analisis, duracion):
    """Plan sin IA: el tramo más enérgico de la canción y cortes al ritmo."""
    can = analisis.get("cancion")
    plan = {"orden_clips": list(range(len(clips))), "encuadre": "llenar", "subtitulos": True,
            "estilo": dict(ESTILO_POR_DEFECTO)}
    if can:
        dur = float(duracion or min(30, can["duracion"]))
        e = can["energia"]
        ventana = max(1, int(dur))
        if len(e) > ventana:
            # segundos con letra cantada: preferimos tramos con energía Y con letra
            con_letra = [0] * len(e)
            for l in analisis.get("lineas_cancion", []):
                for s in range(int(l["inicio"]), min(len(e), int(l["fin"]) + 1)):
                    con_letra[s] = 1
            hay_letra = any(con_letra)
            sumas = [sum(e[i:i + ventana]) * ((0.4 + sum(con_letra[i:i + ventana]) / ventana) if hay_letra else 1)
                     for i in range(0, len(e) - ventana + 1)]
            ini = max(range(len(sumas)), key=lambda i: sumas[i])
        else:
            ini = 0
        rapido = 2 if can["bpm"] < 110 else 4
        plan.update(inicio_cancion=float(ini), duracion=dur,
                    ritmo=[{"hasta": dur * 0.3, "cada_beats": rapido * 2}, {"hasta": 9999, "cada_beats": rapido}])
    else:
        plan.update(duracion=float(duracion or 0), ritmo=[])
    plan["explicacion"] = "Plan automático (sin IA): tramo con más energía de la canción y cortes al ritmo."
    return plan


SISTEMA_MONTADOR = """Eres el montador de un editor de vídeo para Reels y TikTok.
Ves fotogramas («momentos») de los clips del usuario y la lista de cortes del vídeo final, con la frase
de la canción que suena en cada corte. Cada momento marca dónde EMPIEZA un trozo: el trozo dura lo que
dure su corte a partir de ese instante.

PROHIBIDO usar momentos con créditos, títulos, nombres de actores, logotipos o marcas de agua grandes,
pantallas finales de YouTube («subscribe», «watch more», fichas de vídeos), cartelas o cualquier texto
sobreimpreso. Pon sus ids en "descartar" (aunque no los fueras a usar).

Asigna un momento a cada corte, en orden, para que:
1. Los planos tengan sentido entre sí: continuidad (mismo personaje, acción o ambiente seguidos),
   y una progresión clara (presentación → tensión → clímax al final), no planos sueltos al azar.
2. Cuando la letra de un corte hable de algo que se pueda ver o de una emoción, el plano lo refleje,
   de forma literal o metafórica (p. ej. «ciudad» → calle; «caída» → alguien cayendo; rabia → golpe).
3. Respeta lo que pida el usuario aunque contradiga estas reglas.
4. No repitas un momento salvo que haya más cortes que momentos.
5. Si el vídeo final es vertical, se recorta el centro de la imagen: prefiere momentos con lo
   importante en el centro.

Devuelve SOLO un objeto JSON (sin texto alrededor, sin ```):
{"asignacion": [id del momento para el corte 1, id para el corte 2, ...],
 "descartar": [ids de momentos con texto, créditos o logos],
 "explicacion": "1-2 frases en español contando la idea del montaje"}
La lista "asignacion" debe tener exactamente un id por corte."""


def hay_ia():
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def elegir_momentos(momentos, clips, cortes, peticion, formato, evitar=None):
    """Le enseña a Claude las miniaturas y la letra de cada corte; devuelve (ids por corte, explicación).

    momentos: [{"id", "clip", "t", "img"}]   cortes: [{"corte", "dura", "letra"}]
    """
    import base64
    contenido = [{"type": "text", "text":
                  f"Formato del vídeo final: {formato}. Petición del usuario: {peticion or '(ninguna: que quede atractivo)'}.\n"
                  f"Momentos disponibles ({len(momentos)}):"}]
    for m in momentos:
        nombre = clips[m["clip"]].get("nombre", f"clip {m['clip'] + 1}")
        contenido.append({"type": "text", "text": f"Momento {m['id']} · clip {m['clip'] + 1} «{nombre}» · segundo {m['t']:.1f}"})
        datos = base64.b64encode(open(m["img"], "rb").read()).decode()
        contenido.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": datos}})
    texto = "Cortes del vídeo final, en orden:\n" + json.dumps(cortes, ensure_ascii=False)
    if evitar:
        texto += ("\nEl usuario ha pedido otra combinación: usa momentos distintos de estos siempre que puedas: "
                  + json.dumps(sorted(set(evitar))))
    contenido.append({"type": "text", "text": texto})
    bruto = _pedir_json(SISTEMA_MONTADOR, contenido, 1500)
    descartar = set()
    for x in bruto.get("descartar") or []:
        try:
            descartar.add(int(x))
        except (TypeError, ValueError):
            pass
    validos = {m["id"] for m in momentos} - descartar
    ids = []
    for x in (bruto.get("asignacion") or [])[:len(cortes)]:
        try:
            ids.append(int(x) if int(x) in validos else None)
        except (TypeError, ValueError):
            ids.append(None)
    ids += [None] * (len(cortes) - len(ids))  # los que falten los rellena el selector automático
    return ids, str(bruto.get("explicacion", ""))[:500], sorted(descartar)


def ajustar_a_frases(plan, analisis):
    """Mueve el inicio y el final de la canción para que coincidan con frases de la letra.

    Así el vídeo no empieza con «…rociados con alquitrán» ni acaba en mitad de una palabra.
    El inicio se mueve como mucho 6 s y la duración un 15 % (mínimo 2 s) respecto a lo pedido.
    """
    can = analisis.get("cancion")
    lineas = analisis.get("lineas_cancion") or []
    dur = float(plan.get("duracion") or 0)
    if not can or not lineas or not dur:
        return plan
    total = float(can["duracion"])
    ini = float(plan.get("inicio_cancion") or 0)
    ls = sorted(((float(l["inicio"]), float(l["fin"])) for l in lineas), key=lambda x: x[0])
    # Hueco antes y después de cada frase, sin pisar la frase vecina
    entradas = [(max(ls[k - 1][1] if k else 0.0, i0 - 0.2), i0) for k, (i0, _) in enumerate(ls)]
    salidas = [min(ls[k + 1][0] if k + 1 < len(ls) else total, f + 0.4) for k, (_, f) in enumerate(ls)]
    cerca = [(e, i0) for e, i0 in entradas if abs(i0 - ini) <= 6]
    if cerca:
        ini = max(0.0, min(cerca, key=lambda x: (abs(x[1] - ini), x[1] > ini))[0])
    objetivo = ini + dur
    margen = max(2.0, dur * 0.15)
    finales = [f for f in salidas if f > ini + 3 and abs(f - objetivo) <= margen]
    if finales:
        objetivo = min(finales, key=lambda x: abs(x - (ini + dur)))
    objetivo = min(objetivo, total)
    plan["inicio_cancion"] = round(ini, 2)
    plan["duracion"] = round(max(1.0, objetivo - ini), 2)
    return plan


def planificar(clips, analisis, peticion, formato, duracion, plan_actual=None):
    clave = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not clave:
        if plan_actual:
            return validar(plan_actual, clips, analisis), "sin_ia"
        plan = validar(plan_automatico(clips, analisis, duracion), clips, analisis)
        return validar(ajustar_a_frases(plan, analisis), clips, analisis), "sin_ia"
    try:
        bruto = _pedir_json(SISTEMA, _resumen(clips, analisis, peticion, formato, duracion, plan_actual), 3000)
    except Exception as e:  # noqa: BLE001 - mejor un vídeo automático que un error
        _log("ERROR plan", repr(e))
        if plan_actual:
            raise RuntimeError(f"La IA no pudo aplicar el cambio ({e}). Prueba a escribirlo de otra forma.") from e
        plan = validar(plan_automatico(clips, analisis, duracion), clips, analisis)
        plan = validar(ajustar_a_frases(plan, analisis), clips, analisis)
        plan["explicacion"] = f"La IA falló ({str(e)[:120]}), así que he usado el montaje automático."
        return plan, "sin_ia"
    if duracion and not plan_actual:
        bruto["duracion"] = duracion  # lo que pide el usuario manda
    plan = validar(bruto, clips, analisis, base=plan_actual)
    if not plan_actual or plan.get("inicio_cancion") != plan_actual.get("inicio_cancion"):
        plan = validar(ajustar_a_frases(plan, analisis), clips, analisis, base=plan_actual)
    return plan, "ia"
