"""Convierte los parámetros del plan (ritmo de cortes, orden de clips...) en segmentos concretos."""
import random

MIN_SEG = 0.25


def _puntos_de_corte(plan, analisis, duracion):
    ritmo = plan.get("ritmo") or []
    cancion = analisis.get("cancion")
    if cancion and cancion.get("beats"):
        ini = float(plan.get("inicio_cancion", 0))
        beats = [b - ini for b in cancion["beats"] if ini < b < ini + duracion]
        cortes, contador, ultimo = [0.0], 0, 0.0
        for b in beats:
            contador += 1
            cada = 4
            for tramo in ritmo:
                if b <= float(tramo.get("hasta", 1e9)):
                    cada = int(tramo.get("cada_beats", 4) or 4)
                    break
            if contador >= max(1, cada) and b - ultimo >= MIN_SEG:
                cortes.append(b)
                ultimo, contador = b, 0
        if duracion - cortes[-1] < MIN_SEG and len(cortes) > 1:
            cortes.pop()
        return cortes + [duracion]

    # Sin canción: cortes cada N segundos si se pidió, si no un corte por clip
    cada_s = next((float(t["cada_segundos"]) for t in ritmo if t.get("cada_segundos")), None)
    if cada_s:
        n = max(1, int(duracion // cada_s))
        return [round(i * cada_s, 3) for i in range(n)] + [duracion]
    return None


def _muestra_mala(luz, contraste):
    """Negro, fundido, cartela plana o pantallazo blanco: no queremos que salga."""
    return (luz < 12 or (luz < 22 and contraste < 14)
            or (luz > 215 and contraste < 25) or contraste < 6)


class _Selector:
    """Elige de dónde sacar cada trozo de un clip usando su análisis (media.analizar_tramos).

    Prefiere planos con contraste y movimiento, evita negros y cartelas, castiga
    el principio y el final del clip (intros, logos, créditos) y no repite metraje.
    """

    def __init__(self, clip, rnd):
        tr = clip.get("tramos") or {}
        self.T = tr.get("t") or []
        self.dur = float(clip.get("duracion") or 0)
        self.ok = len(self.T) >= 2 and self.dur > 0
        self.cands, self.usados = [], []
        if not self.ok:
            return
        L, C, M = tr["luz"], tr["contraste"], tr["mov"]
        # Los vídeos de YouTube suelen acabar con 20-30 s de pantalla final (créditos, «suscríbete»,
        # fichas de actores): la cola del clip no se usa nunca.
        self.cola = self.dur - min(30.0, self.dur * 0.15)
        vetados = clip.get("vetados") or []  # momentos que la IA vio con texto/créditos/logos
        cartela = tr.get("cartela") or [False] * len(self.T)
        self.malo = [_muestra_mala(L[k], C[k]) or cartela[k] or t >= self.cola
                     or any(abs(t + 0.08 - v) < 0.2 for v in vetados)
                     for k, t in enumerate(self.T)]
        for k, t in enumerate(self.T):
            if self.malo[k]:
                continue
            mov = max(M[k], M[k + 1] if k + 1 < len(M) else 0)
            puntos = min(C[k], 70) / 70 + min(mov, 80) / 80
            if L[k] < 30:
                puntos *= 0.6  # muy oscuro: vale, pero mejor otra cosa
            if t < self.dur * 0.04:
                puntos *= 0.4  # intros
            puntos *= 1 + rnd.uniform(-0.25, 0.25)  # «Otra combinación de trozos» cambia la elección
            self.cands.append((puntos, round(t + 0.08, 3)))
        self.cands.sort(reverse=True)

    def libre(self, t, d):
        """¿Se puede usar [t, t+d] sin salirse, sin negros dentro y sin repetir metraje?"""
        if t < 0 or t + d > self.dur - 0.05 or (self.ok and t + d > self.cola):
            return False
        if any(t < b + 0.5 and t + d > a - 0.5 for a, b in self.usados):
            return False
        if self.ok and any(self.malo[k] for k, tk in enumerate(self.T) if t < tk < t + d):
            return False
        return True

    def reservar(self, t, d):
        self.usados.append((t, t + d))

    def elegir(self, d):
        for i, (_, t) in enumerate(self.cands):
            if self.libre(t, d):
                self.reservar(t, d)
                self.cands.pop(i)
                return t
        return None


def candidatos_momentos(clips, max_total=40, separacion=3.0):
    """Mejores momentos de cada clip (para enseñárselos a la IA), ordenados por clip y tiempo."""
    utiles = [i for i, c in enumerate(clips) if (c.get("tramos") or {}).get("t")]
    if not utiles:
        return []
    por_clip = max(4, min(12, max_total // len(utiles)))
    out = []
    for i in utiles:
        sel = _Selector(clips[i], random.Random(0))
        elegidos = []
        for _, t in sel.cands:  # ya van de mejor a peor
            if all(abs(t - e) >= separacion for e in elegidos):
                elegidos.append(t)
            if len(elegidos) >= por_clip:
                break
        out += [{"clip": i, "t": t} for t in sorted(elegidos)]
    for n, m in enumerate(out):
        m["id"] = n + 1
    return out


def _orden_y_rangos(plan, clips):
    orden = [i for i in plan.get("orden_clips") or range(len(clips)) if 0 <= i < len(clips)]
    if not orden:
        orden = list(range(len(clips)))
    rangos = {int(r["clip"]): r for r in plan.get("rangos_clips") or [] if "clip" in r}

    def rango(i):
        r = rangos.get(i, {})
        a = max(0.0, float(r.get("desde", 0)))
        b = min(clips[i]["duracion"], float(r.get("hasta", clips[i]["duracion"])))
        return (a, b) if b - a > 0.2 else (0.0, clips[i]["duracion"])

    return orden, rangos, rango


def cortes_del_plan(plan, clips, analisis):
    """Fija plan["duracion"] y devuelve los puntos de corte (o None si van clips enteros)."""
    orden, _, rango = _orden_y_rangos(plan, clips)
    duracion = float(plan.get("duracion") or 0)
    if not duracion:
        cancion = analisis.get("cancion")
        duracion = (cancion["duracion"] - float(plan.get("inicio_cancion", 0))) if cancion \
            else sum(rango(i)[1] - rango(i)[0] for i in orden)
    duracion = max(1.0, duracion)
    plan["duracion"] = round(duracion, 3)
    return _puntos_de_corte(plan, analisis, duracion)


def construir_segmentos(plan, clips, analisis):
    orden, rangos, rango = _orden_y_rangos(plan, clips)
    cortes = cortes_del_plan(plan, clips, analisis)
    duracion = plan["duracion"]
    if cortes is None:  # clips enteros, uno detrás de otro
        segs, t = [], 0.0
        while t < duracion - 0.05:
            for i in orden:
                a, b = rango(i)
                d = min(b - a, duracion - t)
                if d <= 0.05:
                    break
                segs.append({"clip": i, "entrada": round(a, 3), "inicio": round(t, 3), "fin": round(t + d, 3)})
                t += d
            if not segs:
                break
        return segs

    rnd = random.Random(plan.get("semilla", 7))
    pos = {i: rango(i)[0] for i in orden}
    # Solo elegimos trozos «inteligentes» en los clips sin rango fijado (por la IA o a mano)
    selectores = {i: _Selector(clips[i], rnd) for i in orden if i not in rangos}
    # Momentos que eligió la IA viendo las imágenes: uno por corte (si cuadra con los cortes actuales)
    asignacion = plan.get("asignacion") or []
    if len(asignacion) != len(cortes) - 1:
        asignacion = []
    vistos = {i: selectores.get(i) or _Selector(clips[i], rnd) for i in range(len(clips))}
    segs = []
    k = 0
    for n, (a, b) in enumerate(zip(cortes[:-1], cortes[1:])):
        d = b - a
        asg = asignacion[n] if asignacion else None
        if asg and 0 <= int(asg.get("clip", -1)) < len(clips):
            i, t = int(asg["clip"]), float(asg.get("t", 0))
            if vistos[i].libre(t, d):
                vistos[i].reservar(t, d)
                segs.append({"clip": i, "entrada": round(t, 3), "inicio": round(a, 3), "fin": round(b, 3)})
                continue
        # siguiente clip en orden que tenga metraje suficiente
        elegido, vel = None, 1.0
        for intento in range(len(orden)):
            i = orden[(k + intento) % len(orden)]
            ra, rb = rango(i)
            if rb - ra >= d:
                elegido = i
                k = k + intento + 1
                break
        if elegido is None:  # ningún clip es tan largo: ralentizamos el más largo
            elegido = max(orden, key=lambda i: rango(i)[1] - rango(i)[0])
            ra, rb = rango(elegido)
            vel = max(0.5, (rb - ra) / d)
            k += 1
        ra, rb = rango(elegido)
        necesario = d * vel
        sel = selectores.get(elegido)
        entrada = sel.elegir(necesario) if (sel and sel.ok and vel == 1.0) else None
        if entrada is None:
            if pos[elegido] + necesario > rb:
                pos[elegido] = ra
            entrada = pos[elegido]
            # avanzamos y saltamos un poco para no repetir siempre el mismo trozo
            pos[elegido] += necesario + rnd.uniform(0, 0.4) * necesario
        seg = {"clip": elegido, "entrada": round(entrada, 3), "inicio": round(a, 3), "fin": round(b, 3)}
        if vel != 1.0:
            seg["velocidad"] = round(vel, 3)
        segs.append(seg)
    return segs
