"""
Simulación de Red Ad-Hoc con BATMAN REAL — Rescate en Edificio Colapsado
========================================================================

Diferencia clave con simulacion_mesh_v3.py:

    Esta simulación NO reimplementa BATMAN. Importa y ejecuta el MISMO
    código de protocolo que corre en los dispositivos físicos:

        from batman_node import BatmanRouter, FaultManager, PeerInfo

    Lo único que se simula es el MEDIO RADIO (la capa que en los
    dispositivos reales son sockets UDP broadcast). En vez de enviar
    paquetes por la tarjeta Wi-Fi, un objeto RadioMedium entrega los
    OGM/beacons entre nodos según la distancia, con pérdida de paquetes
    dependiente de la distancia y del piso. Así la calidad de enlace y
    el TQ (Transmit Quality) de BATMAN emergen solos de la geometría,
    igual que en la realidad.

    => El enrutamiento, la detección de fallos y la reconvergencia que
       se ven en pantalla son producidos por el código real, no por una
       maqueta.

Escenario
---------
Un edificio de 3 pisos colapsa. Todos los celulares forman una red
ad-hoc. Hay dos tipos de nodo, ambos participantes reales de la malla:

  * Rescatistas (R) : emiten "Hola, soy el rescatista Rx", propagan OGMs
                       BATMAN, y mandan un heartbeat "estoy bien" cada
                       cierto tiempo. Si un rescatista pasa más de
                       TIMEOUT segundos sin que los demás lo oigan, el
                       FaultManager real lo marca como caído (alerta).
  * Supervivientes (S): su celular también es un nodo de la malla
                       (emite OGMs, por eso es enrutable) y manda un
                       beacon "AYUDA". Un rescatista lo "encuentra" al
                       acercarse físicamente; ese hallazgo se propaga
                       por la red dentro del propio OGM del rescatista.

Controles (modo gráfico)
------------------------
    ESPACIO   pausa / reanuda
    TAB       seleccionar el siguiente nodo (panel derecho)
    1..9      seleccionar rescatista por número
    F         provocar caída del nodo seleccionado
    G         recuperar (revivir) el nodo seleccionado
    S         siguiente escenario (reinicia)
    + / -     subir / bajar el rango de radio
    [ / ]     bajar / subir la pérdida de paquetes
    A         generar y guardar la figura de ANÁLISIS
    R         reiniciar el escenario actual
    Q         salir (al salir también se guarda el análisis)

Uso
---
    # Modo gráfico interactivo:
    python simulacion_batman_real.py
    python simulacion_batman_real.py --escenario particion

    # Modo headless (sin ventana): corre N segundos y guarda el análisis:
    python simulacion_batman_real.py --headless --duracion 240 \
           --escenario rescatista_perdido

Escenarios disponibles:
    base, colapso_progresivo, particion, rescatista_perdido, denso
"""

import argparse
import math
import os
import random
import sys
import time
from collections import defaultdict

# ── Resolver argumentos ANTES de importar matplotlib para elegir backend ───
_pre = argparse.ArgumentParser(add_help=False)
_pre.add_argument('--headless', action='store_true')
_known, _ = _pre.parse_known_args()

import matplotlib
if _known.headless:
    matplotlib.use('Agg')          # sin ventana, sólo guarda PNG
matplotlib.rcParams['toolbar'] = 'None'
# Desactivar los atajos de teclado por defecto de matplotlib (f =
# pantalla completa, s = guardar, g = grilla, q = salir, etc.) para
# que NO choquen con nuestros controles (F caer nodo, S escenario...).
for _k in list(matplotlib.rcParams):
    if _k.startswith('keymap.'):
        matplotlib.rcParams[_k] = []
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import matplotlib.animation as animation
from matplotlib.patches import FancyBboxPatch
from matplotlib.lines import Line2D
import numpy as np

# ── Importar el CÓDIGO REAL del protocolo ──────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import batman_node as bn
from batman_node import BatmanRouter, FaultManager, PeerInfo  # noqa: F401


# ══════════════════════════════════════════════════════════════════════════
#  PARÁMETROS (todos modificables por CLI o en caliente)
# ══════════════════════════════════════════════════════════════════════════

# Edificio
ANCHO  = 40.0
ALTO   = 30.0
PISO_H = 10.0
N_PISOS = 3
STAIR_XY = (20.0, 15.0)   # hueco de escalera (presente en todos los pisos)

# Tiempo de simulación
DT = 0.5  # segundos de tiempo simulado por paso

# Radio / medio (valores por defecto; el escenario y el CLI los ajustan)
DEFAULTS = dict(
    rango_comm=16.0,     # m: alcance máximo de radio
    perdida_base=0.02,   # prob. de pérdida incluso a 0 m
    falloff=0.85,        # cuánto degrada la fiabilidad con la distancia
    floor_atten=0.55,    # factor de atenuación extra por piso de diferencia
    timeout=30.0,        # s sin señal de un compañero -> caído (regla pedida)
    beacon_cada=2.0,     # s entre beacons de identificación
    batman_cada=4.0,     # s entre OGMs propios (BATMAN)
    heartbeat_cada=8.0,  # s entre "estoy bien" de un rescatista
    ttl=bn.BATMAN_TTL,   # saltos máximos de un OGM (del código real)
    battery_drain=0.030,      # % por segundo (rescatistas)
    battery_drain_surv=0.012, # % por segundo (celular de superviviente)
    rango_deteccion=7.0, # m: contacto físico con un superviviente
    move_speed=0.32,     # m por paso de un rescatista
)

# Colores
C_RESC   = ["#378ADD", "#1D9E75", "#9B59B6", "#E8A838",
            "#2E86C1", "#16A085", "#8E44AD", "#D4AC0D"]
C_SURV   = "#E24B4A"
C_SURV_OK = "#1D9E75"
C_DEAD   = "#8C8B85"
C_ALERT  = "#C0392B"
C_OGM    = "#F0A500"
C_BCN    = "#5DADE2"
C_HB     = "#27AE60"
C_HELP   = "#E74C3C"
C_BG     = "#F8F7F4"
C_WALL   = "#D3D1C7"
C_FLOOR  = "#E8E6E0"


# ══════════════════════════════════════════════════════════════════════════
#  MEDIO RADIO SIMULADO  (reemplaza los sockets UDP broadcast reales)
# ══════════════════════════════════════════════════════════════════════════
class RadioMedium:
    """
    Único componente "no real": entrega los mensajes broadcast entre
    nodos según la distancia 3D y el piso. La pérdida de paquetes hace
    que la calidad de enlace y el TQ de BATMAN se comporten como en la
    realidad.  Lleva la cuenta de paquetes intentados/entregados para
    el análisis posterior.
    """

    def __init__(self, sim, cfg):
        self.sim = sim
        self.cfg = cfg
        self.attempted = 0      # acumulado total
        self.delivered = 0
        self._step_attempt = 0  # contadores del paso actual
        self._step_deliver = 0
        self.packets_visual = []  # animación

    def reset_step_counters(self):
        self._step_attempt = 0
        self._step_deliver = 0

    def reliability(self, a, b):
        """Probabilidad de que un paquete de a llegue a b (0 si fuera de rango)."""
        d = a.dist_to(b)
        rango = self.cfg['rango_comm']
        if d > rango:
            return 0.0
        # fiabilidad cae con la distancia normalizada
        rel = 1.0 - self.cfg['falloff'] * (d / rango)
        rel -= self.cfg['perdida_base']
        # atenuación adicional si están en pisos distintos
        df = abs(a.piso - b.piso)
        if df:
            rel *= self.cfg['floor_atten'] ** df
        return max(0.0, min(1.0, rel))

    def broadcast(self, sender, msg, visual_color=None):
        """
        Difunde msg a todos los nodos vivos en rango (como un broadcast
        UDP en la red ad-hoc real). Devuelve la lista de receptores que
        sí recibieron el paquete.
        """
        recibidos = []
        for node in self.sim.nodes.values():
            if node is sender or not node.alive:
                continue
            rel = self.reliability(sender, node)
            if rel <= 0.0:
                continue
            self.attempted += 1
            self._step_attempt += 1
            if random.random() <= rel:
                self.delivered += 1
                self._step_deliver += 1
                recibidos.append(node)
                node._inbox.append((dict(msg), sender.ip))
        if recibidos and visual_color:
            for r in recibidos:
                self.packets_visual.append(
                    _Packet(sender.x, sender.y, r.x, r.y, visual_color))
        return recibidos


class _Packet:
    """Paquete sólo para la animación (no afecta al protocolo)."""
    __slots__ = ('x', 'y', 'tx', 'ty', 'color', 'age', 'life')

    def __init__(self, x, y, tx, ty, color):
        self.x, self.y, self.tx, self.ty = x, y, tx, ty
        self.color = color
        self.age = 0.0
        self.life = 1.4

    @property
    def progress(self):
        return min(self.age / self.life, 1.0)

    @property
    def pos(self):
        t = self.progress
        return (self.x + (self.tx - self.x) * t,
                self.y + (self.ty - self.y) * t)


# ══════════════════════════════════════════════════════════════════════════
#  NODO SIMULADO  (envuelve el BatmanRouter / FaultManager REALES)
# ══════════════════════════════════════════════════════════════════════════
class SimNode:
    """
    Un dispositivo de la malla. Toda la lógica de enrutamiento y de
    detección de fallos es de batman_node.py (código real). Esta clase
    sólo aporta: posición física, batería, movilidad y el reemplazo de
    los sockets por el RadioMedium.
    """

    def __init__(self, nid, role, x, y, piso, sim):
        self.id = nid
        self.role = role            # 'R' (rescatista) o 'S' (superviviente)
        self.x, self.y, self.piso = x, y, piso
        self.sim = sim
        self.alive = True
        self.battery = 100.0
        self.ip = f"10.0.0.{nid}"

        # ── Estado del protocolo: clases REALES ──
        self.router = BatmanRouter(nid)
        self.fault = FaultManager(nid)

        self._ogm_seq = 0
        self._inbox = []            # (msg, from_ip) entregados por el medio

        # temporizadores escalonados
        self.t_beacon = -random.uniform(0, DEFAULTS['beacon_cada'])
        self.t_ogm = -random.uniform(0, DEFAULTS['batman_cada'])
        self.t_hb = -random.uniform(0, DEFAULTS['heartbeat_cada'])
        self.t_fault = 0.0
        self._last_floor = -10.0   # último cambio de piso (escalera)

        # supervivientes que ESTE nodo encontró físicamente
        self.my_survivors = []
        self.history = []
        self.last_msg = ""          # último texto humano emitido (para UI)

    # ── etiqueta legible (R1, S2, ...) ──
    @property
    def label(self):
        return f"{self.role}{self.sim.local_index[self.id]}"

    def color(self):
        if not self.alive:
            return C_DEAD
        if self.role == 'S':
            return C_SURV_OK if self.id in self.sim.found_ids else C_SURV
        return C_RESC[(self.sim.local_index[self.id] - 1) % len(C_RESC)]

    def dist_to(self, other):
        dz = (self.piso - other.piso) * PISO_H
        return math.sqrt((self.x - other.x) ** 2 +
                         (self.y - other.y) ** 2 + dz ** 2)

    def dist_xy(self, x, y, piso):
        dz = (self.piso - piso) * PISO_H
        return math.sqrt((self.x - x) ** 2 + (self.y - y) ** 2 + dz ** 2)

    # ── construir el dict OGM EXACTAMENTE como batman_node._ogm_tx ──
    def _make_ogm(self):
        self._ogm_seq += 1
        return {
            'type': 'OGM', 'origin_id': self.id, 'seq': self._ogm_seq,
            'ttl': self.sim.cfg['ttl'], 'path': [self.id],
            'battery': self.battery, 'load': 0,
            'reputation': 1.0, 'tq': 1.0,
            'survivors': list(self.my_survivors),
            'alerts': list(self.fault.failed),
            'ts': self.sim.t,
        }

    def _make_bcn(self, texto):
        return {
            'type': 'BCN', 'node_id': self.id, 'battery': self.battery,
            'load': 0, 'rep': 1.0, 'role': self.role,
            'msg': texto, 'ts': self.sim.t,
        }

    # ── un paso de tiempo ──
    def tick(self, now):
        if not self.alive:
            return
        drain = (self.sim.cfg['battery_drain'] if self.role == 'R'
                 else self.sim.cfg['battery_drain_surv'])
        self.battery = max(0.0, self.battery - drain * DT)
        if self.battery <= 0:
            self.alive = False
            self.sim.event('FAIL', f"{self.label} sin batería")
            self.sim.log(f"{self.label} se quedó sin batería", "error")
            return

        # 1) procesar lo que llegó por el medio (mimetiza _handle_bcast)
        self._drain_inbox(now)

        # 2) beacon de identificación
        if now - self.t_beacon >= self.sim.cfg['beacon_cada']:
            self.t_beacon = now
            if self.role == 'R':
                txt = f"Hola, soy el rescatista {self.label}"
            else:
                txt = f"AYUDA, soy superviviente {self.label}"
            self.last_msg = txt
            self.sim.medium.broadcast(self, self._make_bcn(txt), C_BCN)

        # 3) heartbeat "estoy bien" (sólo rescatistas)
        if self.role == 'R' and now - self.t_hb >= self.sim.cfg['heartbeat_cada']:
            self.t_hb = now
            self.sim.medium.broadcast(
                self, self._make_bcn("estoy bien"), C_HB)

        # 4) OGM BATMAN propio (todos los nodos, incl. supervivientes)
        if now - self.t_ogm >= self.sim.cfg['batman_cada']:
            self.t_ogm = now
            self.sim.medium.broadcast(self, self._make_ogm(), C_OGM)

        # 5) vigilancia de fallos con el FaultManager REAL.
        #    La regla pedida es rescatista↔rescatista: sólo vigilamos a
        #    los pares que son rescatistas.
        if now - self.t_fault >= 5.0 and self.role == 'R':
            self.t_fault = now
            peers = [p for p in self.router.peers.values()
                     if self.sim.is_rescuer(p.node_id)]
            nuevos = self.fault.check(peers, now)
            for fid in nuevos:
                self.router.mark_alert(fid)
                lbl = self.sim.label_of(fid)
                self.sim.event('ALERT_ON', f"{self.label} no oye a {lbl}")
                self.sim.log(
                    f"⚠ {self.label}: sin señal de {lbl} > "
                    f"{self.sim.cfg['timeout']:.0f}s — ¿necesita ayuda?",
                    "error")

    def _drain_inbox(self, now):
        """Procesa los mensajes entregados por el medio.

        Réplica fiel de MeshNode._handle_bcast de batman_node.py:
        usa router.receive_ogm(), reenvía si es nuevo y ttl>1, y
        actualiza/recupera pares con los beacons.
        """
        inbox, self._inbox = self._inbox, []
        for msg, from_ip in inbox:
            mt = msg.get('type')
            # guard del código real (_bcast_rx): ignorar todo lo que
            # tenga como origen este mismo nodo (p.ej. un OGM propio que
            # volvió reenviado por un vecino).
            src = msg.get('node_id') or msg.get('origin_id')
            if src == self.id:
                continue

            if mt == 'BCN':
                nid = msg['node_id']
                with self.router._lock:
                    if nid not in self.router.peers:
                        self.router.peers[nid] = PeerInfo(
                            node_id=nid, ip=from_ip, last_seen=now)
                    p = self.router.peers[nid]
                    p.last_seen = now
                    p.ip = from_ip
                    p.battery = msg.get('battery', 100.0)
                    p.load = msg.get('load', 0)
                    p.reputation = msg.get('rep', 1.0)
                    if p.in_alert:
                        p.in_alert = False
                # sólo es una "recuperación" real si ESTE nodo lo había
                # marcado como caído con su FaultManager
                genuino = nid in self.fault.failed
                self.fault.recover(nid, now)
                if genuino and self.role == 'R' and \
                        self.sim.is_rescuer(nid):
                    lbl = self.sim.label_of(nid)
                    self.sim.event('ALERT_OFF',
                                   f"{self.label} recuperó señal de {lbl}")
                    self.sim.log(
                        f"{self.label}: señal de {lbl} recuperada", "ok")

            elif mt == 'OGM':
                is_new = self.router.receive_ogm(msg, from_ip, now)
                if is_new and msg.get('ttl', 0) > 1:
                    fwd = dict(msg)
                    fwd['ttl'] = msg['ttl'] - 1
                    fwd['path'] = msg['path'] + [self.id]
                    fwd['tq'] = msg.get('tq', 1.0) * \
                        self.router.link_quality(from_ip)
                    self.sim.medium.broadcast(self, fwd, C_OGM)
                # aprender supervivientes hallados que viajan en el OGM
                for sid in msg.get('survivors', []):
                    self.sim.register_found(sid, msg['origin_id'])
                for aid in msg.get('alerts', []):
                    self.router.mark_alert(aid)

    # ── movilidad ──
    def move(self, now):
        if not self.alive:
            return

        if self.role == 'S':
            # supervivientes atrapados: micro-movimiento
            self.x += random.gauss(0, 0.05)
            self.y += random.gauss(0, 0.05)
        elif self is self.sim.wanderer and now < self.sim.wander_until:
            # escenario "rescatista_perdido": se aleja hacia una esquina
            tx, ty = 38.0, 2.0
            self._step_towards(tx, ty)
        else:
            # rescatista: ir al superviviente no hallado más cercano,
            # bajando/subiendo de piso por el hueco de la escalera.
            objetivos = [s for s in self.sim.nodes.values()
                         if s.role == 'S' and s.id not in self.sim.found_ids]
            if objetivos:
                tgt = min(objetivos,
                          key=lambda s: self.dist_xy(s.x, s.y, s.piso))
                if tgt.piso != self.piso:
                    sx, sy = STAIR_XY
                    if math.hypot(self.x - sx, self.y - sy) > 2.5:
                        self._step_towards(sx, sy)   # ir a la escalera
                    elif now - self._last_floor >= 6.0:
                        self.piso += (1 if tgt.piso > self.piso else -1)
                        self._last_floor = now       # subir/bajar un piso
                else:
                    self._step_towards(tgt.x, tgt.y)
            else:
                self.x += random.gauss(0, 0.16)
                self.y += random.gauss(0, 0.16)

        self.x = max(1.0, min(ANCHO - 1.0, self.x))
        self.y = max(1.0, min(ALTO - 1.0, self.y))
        self.history.append((self.x, self.y))
        if len(self.history) > 80:
            self.history.pop(0)

    def _step_towards(self, tx, ty):
        dx, dy = tx - self.x, ty - self.y
        d = max(math.hypot(dx, dy), 0.01)
        sp = self.sim.cfg['move_speed']
        self.x += (dx / d) * sp + random.gauss(0, 0.10)
        self.y += (dy / d) * sp + random.gauss(0, 0.10)


# ══════════════════════════════════════════════════════════════════════════
#  REGISTRADOR DE MÉTRICAS  (para el análisis posterior)
# ══════════════════════════════════════════════════════════════════════════
class Recorder:
    def __init__(self):
        self.t = []
        self.alive_R = []
        self.alive_S = []
        self.comp_R = []            # componentes de la malla de rescatistas
        self.surv_reach = []        # supervivientes alcanzables por la malla
        self.avg_tq = []
        self.avg_hops = []
        self.max_silence = []       # s máx que un rescatista lleva sin ser oído
        self.deliver_ratio = []     # entregados/intentados en el paso
        self.alerts_active = []
        self.found_cum = []
        self.events = []            # (t, tipo, texto)

    def event(self, t, tipo, texto):
        self.events.append((t, tipo, texto))

    def sample(self, sim, medium):
        self.t.append(sim.t)
        rescuers = [n for n in sim.nodes.values() if n.role == 'R']
        survs = [n for n in sim.nodes.values() if n.role == 'S']
        self.alive_R.append(sum(1 for n in rescuers if n.alive))
        self.alive_S.append(sum(1 for n in survs if n.alive))
        self.comp_R.append(sim.rescuer_components())
        self.surv_reach.append(sim.survivors_in_mesh())

        tqs, hops = [], []
        for n in rescuers:
            if not n.alive:
                continue
            with n.router._lock:
                for r in n.router.routes.values():
                    tqs.append(r.tq)
                    hops.append(r.hops)
        self.avg_tq.append(sum(tqs) / len(tqs) if tqs else 0.0)
        self.avg_hops.append(sum(hops) / len(hops) if hops else 0.0)

        # cuánto lleva el rescatista más "callado" sin que otro lo oiga
        sil = 0.0
        for n in rescuers:
            if not n.alive:
                continue
            for m in rescuers:
                if m is n or not m.alive:
                    continue
                p = m.router.peers.get(n.id)
                if p is not None:
                    sil = max(sil, sim.t - p.last_seen)
        self.max_silence.append(sil)

        at, dl = medium._step_attempt, medium._step_deliver
        self.deliver_ratio.append(dl / at if at else 1.0)

        self.alerts_active.append(sum(
            1 for n in rescuers if n.alive
            for p in n.router.peers.values() if p.in_alert))
        self.found_cum.append(len(sim.found_ids))


# ══════════════════════════════════════════════════════════════════════════
#  SIMULACIÓN
# ══════════════════════════════════════════════════════════════════════════
SCENARIOS = ['base', 'colapso_progresivo', 'particion',
             'rescatista_perdido', 'denso']


class Simulation:
    def __init__(self, escenario='base', cfg=None):
        self.escenario = escenario
        self.cfg = dict(DEFAULTS)
        if cfg:
            self.cfg.update(cfg)
        self._build_world()

    # ── construir el mundo según el escenario ──
    def _build_world(self):
        # aplicar el timeout pedido al CÓDIGO REAL (lo lee PeerInfo.is_lost
        # y FaultManager.check desde el espacio de nombres de batman_node)
        bn.TIMEOUT_ALERT = self.cfg['timeout']

        self.t = 0.0
        self.paused = False
        self.nodes = {}
        self.local_index = {}     # id global -> índice local por rol (1..n)
        self.found_ids = set()    # ids de supervivientes ya hallados
        self.found_by = {}
        self.log_lines = []
        self.recorder = Recorder()
        self.medium = RadioMedium(self, self.cfg)
        self.wanderer = None
        self.wander_until = -1.0
        self._prev_components = 1
        self._last_part_evt = -100.0

        # El equipo de rescate ENTRA junto (1 sola componente) y se va
        # abriendo: así se ve a BATMAN estirarse, hacer multi-salto,
        # partirse y reconverger. Los supervivientes empiezan lejos.
        esc = self.escenario
        if esc == 'base':
            R = [(1, 7, 27, 3), (2, 11, 27, 3), (3, 9, 24, 3), (4, 13, 25, 3)]
            S = [(101, 34, 3, 1), (102, 5, 5, 1), (103, 33, 15, 2)]
        elif esc == 'colapso_progresivo':
            R = [(1, 7, 27, 3), (2, 11, 27, 3), (3, 9, 24, 3), (4, 13, 25, 3)]
            S = [(101, 34, 3, 1), (102, 5, 5, 1), (103, 33, 15, 2)]
            self.cfg['battery_drain'] = 0.45   # baterías caen rápido
        elif esc == 'particion':
            # dos equipos lejos; sólo se unen si un rescatista hace puente
            R = [(1, 6, 27, 3), (2, 9, 24, 3), (3, 34, 5, 1), (4, 31, 4, 1)]
            S = [(101, 5, 19, 3), (102, 37, 12, 1), (103, 20, 15, 2)]
            self.cfg['rango_comm'] = 11.0
        elif esc == 'rescatista_perdido':
            R = [(1, 7, 27, 3), (2, 11, 27, 3), (3, 9, 24, 3), (4, 13, 25, 3)]
            S = [(101, 34, 3, 1), (102, 5, 5, 1), (103, 33, 15, 2)]
        elif esc == 'denso':
            R = [(1, 6, 27, 3), (2, 11, 27, 3), (3, 16, 26, 3),
                 (4, 9, 24, 3), (5, 14, 23, 3), (6, 8, 20, 3),
                 (7, 13, 19, 3), (8, 11, 16, 3)]
            S = [(101, 4, 4, 1), (102, 36, 4, 1), (103, 35, 26, 3),
                 (104, 33, 14, 2), (105, 6, 13, 2), (106, 20, 4, 1)]
        else:
            raise ValueError(f"Escenario desconocido: {esc}")

        ri = si = 0
        for nid, x, y, p in R:
            ri += 1
            n = SimNode(nid, 'R', float(x), float(y), p, self)
            self.local_index[nid] = ri
            self.nodes[nid] = n
        for nid, x, y, p in S:
            si += 1
            n = SimNode(nid, 'S', float(x), float(y), p, self)
            self.local_index[nid] = si
            self.nodes[nid] = n

        if esc == 'colapso_progresivo':
            # baterías escalonadas -> los rescatistas caen uno a uno y
            # se ve a BATMAN reconvergiendo tras cada pérdida
            for nid, bat in [(1, 100.0), (2, 78.0), (3, 56.0), (4, 38.0)]:
                self.nodes[nid].battery = bat
            self.log("Escenario: baterías desiguales; los rescatistas "
                     "caerán de forma escalonada.", "warn")

        if esc == 'rescatista_perdido':
            # el rescatista 4 se interna lejos entre t=20 y t=80
            self.wanderer = self.nodes[4]
            self.wander_until = 80.0
            self.log("Escenario: el rescatista R4 se internará lejos "
                     "(t=20..80) y dejará de dar señal.", "warn")

        self.log(f"Escenario '{esc}' iniciado · {ri} rescatistas, "
                 f"{si} supervivientes · timeout={self.cfg['timeout']:.0f}s",
                 "info")
        self.log("Protocolo BATMAN: clases reales de batman_node.py "
                 "(BatmanRouter + FaultManager).", "info")

    # ── utilidades ──
    def label_of(self, nid):
        n = self.nodes.get(nid)
        return n.label if n else f"?{nid}"

    def is_rescuer(self, nid):
        n = self.nodes.get(nid)
        return bool(n and n.role == 'R')

    def register_found(self, sid, by_id):
        if sid in self.nodes and self.nodes[sid].role == 'S' \
                and sid not in self.found_ids:
            self.found_ids.add(sid)
            self.found_by[sid] = by_id
            self.event('FOUND',
                       f"{self.label_of(sid)} hallado por "
                       f"{self.label_of(by_id)}")
            self.log(f"Superviviente {self.label_of(sid)} hallado por "
                     f"{self.label_of(by_id)} — propagado por OGM", "ok")

    def _union_find(self):
        """Union-find sobre TODOS los nodos vivos según los enlaces de
        radio utilizables. Devuelve (nodos_vivos, función find, idx)."""
        alive = [n for n in self.nodes.values() if n.alive]
        idx = {n.id: i for i, n in enumerate(alive)}
        parent = list(range(len(alive)))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        for i, a in enumerate(alive):
            for b in alive[i + 1:]:
                if self.medium.reliability(a, b) > 0.0:
                    ra, rb = find(idx[a.id]), find(idx[b.id])
                    if ra != rb:
                        parent[ra] = rb
        return alive, find, idx

    def rescuer_components(self):
        """Nº de componentes conexas considerando SÓLO rescatistas.
        1 = el equipo está totalmente conectado; >1 = malla partida."""
        alive, find, idx = self._union_find()
        roots = {find(idx[n.id]) for n in alive if n.role == 'R'}
        return len(roots) if roots else 0

    def survivors_in_mesh(self):
        """Cuántos supervivientes vivos comparten componente con algún
        rescatista (la malla puede enrutar hasta ellos)."""
        alive, find, idx = self._union_find()
        resc_roots = {find(idx[n.id]) for n in alive if n.role == 'R'}
        return sum(1 for n in alive if n.role == 'S'
                   and find(idx[n.id]) in resc_roots)

    # ── paso principal ──
    def step(self):
        if self.paused:
            return
        self.t += DT
        self.medium.reset_step_counters()

        for n in self.nodes.values():
            n.move(self.t)
        for n in self.nodes.values():
            n.tick(self.t)

        # detección física de supervivientes por proximidad
        for r in self.nodes.values():
            if r.role != 'R' or not r.alive:
                continue
            for s in self.nodes.values():
                if s.role != 'S' or s.id in self.found_ids:
                    continue
                if r.dist_to(s) <= self.cfg['rango_deteccion']:
                    if s.id not in r.my_survivors:
                        r.my_survivors.append(s.id)
                    self.register_found(s.id, r.id)

        # detectar particiones / reunificaciones de la malla de
        # rescatistas (esto es lo que BATMAN "ve" y reorganiza)
        comps = self.rescuer_components()
        # anti-rebote: no registrar transiciones más seguido que cada 6 s
        if self.t - self._last_part_evt >= 6.0:
            if comps > self._prev_components and comps > 1:
                self._last_part_evt = self.t
                self.event('PARTITION',
                           f"Malla de rescatistas partida en {comps} grupos")
                self.log(f"⚠ La malla de rescatistas se partió "
                         f"en {comps} grupos", "error")
            elif comps < self._prev_components and comps == 1:
                self._last_part_evt = self.t
                self.event('HEAL', "Malla de rescatistas reunificada")
                self.log("La malla de rescatistas se reunificó "
                         "(BATMAN reconvergió)", "ok")
        self._prev_components = comps

        # envejecer paquetes visuales
        pv = self.medium.packets_visual
        for p in pv:
            p.age += DT
        self.medium.packets_visual = [p for p in pv if p.age < p.life]

        self.recorder.sample(self, self.medium)

    # ── operaciones interactivas ──
    def fail_node(self, nid):
        n = self.nodes.get(nid)
        if not n or not n.alive:
            return
        n.alive = False
        n.battery = 0.0
        self.event('FAIL', f"{n.label} caído (manual)")
        self.log(f"ACCIDENTE: {n.label} dejó de responder", "error")

    def recover_node(self, nid):
        n = self.nodes.get(nid)
        if not n or n.alive:
            return
        n.alive = True
        n.battery = max(n.battery, 60.0)
        n._ogm_seq = 0
        n.router.seen_ogms.clear()
        self.event('RECOVER', f"{n.label} recuperado (manual)")
        self.log(f"{n.label} vuelve a la red — BATMAN reconverge", "ok")

    def set_param(self, clave, valor):
        self.cfg[clave] = valor
        if clave == 'timeout':
            bn.TIMEOUT_ALERT = valor
        self.event('PARAM', f"{clave} = {valor}")
        self.log(f"Parámetro {clave} = {valor}", "warn")

    def event(self, tipo, texto):
        self.recorder.event(self.t, tipo, texto)

    def log(self, msg, tipo="info"):
        self.log_lines.append((self.t, msg, tipo))
        if len(self.log_lines) > 300:
            self.log_lines.pop(0)

    def summary(self):
        aliveR = sum(1 for n in self.nodes.values()
                     if n.role == 'R' and n.alive)
        totR = sum(1 for n in self.nodes.values() if n.role == 'R')
        totS = sum(1 for n in self.nodes.values() if n.role == 'S')
        return dict(t=self.t, aliveR=aliveR, totR=totR,
                    found=len(self.found_ids), totS=totS,
                    comps=self._prev_components)


# ══════════════════════════════════════════════════════════════════════════
#  FIGURA DE ANÁLISIS  (post-ejecución, lo que pide el profe)
# ══════════════════════════════════════════════════════════════════════════
EVENT_STYLE = {
    'FAIL':      ('#C0392B', '-'),
    'RECOVER':   ('#1D9E75', '-'),
    'ALERT_ON':  ('#E67E22', ':'),
    'ALERT_OFF': ('#2ECC71', ':'),
    'FOUND':     ('#2980B9', '--'),
    'PARTITION': ('#8E44AD', '-.'),
    'HEAL':      ('#16A085', '-.'),
    'SCENARIO':  ('#555', '-'),
    'PARAM':     ('#999', ':'),
}


def _mark_events(ax, events, tipos):
    for (t, tipo, _txt) in events:
        if tipo in tipos:
            col, ls = EVENT_STYLE.get(tipo, ('#888', ':'))
            ax.axvline(t, color=col, linestyle=ls, linewidth=1.0, alpha=0.55)


def build_analysis_figure(sim):
    """Construye la figura de 6 paneles que explica el comportamiento de
    la red a lo largo del tiempo y la guarda como PNG."""
    rec = sim.recorder
    t = np.array(rec.t)
    if len(t) < 2:
        return None

    fig = plt.figure(figsize=(16, 10), facecolor=C_BG)
    fig.suptitle(
        f"Análisis de la red ad-hoc BATMAN · escenario '{sim.escenario}' · "
        f"timeout={sim.cfg['timeout']:.0f}s  rango={sim.cfg['rango_comm']:.0f}m  "
        f"falloff={sim.cfg['falloff']:.2f}",
        fontsize=13, y=0.985)
    gs = fig.add_gridspec(3, 2, hspace=0.42, wspace=0.20,
                          left=0.07, right=0.97, top=0.92, bottom=0.06)

    # 1) Nodos vivos en el tiempo
    ax1 = fig.add_subplot(gs[0, 0])
    ax1.step(t, rec.alive_R, where='post', color='#378ADD',
             label='Rescatistas vivos', linewidth=1.8)
    ax1.step(t, rec.alive_S, where='post', color='#E24B4A',
             label='Supervivientes (nodo) vivos', linewidth=1.4)
    _mark_events(ax1, rec.events, {'FAIL', 'RECOVER'})
    ax1.set_title("1 · Nodos activos en el tiempo "
                  "(líneas: caída roja / recuperación verde)")
    ax1.set_ylabel("nº de nodos")
    ax1.set_xlabel("tiempo (s)")
    ax1.legend(fontsize=8, loc='lower left')
    ax1.grid(alpha=0.25)

    # 2) Conectividad de la malla de rescatistas + supervivientes
    #    alcanzables por la red
    ax2 = fig.add_subplot(gs[0, 1])
    comp = np.array(rec.comp_R)
    ax2.step(t, comp, where='post', color='#8E44AD', linewidth=1.8,
             label='Componentes de la malla de rescatistas')
    ax2.fill_between(t, 1, comp, step='post', where=comp > 1,
                     color='#8E44AD', alpha=0.18, label='Malla partida')
    ax2.axhline(1, color='#16A085', linestyle='--', linewidth=1,
                label='Malla unida (1 grupo)')
    ax2.step(t, rec.surv_reach, where='post', color='#E24B4A',
             linewidth=1.3, label='Supervivientes alcanzables por la malla')
    _mark_events(ax2, rec.events, {'PARTITION', 'HEAL'})
    ax2.set_title("2 · Auto-reorganización de la malla "
                  "(1 = equipo conectado; >1 = partición BATMAN)")
    ax2.set_ylabel("nº")
    ax2.set_xlabel("tiempo (s)")
    ax2.legend(fontsize=7, loc='upper left')
    ax2.grid(alpha=0.25)

    # 3) Calidad de enrutamiento BATMAN: TQ medio y saltos medios
    ax3 = fig.add_subplot(gs[1, 0])
    ax3.plot(t, rec.avg_tq, color='#1D9E75', linewidth=1.6,
             label='TQ medio de rutas')
    ax3.set_ylabel("TQ medio", color='#1D9E75')
    ax3.tick_params(axis='y', labelcolor='#1D9E75')
    ax3.set_xlabel("tiempo (s)")
    ax3b = ax3.twinx()
    ax3b.plot(t, rec.avg_hops, color='#E8A838', linewidth=1.4,
              linestyle='--', label='Saltos medios')
    ax3b.set_ylabel("saltos medios", color='#E8A838')
    ax3b.tick_params(axis='y', labelcolor='#E8A838')
    _mark_events(ax3, rec.events, {'FAIL', 'RECOVER', 'PARTITION', 'HEAL'})
    ax3.set_title("3 · Enrutamiento BATMAN: calidad (TQ) y longitud de ruta")
    ax3.grid(alpha=0.25)

    # 4) Silencio máximo entre rescatistas vs umbral de timeout
    ax4 = fig.add_subplot(gs[1, 1])
    ax4.plot(t, rec.max_silence, color='#C0392B', linewidth=1.5,
             label='Máx. s sin oír a un rescatista')
    ax4.axhline(sim.cfg['timeout'], color='#000', linestyle='--',
                linewidth=1.2,
                label=f"Umbral caída ({sim.cfg['timeout']:.0f}s)")
    alerts = np.array(rec.alerts_active)
    ax4.fill_between(t, 0, ax4.get_ylim()[1], where=alerts > 0,
                     color='#E67E22', alpha=0.15,
                     label='Alerta activa', step='post')
    ax4.set_title("4 · Detección de rescatista perdido (regla del heartbeat)")
    ax4.set_ylabel("segundos")
    ax4.set_xlabel("tiempo (s)")
    ax4.legend(fontsize=8, loc='upper left')
    ax4.grid(alpha=0.25)

    # 5) Calidad del medio: ratio de entrega de paquetes
    ax5 = fig.add_subplot(gs[2, 0])
    dr = np.array(rec.deliver_ratio)
    ax5.plot(t, dr, color='#888', linewidth=0.7, alpha=0.5,
             label='Ratio entrega (por paso)')
    if len(dr) >= 9:
        k = 9
        mov = np.convolve(dr, np.ones(k) / k, mode='same')
        ax5.plot(t, mov, color='#2980B9', linewidth=1.8,
                 label='Media móvil')
    ax5.set_ylim(-0.02, 1.05)
    ax5.set_title("5 · Calidad del medio radio "
                  "(paquetes entregados / intentados)")
    ax5.set_ylabel("ratio de entrega")
    ax5.set_xlabel("tiempo (s)")
    ax5.legend(fontsize=8, loc='lower left')
    ax5.grid(alpha=0.25)

    # 6) Supervivientes hallados (acumulado) + eventos
    ax6 = fig.add_subplot(gs[2, 1])
    ax6.step(t, rec.found_cum, where='post', color='#1D9E75',
             linewidth=2.0, label='Supervivientes hallados')
    _mark_events(ax6, rec.events,
                 {'FOUND', 'FAIL', 'RECOVER', 'SCENARIO'})
    for (et, tipo, txt) in rec.events:
        if tipo == 'FOUND':
            ax6.annotate(txt.split(' hallado')[0], (et, 0),
                         rotation=90, fontsize=6, color='#2980B9',
                         va='bottom', ha='right')
    ax6.set_title("6 · Progreso del rescate (líneas: hallazgo / caídas)")
    ax6.set_ylabel("nº hallados")
    ax6.set_xlabel("tiempo (s)")
    ax6.legend(fontsize=8, loc='upper left')
    ax6.grid(alpha=0.25)

    ts = time.strftime('%Y%m%d_%H%M%S')
    fname = f"analisis_red_{sim.escenario}_{ts}.png"
    fig.savefig(fname, dpi=110)
    return fname


# ══════════════════════════════════════════════════════════════════════════
#  VISUALIZADOR EN VIVO
# ══════════════════════════════════════════════════════════════════════════
class Visualizer:
    def __init__(self, sim):
        self.sim = sim
        self.sel_idx = 0           # índice en self.sel_ids
        self._refresh_sel_ids()
        self.fig = plt.figure(figsize=(17, 9), facecolor=C_BG)
        self.fig.canvas.manager.set_window_title(
            "Red Ad-Hoc BATMAN (código real) · Rescate en edificio")
        gs = self.fig.add_gridspec(
            3, 3, left=0.03, right=0.985, top=0.93, bottom=0.05,
            hspace=0.42, wspace=0.26)
        self.ax_map = self.fig.add_subplot(gs[:, 0:2])
        self.ax_tab = self.fig.add_subplot(gs[0, 2])
        self.ax_q = self.fig.add_subplot(gs[1, 2])
        self.ax_log = self.fig.add_subplot(gs[2, 2])
        self.fig.text(
            0.5, 0.008,
            "ESPACIO pausa · TAB/1-9 seleccionar · F caer · G revivir · "
            "S escenario · +/- rango · [ ] pérdida · A análisis · R reinicia · Q salir",
            ha='center', fontsize=8, color='#888780')
        self.fig.canvas.mpl_connect('key_press_event', self._on_key)
        self.ani = animation.FuncAnimation(
            self.fig, self._update, interval=90,
            blit=False, cache_frame_data=False)

    def _refresh_sel_ids(self):
        self.sel_ids = [n.id for n in self.sim.nodes.values()
                        if n.role == 'R'] + \
                       [n.id for n in self.sim.nodes.values()
                        if n.role == 'S']
        self.sel_idx = min(self.sel_idx, len(self.sel_ids) - 1)

    @property
    def sel_node(self):
        return self.sim.nodes.get(self.sel_ids[self.sel_idx])

    # ── dibujo del edificio ──
    def _draw_map(self):
        ax = self.ax_map
        ax.clear()
        ax.set_facecolor(C_BG)
        ax.set_xlim(-2, ANCHO + 4)
        ax.set_ylim(-3, ALTO + 5)
        ax.set_aspect('equal')
        ax.tick_params(labelsize=7)

        for piso in range(N_PISOS):
            y0 = piso * PISO_H
            ax.add_patch(FancyBboxPatch(
                (0, y0), ANCHO, PISO_H, boxstyle="square,pad=0",
                linewidth=1.1, edgecolor=C_WALL, facecolor=C_FLOOR,
                alpha=0.5, zorder=1))
            ax.text(-1.4, y0 + PISO_H / 2, f"P{piso + 1}",
                    va='center', ha='center', fontsize=8, color='#5F5E5A')
        rng = np.random.default_rng(42)
        for _ in range(18):
            cx = rng.uniform(2, ANCHO - 2)
            cy = rng.uniform(1, ALTO - 1)
            ax.add_patch(mpatches.Ellipse(
                (cx, cy), rng.uniform(0.5, 1.7), rng.uniform(0.3, 1.0),
                angle=rng.uniform(0, 180), color='#B4B2A9',
                alpha=0.35, zorder=2))

        # enlaces de radio coloreados por fiabilidad
        nodes = [n for n in self.sim.nodes.values() if n.alive]
        for i, a in enumerate(nodes):
            ax.add_patch(plt.Circle(
                (a.x, a.y), self.sim.cfg['rango_comm'], color=a.color(),
                fill=False, linestyle=':', linewidth=0.5,
                alpha=0.13, zorder=3))
            for b in nodes[i + 1:]:
                rel = self.sim.medium.reliability(a, b)
                if rel <= 0:
                    continue
                col = '#1D9E75' if rel > 0.66 else (
                    '#E8A838' if rel > 0.33 else '#E24B4A')
                ax.plot([a.x, b.x], [a.y, b.y], color=col,
                        linewidth=0.8 + 1.6 * rel, linestyle='-',
                        alpha=0.30 + 0.4 * rel, zorder=4)

        for n in self.sim.nodes.values():
            if len(n.history) > 1:
                hx = [p[0] for p in n.history]
                hy = [p[1] for p in n.history]
                ax.plot(hx, hy, color=n.color(), linewidth=0.8,
                        alpha=0.25, zorder=4)

        for p in self.sim.medium.packets_visual:
            px, py = p.pos
            ax.plot(px, py, 'o', color=p.color, markersize=4,
                    alpha=max(0, 1 - p.progress), zorder=9)

        for n in self.sim.nodes.values():
            in_alert = any(
                pp.in_alert for pp in n.router.peers.values()) \
                if n.role == 'R' else False
            col = C_ALERT if (in_alert and n.alive) else n.color()
            mk = 'o' if n.role == 'R' else 'D'
            sz = 130 if n.role == 'R' else 95
            ax.scatter(n.x, n.y, s=sz, marker=mk, color=col,
                       edgecolors='white', linewidths=1.3, zorder=12)
            ico = ('✕' if not n.alive else
                   ('⚠' if in_alert else ('●' if n.role == 'R' else '◆')))
            ax.annotate(f"{n.label}\n{ico} {n.battery:.0f}%",
                        (n.x, n.y), xytext=(0, 13),
                        textcoords='offset points', ha='center',
                        fontsize=7, color=col, fontweight='bold',
                        zorder=13)
            if n is self.sel_node and n.alive:
                ax.add_patch(plt.Circle(
                    (n.x, n.y), 2.3, color=n.color(), fill=False,
                    linewidth=2, alpha=0.7, zorder=11))
            if n.alive and n.last_msg and \
                    self.sim.t - n.t_beacon < 1.4:
                ax.annotate(f'"{n.last_msg}"', (n.x, n.y),
                            xytext=(9, -19),
                            textcoords='offset points', fontsize=5.5,
                            color='#555', style='italic', zorder=14,
                            bbox=dict(boxstyle='round,pad=0.2',
                                      fc='white', alpha=0.7, ec='none'))

        legend = [
            Line2D([0], [0], marker='o', color='w',
                   markerfacecolor='#378ADD', markersize=8,
                   label='Rescatista'),
            Line2D([0], [0], marker='D', color='w',
                   markerfacecolor=C_SURV, markersize=8,
                   label='Superviviente'),
            Line2D([0], [0], marker='D', color='w',
                   markerfacecolor=C_SURV_OK, markersize=8,
                   label='Superv. hallado'),
            Line2D([0], [0], marker='o', color='w',
                   markerfacecolor=C_ALERT, markersize=8,
                   label='⚠ Alerta'),
            Line2D([0], [0], color='#1D9E75', linewidth=2,
                   label='Enlace bueno'),
            Line2D([0], [0], color='#E24B4A', linewidth=2,
                   label='Enlace débil'),
            Line2D([0], [0], color=C_OGM, linewidth=2, label='OGM'),
            Line2D([0], [0], color=C_HB, linewidth=2,
                   label='"estoy bien"'),
        ]
        ax.legend(handles=legend, loc='upper right', fontsize=6,
                  framealpha=0.9, ncol=2)
        s = self.sim.summary()
        estado = "PAUSADO" if self.sim.paused else f"T+{s['t']:.0f}s"
        part = "" if s['comps'] <= 1 else f"  ·  RED PARTIDA ({s['comps']})"
        ax.set_title(
            f"{estado}  ·  Rescatistas {s['aliveR']}/{s['totR']}  ·  "
            f"Hallados {s['found']}/{s['totS']}{part}",
            fontsize=10, color=C_ALERT if s['comps'] > 1 else '#2C2C2A')

    # ── panel: tabla de rutas BATMAN del nodo seleccionado ──
    def _draw_table(self):
        ax = self.ax_tab
        ax.clear()
        ax.axis('off')
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        n = self.sel_node
        if not n:
            return
        ax.set_title(f"Tabla de rutas BATMAN de {n.label} "
                     f"({'activo' if n.alive else 'INACTIVO'})",
                     fontsize=9, color=n.color())
        for txt, xp in [("Dest", 0.02), ("Via", 0.24), ("Hops", 0.44),
                        ("TQ", 0.60), ("Visto", 0.78)]:
            ax.text(xp, 0.92, txt, fontsize=7.5, fontweight='bold',
                    transform=ax.transAxes)
        with n.router._lock:
            rutas = sorted(n.router.routes.values(), key=lambda r: r.dest)
            peers = dict(n.router.peers)
        if not rutas:
            ax.text(0.5, 0.5, "Sin rutas todavía\n(esperando OGMs)",
                    ha='center', va='center', fontsize=8,
                    color='#888', transform=ax.transAxes)
            return
        for i, r in enumerate(rutas[:9]):
            y = 0.84 - 0.092 * i
            p = peers.get(r.dest)
            alert = p.in_alert if p else False
            lost = p.is_lost(self.sim.t) if p else False
            col = C_ALERT if (alert or lost) else '#2C2C2A'
            ago = (self.sim.t - r.last_seen)
            ax.text(0.02, y, self.sim.label_of(r.dest), fontsize=7.5,
                    color=col, fontweight='bold', transform=ax.transAxes)
            ax.text(0.24, y, self.sim.label_of(r.via_id), fontsize=7,
                    color='#444', transform=ax.transAxes)
            ax.text(0.44, y, str(r.hops), fontsize=7,
                    color='#444', transform=ax.transAxes)
            ax.text(0.60, y, f"{r.tq:.2f}", fontsize=7,
                    color='#444', transform=ax.transAxes)
            ax.text(0.78, y, f"{ago:.0f}s", fontsize=7,
                    color=col, transform=ax.transAxes)

    # ── panel: calidad de enlace y métricas ──
    def _draw_quality(self):
        ax = self.ax_q
        ax.clear()
        ax.set_facecolor(C_BG)
        rec = self.sim.recorder
        if len(rec.t) < 2:
            ax.axis('off')
            return
        t = rec.t[-160:]
        ax.plot(t, rec.deliver_ratio[-160:], color='#2980B9',
                linewidth=1.2, label='Entrega medio')
        ax.plot(t, rec.avg_tq[-160:], color='#1D9E75',
                linewidth=1.2, label='TQ medio')
        comp = np.array(rec.comp_R[-160:])
        ax.fill_between(t, 0, 1, where=comp > 1, color='#8E44AD',
                        alpha=0.15, step='post', label='Partición')
        ax.set_ylim(-0.02, 1.05)
        ax.set_title("Calidad de red (ventana reciente)", fontsize=9)
        ax.tick_params(labelsize=6)
        ax.legend(fontsize=6, loc='lower left')
        ax.grid(alpha=0.2)

    # ── panel: log ──
    def _draw_log(self):
        ax = self.ax_log
        ax.clear()
        ax.axis('off')
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        ax.set_title("Log de eventos de la red", fontsize=9)
        cmap = {"info": "#5F5E5A", "ok": "#0F6E56",
                "warn": "#854F0B", "error": "#A32D2D"}
        lines = self.sim.log_lines[-12:]
        for i, (tt, msg, tipo) in enumerate(lines):
            y = 1 - (i + 1) / (len(lines) + 1)
            ax.text(0.01, y, f"[{tt:5.0f}s]", fontsize=6,
                    color='#888', family='monospace',
                    transform=ax.transAxes, va='center')
            ax.text(0.17, y, msg[:60], fontsize=6,
                    color=cmap.get(tipo, '#5F5E5A'), family='monospace',
                    transform=ax.transAxes, va='center')

    def _update(self, _frame):
        for _ in range(2):
            self.sim.step()
        self._draw_map()
        self._draw_table()
        self._draw_quality()
        self._draw_log()
        self.fig.canvas.draw_idle()

    def _on_key(self, event):
        k = (event.key or '').lower()
        sim = self.sim
        if k == ' ':
            sim.paused = not sim.paused
            sim.log("Simulación " +
                    ("PAUSADA" if sim.paused else "REANUDADA"), "warn")
        elif k == 'tab':
            self.sel_idx = (self.sel_idx + 1) % len(self.sel_ids)
        elif k in '123456789':
            i = int(k) - 1
            rs = [n.id for n in sim.nodes.values() if n.role == 'R']
            if i < len(rs):
                self.sel_idx = self.sel_ids.index(rs[i])
        elif k == 'f':
            n = self.sel_node
            if n:
                sim.fail_node(n.id)
        elif k == 'g':
            n = self.sel_node
            if n:
                sim.recover_node(n.id)
        elif k == 's':
            i = SCENARIOS.index(sim.escenario)
            sim.escenario = SCENARIOS[(i + 1) % len(SCENARIOS)]
            sim._build_world()
            self._refresh_sel_ids()
        elif k in ('+', '='):
            sim.set_param('rango_comm',
                          round(sim.cfg['rango_comm'] + 1.0, 1))
        elif k == '-':
            sim.set_param('rango_comm',
                          max(4.0, round(sim.cfg['rango_comm'] - 1.0, 1)))
        elif k == ']':
            sim.set_param('falloff',
                          min(1.5, round(sim.cfg['falloff'] + 0.05, 2)))
        elif k == '[':
            sim.set_param('falloff',
                          max(0.0, round(sim.cfg['falloff'] - 0.05, 2)))
        elif k == 'a':
            fn = build_analysis_figure(sim)
            sim.log(f"Análisis guardado: {fn}", "ok")
            print(f"[análisis] figura guardada: {fn}")
        elif k == 'r':
            sim._build_world()
            self._refresh_sel_ids()
        elif k == 'q':
            fn = build_analysis_figure(sim)
            if fn:
                print(f"[análisis] figura guardada al salir: {fn}")
            plt.close('all')

    def run(self):
        plt.show()


# ══════════════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════════════
def main():
    p = argparse.ArgumentParser(
        description="Simulación de red ad-hoc con BATMAN real (rescate).")
    p.add_argument('--escenario', default='base', choices=SCENARIOS)
    p.add_argument('--headless', action='store_true',
                   help="Sin ventana: corre y guarda el análisis en PNG")
    p.add_argument('--duracion', type=float, default=200.0,
                   help="Segundos simulados en modo headless")
    p.add_argument('--timeout', type=float, default=DEFAULTS['timeout'],
                   help="Segundos sin señal para marcar rescatista caído")
    p.add_argument('--rango', type=float, default=DEFAULTS['rango_comm'],
                   help="Alcance de radio en metros")
    p.add_argument('--falloff', type=float, default=DEFAULTS['falloff'],
                   help="Degradación de fiabilidad con la distancia (0-1.5)")
    p.add_argument('--seed', type=int, default=None,
                   help="Semilla aleatoria (reproducibilidad)")
    args = p.parse_args()

    if args.seed is not None:
        random.seed(args.seed)
        np.random.seed(args.seed)

    cfg = dict(timeout=args.timeout, rango_comm=args.rango,
               falloff=args.falloff)
    sim = Simulation(escenario=args.escenario, cfg=cfg)

    print("=" * 68)
    print("  Red Ad-Hoc · BATMAN REAL (batman_node.py) en simulación")
    print(f"  Escenario: {args.escenario}  ·  timeout={args.timeout:.0f}s  "
          f"·  rango={args.rango:.0f}m")
    print("=" * 68)

    if args.headless:
        pasos = int(args.duracion / DT)
        for _ in range(pasos):
            sim.step()
        fn = build_analysis_figure(sim)
        s = sim.summary()
        print(f"\n  Tiempo simulado     : {s['t']:.0f} s")
        print(f"  Rescatistas activos : {s['aliveR']}/{s['totR']}")
        print(f"  Supervivientes      : {s['found']}/{s['totS']} hallados")
        print(f"  Componentes finales : {s['comps']}")
        print(f"  Eventos registrados : {len(sim.recorder.events)}")
        print(f"  Paquetes radio      : {sim.medium.delivered}/"
              f"{sim.medium.attempted} entregados")
        print(f"\n  Figura de análisis  : {fn}\n")
        for (et, tipo, txt) in sim.recorder.events:
            print(f"    [{et:6.1f}s] {tipo:10s} {txt}")
    else:
        viz = Visualizer(sim)
        viz.run()
        s = sim.summary()
        print(f"\n  Resumen: t={s['t']:.0f}s · "
              f"rescatistas {s['aliveR']}/{s['totR']} · "
              f"hallados {s['found']}/{s['totS']}")


if __name__ == "__main__":
    main()
