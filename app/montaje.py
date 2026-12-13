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
        self.malo = [_muestra_mala(L[k], C[k]) for k in range(len(self.T))]
        for k, t in enumerate(self.T):
            if self.malo[k]:
                continue
            mov = max(M[k], M[k + 1] if k + 1 < len(M) else 0)
            puntos = min(C[k], 70) / 70 + min(mov, 80) / 80
            if L[k] < 30:
                puntos *= 0.6  # muy oscuro: vale, pero mejor otra cosa
            if t < self.dur * 0.04 or t > self.dur * 0.94:
                puntos *= 0.4  # intros y créditos
            puntos *= 1 + rnd.uniform(-0.25, 0.25)  # «Otra combinación de trozos» cambia la elección
            self.cands.append((puntos, round(t + 0.08, 3)))
        self.cands.sort(reverse=True)

    def elegir(self, d):
        for i, (_, t) in enumerate(self.cands):
            if t + d > self.dur - 0.05:
                continue
            if any(t < b + 0.5 and t + d > a - 0.5 for a, b in self.usados):
                continue
            if any(self.malo[k] for k, tk in enumerate(self.T) if t < tk < t + d):
                continue
            self.usados.append((t, t + d))
            self.cands.pop(i)
            return t
        return None


def construir_segmentos(plan, clips, analisis):
    orden = [i for i in plan.get("orden_clips") or range(len(clips)) if 0 <= i < len(clips)]
    if not orden:
        orden = list(range(len(clips)))
    rangos = {int(r["clip"]): r for r in plan.get("rangos_clips") or [] if "clip" in r}

    def rango(i):
        r = rangos.get(i, {})
        a = max(0.0, float(r.get("desde", 0)))
        b = min(clips[i]["duracion"], float(r.get("hasta", clips[i]["duracion"])))
        return (a, b) if b - a > 0.2 else (0.0, clips[i]["duracion"])

    duracion = float(plan.get("duracion") or 0)
    if not duracion:
        cancion = analisis.get("cancion")
        duracion = (cancion["duracion"] - float(plan.get("inicio_cancion", 0))) if cancion \
            else sum(rango(i)[1] - rango(i)[0] for i in orden)
    duracion = max(1.0, duracion)
    plan["duracion"] = round(duracion, 3)

    cortes = _puntos_de_corte(plan, analisis, duracion)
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
    segs = []
    k = 0
    for a, b in zip(cortes[:-1], cortes[1:]):
        d = b - a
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
