"""
HTTP server - consulta de saldo y debito Banco Union (UNImovil Plus)

El debito va por Transferencia a Terceros si la cuentaOficina es del Banco Union
(BU_OFICINA_BANCO) y por Transferencia ACH si es de otro banco.

POST /consultar-saldo
  Body JSON: {"usuario": "...", "password": "...", "nombre_titular": "...", "dispositivo": "..."}
  Response:  {"ok": true,  "saldo": "1250.50"}
             {"ok": false, "error": "motivo"}

POST /debitar
  Body JSON: {"usuario": "...", "password": "...", "nombre_titular": "...", "dispositivo": "...",
              "monto": "132.70", "fecha_pago": "2026-03-15"}
  Response:  {"ok": true,  "numero_envio": "1014202606152043...", "monto": "132.70"}
             {"ok": false, "error": "motivo"}

POST /atm
  Mismo body que /debitar. En una sola sesion de la app: saldo antes, verificacion
  de fondos, transferencia, vuelta al dashboard y saldo despues.
  Response:  {"ok": true,  "numero_envio": "...", "monto": "132.70",
              "saldo_antes": "1250.50", "saldo_despues": "1117.80" | null}
             {"ok": false, "codigo": "saldo_insuficiente", "saldo_antes": "100.00", "error": "..."}  (409, sin transferir)
  saldo_despues es null si no se pudo leer tras la transferencia: el debito vale igual.

Concurrencia: un lock por serial ADB - dispositivos distintos corren en paralelo;
el mismo dispositivo no puede atender dos solicitudes simultaneas (saldo o debito).
"""

import re
import threading
import time
import traceback
from datetime import datetime

import uiautomator2 as u2
from flask import Flask, jsonify, request

from union.capturas import guardar_captura
from union.config import load_oficina_config
from union.steps import (
    CambioDeClaveRequerido,
    paso1_lanzar_app,
    paso2_esperar_login,
    paso3_ingresar_usuario,
    paso4_clic_iniciar_sesion,
    paso5_esperar_pantalla_password,
    paso6_confirmar_imagen_seguridad,
    paso7_ingresar_password,
    paso8_leer_saldo,
    paso9_cerrar_sesion,
    paso10_cerrar_app,
    paso25_volver_al_dashboard,
    saldo_a_numero,
)
from union.steps_transferencia import (
    DestinatarioNoCoincide,
    FueraDeHorarioACH,
    generar_glosa,
    paso11_abrir_menu_transferencia_ach,
    paso12_validar_horario_ach,
    paso13_buscar_destinatario,
    paso14_verificar_destinatario,
    paso15_seleccionar_cuenta_origen,
    paso16_ingresar_monto_moneda_glosa,
    paso17_continuar_y_confirmar,
    paso18_leer_numero_envio,
)
from union.steps_terceros import (
    paso21_abrir_transferencia_terceros,
    paso22_asegurar_destinatario,
    paso23_continuar_y_confirmar,
    paso24_leer_comprobante,
)

app = Flask(__name__)


# TEMPORAL (prueba del paso 25, 02-12-2026): captura tras cada paso del /atm en
# /var/tmp/gyros-capturas/atm-pasos/<fecha-hora>_<serial>/. Solo actua en el
# hilo de un /atm; /debitar y /consultar-saldo no capturan. Quitar antes del PR.
import functools
from pathlib import Path
import union.steps as _steps
from union.capturas import DIRECTORIO_CAPTURAS, guardar_captura_paso

_captura_por_hilo = threading.local()


def _con_captura(fn, etiqueta):
    @functools.wraps(fn)
    def envuelta(d, *args, **kwargs):
        try:
            return fn(d, *args, **kwargs)
        finally:
            carpeta = getattr(_captura_por_hilo, "carpeta", None)
            if carpeta is not None:
                guardar_captura_paso(d, carpeta, etiqueta)
    return envuelta


for _nombre in [n for n in list(globals()) if n.startswith("paso")]:
    globals()[_nombre] = _con_captura(globals()[_nombre], _nombre.split("_")[0])
_steps._volver_por_menu = _con_captura(_steps._volver_por_menu, "paso25-tras-menu")


class TransferenciaIncierta(Exception):
    """CONFIRMAR ya se pulso pero el comprobante no confirma el resultado."""


class SaldoInsuficiente(Exception):
    codigo = "saldo_insuficiente"

# Lock por serial ADB: permite operaciones paralelas en dispositivos distintos
_device_locks: dict[str, threading.Lock] = {}
_locks_mutex = threading.Lock()


def _get_device_lock(serial: str) -> threading.Lock:
    with _locks_mutex:
        if serial not in _device_locks:
            _device_locks[serial] = threading.Lock()
        return _device_locks[serial]


@app.route("/consultar-saldo", methods=["POST"])
def consultar_saldo():
    data           = request.get_json(force=True, silent=True) or {}
    usuario        = (data.get("usuario")        or "").strip()
    password       = (data.get("password")       or "").strip()
    nombre_titular = (data.get("nombre_titular") or "").strip()
    dispositivo    = (data.get("dispositivo")    or "").strip()

    if not usuario or not password or not dispositivo:
        return jsonify({"ok": False, "error": "Faltan campos: usuario, password, dispositivo"}), 400

    lock = _get_device_lock(dispositivo)
    if not lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": f"Dispositivo {dispositivo} ocupado, reintente en unos segundos"}), 503

    d = None
    sesion_en_pantalla_conocida = False
    try:
        d = u2.connect(dispositivo)
        _login(d, usuario, password, nombre_titular)
        saldo = paso8_leer_saldo(d)
        sesion_en_pantalla_conocida = True

        return jsonify({"ok": True, "saldo": saldo})

    except CambioDeClaveRequerido as exc:
        print(f"[SALDO] Abortado: {exc}")
        guardar_captura(d, "saldo", dispositivo)
        return jsonify({"ok": False, "codigo": exc.codigo, "error": str(exc)}), 409

    except Exception as exc:
        traceback.print_exc()
        guardar_captura(d, "saldo", dispositivo)
        return jsonify({"ok": False, "error": str(exc)}), 500

    finally:
        _cerrar_sin_alterar_respuesta(d, con_logout=sesion_en_pantalla_conocida)
        lock.release()


def _leer_pedido_debito() -> tuple[dict | None, tuple | None]:
    """Valida el body comun de /debitar y /atm: (pedido, None) o (None, respuesta de error)."""
    data = request.get_json(force=True, silent=True) or {}
    pedido = {campo: (data.get(campo) or "").strip()
              for campo in ("usuario", "password", "nombre_titular", "dispositivo", "monto", "fecha_pago")}

    if not all(pedido[c] for c in ("usuario", "password", "dispositivo", "monto", "fecha_pago")):
        return None, (jsonify({
            "ok": False,
            "error": "Faltan campos: usuario, password, dispositivo, monto, fecha_pago",
        }), 400)

    try:
        fecha_pago = datetime.strptime(pedido["fecha_pago"], "%Y-%m-%d").date()
    except ValueError:
        return None, (jsonify({"ok": False, "error": "fecha_pago debe tener formato YYYY-MM-DD"}), 400)

    # El monto se escribe en el telefono con "adb shell input text"
    if not re.fullmatch(r"\d+\.\d{2}", pedido["monto"]):
        return None, (jsonify({"ok": False, "error": "monto debe tener formato 0.00"}), 400)

    pedido["glosa"] = generar_glosa(fecha_pago)
    return pedido, None


def _respuesta_ocupado(dispositivo: str):
    return jsonify({"ok": False, "error": f"Dispositivo {dispositivo} ocupado, reintente en unos segundos"}), 503


def _respuesta_incierta(exc: TransferenciaIncierta):
    return jsonify({"ok": False, "transferencia_incierta": True, "error": str(exc)}), 500


def _login(d, usuario: str, password: str, nombre_titular: str) -> None:
    paso1_lanzar_app(d)
    paso2_esperar_login(d)
    paso3_ingresar_usuario(d, usuario)
    paso4_clic_iniciar_sesion(d)
    paso5_esperar_pantalla_password(d, nombre_titular)
    paso6_confirmar_imagen_seguridad(d)
    paso7_ingresar_password(d, password)


def _transferir(d, oficina, monto: str, glosa: str, dispositivo: str) -> dict:
    """
    Desde el dashboard hasta el comprobante. Lanza TransferenciaIncierta si
    CONFIRMAR ya se pulso y el comprobante no confirma; cualquier otra
    excepcion ocurre antes de confirmar, sin transferir.
    """
    if oficina.es_banco_union:
        paso21_abrir_transferencia_terceros(d)
        paso22_asegurar_destinatario(d, oficina.cuenta, oficina.titular)
    else:
        paso11_abrir_menu_transferencia_ach(d)
        paso12_validar_horario_ach(d)
        paso13_buscar_destinatario(d, oficina.alias, oficina.banco)
        paso14_verificar_destinatario(d, oficina.cuenta, oficina.banco)
    paso15_seleccionar_cuenta_origen(d)
    paso16_ingresar_monto_moneda_glosa(d, monto, glosa, oficina.moneda)
    if oficina.es_banco_union:
        paso23_continuar_y_confirmar(d, oficina.cuenta, monto)
    else:
        paso17_continuar_y_confirmar(d, oficina.cuenta, oficina.banco)
    try:
        if oficina.es_banco_union:
            return paso24_leer_comprobante(d)
        return paso18_leer_numero_envio(d)
    except Exception as exc:
        traceback.print_exc()
        guardar_captura(d, "debitar-comprobante", dispositivo)
        raise TransferenciaIncierta(
            "CONFIRMAR ya fue pulsado pero no se pudo leer el comprobante: la transferencia "
            f"pudo haberse realizado. NO reintentar sin verificar en el banco. Detalle: {exc}"
        ) from exc


@app.route("/debitar", methods=["POST"])
def debitar():
    pedido, error = _leer_pedido_debito()
    if error:
        return error
    dispositivo = pedido["dispositivo"]
    oficina = load_oficina_config()

    lock = _get_device_lock(dispositivo)
    if not lock.acquire(blocking=False):
        return _respuesta_ocupado(dispositivo)

    d = None
    sesion_en_pantalla_conocida = False
    try:
        d = u2.connect(dispositivo)
        _login(d, pedido["usuario"], pedido["password"], pedido["nombre_titular"])
        resultado = _transferir(d, oficina, pedido["monto"], pedido["glosa"], dispositivo)
        sesion_en_pantalla_conocida = True
        return jsonify({"ok": True, "numero_envio": resultado["numero_envio"], "monto": pedido["monto"]})

    except TransferenciaIncierta as exc:
        return _respuesta_incierta(exc)

    except (FueraDeHorarioACH, DestinatarioNoCoincide, CambioDeClaveRequerido) as exc:
        print(f"[DEBITAR] Abortado sin transferir: {exc}")
        guardar_captura(d, "debitar", dispositivo)
        return jsonify({"ok": False, "error": str(exc)}), 409

    except Exception as exc:
        traceback.print_exc()
        guardar_captura(d, "debitar", dispositivo)
        return jsonify({"ok": False, "error": str(exc)}), 500

    finally:
        _cerrar_sin_alterar_respuesta(d, con_logout=sesion_en_pantalla_conocida)
        lock.release()


@app.route("/atm", methods=["POST"])
def atm():
    pedido, error = _leer_pedido_debito()
    if error:
        return error
    dispositivo = pedido["dispositivo"]
    monto = pedido["monto"]
    oficina = load_oficina_config()

    lock = _get_device_lock(dispositivo)
    if not lock.acquire(blocking=False):
        return _respuesta_ocupado(dispositivo)

    d = None
    sesion_en_pantalla_conocida = False
    serial = re.sub(r"[^A-Za-z0-9]", "", dispositivo)
    _captura_por_hilo.carpeta = Path(DIRECTORIO_CAPTURAS) / "atm-pasos" / f"{datetime.now():%Y%m%d-%H%M%S}_{serial}"  # TEMPORAL
    try:
        d = u2.connect(dispositivo)
        _login(d, pedido["usuario"], pedido["password"], pedido["nombre_titular"])
        saldo_antes = paso8_leer_saldo(d)
        sesion_en_pantalla_conocida = True

        if saldo_a_numero(saldo_antes) < saldo_a_numero(monto):
            raise SaldoInsuficiente(f"Saldo insuficiente: {saldo_antes} disponible para debitar {monto}.")

        sesion_en_pantalla_conocida = False
        resultado = _transferir(d, oficina, monto, pedido["glosa"], dispositivo)
        sesion_en_pantalla_conocida = True
        print(f"[ATM] Transferencia hecha: {resultado['numero_envio']}. Leyendo saldo posterior...")

        saldo_despues = _leer_saldo_despues(d, saldo_antes, monto, dispositivo)
        sesion_en_pantalla_conocida = saldo_despues is not None

        return jsonify({
            "ok": True,
            "numero_envio": resultado["numero_envio"],
            "monto": monto,
            "saldo_antes": saldo_antes,
            "saldo_despues": saldo_despues,
        })

    except TransferenciaIncierta as exc:
        return _respuesta_incierta(exc)

    except SaldoInsuficiente as exc:
        print(f"[ATM] Abortado sin transferir: {exc}")
        return jsonify({"ok": False, "codigo": exc.codigo, "saldo_antes": saldo_antes, "error": str(exc)}), 409

    except (FueraDeHorarioACH, DestinatarioNoCoincide, CambioDeClaveRequerido) as exc:
        print(f"[ATM] Abortado sin transferir: {exc}")
        guardar_captura(d, "atm", dispositivo)
        return jsonify({"ok": False, "codigo": getattr(exc, "codigo", None), "error": str(exc)}), 409

    except Exception as exc:
        traceback.print_exc()
        guardar_captura(d, "atm", dispositivo)
        return jsonify({"ok": False, "error": str(exc)}), 500

    finally:
        _cerrar_sin_alterar_respuesta(d, con_logout=sesion_en_pantalla_conocida)
        _captura_por_hilo.carpeta = None  # TEMPORAL
        lock.release()


def _leer_saldo_despues(d, saldo_antes: str, monto: str, dispositivo: str) -> str | None:
    """
    El dinero ya se movio: cualquier fallo aqui devuelve None en vez de
    convertir el debito en un error que invite a reintentarlo.
    """
    try:
        paso25_volver_al_dashboard(d)
        saldo_despues = paso8_leer_saldo(d)
        if saldo_despues == saldo_antes:
            # El Consolidado puede tardar en reflejar el debito.
            time.sleep(3)
            saldo_despues = paso8_leer_saldo(d)
        esperado = saldo_a_numero(saldo_antes) - saldo_a_numero(monto)
        if saldo_a_numero(saldo_despues) != esperado:
            print(f"[ATM] ADVERTENCIA: saldo despues {saldo_despues}, esperado {esperado} "
                  f"(antes {saldo_antes} - monto {monto}).")
        return saldo_despues
    except Exception:
        traceback.print_exc()
        guardar_captura(d, "atm-saldo-despues", dispositivo)
        print("[ATM] No se pudo leer el saldo posterior; el debito se informa igual.")
        return None


def _cerrar_sin_alterar_respuesta(d, con_logout: bool) -> None:
    """
    Cierra sesion y app sin propagar errores: cuando se llega aqui la
    transferencia ya se hizo o ya fallo, y un error de cierre no debe cambiar
    lo que se le responde a gyrosfe (un 500 tras un debito real invita a
    reintentarlo). El logout es un tap por coordenadas, asi que solo se hace
    desde una pantalla conocida (el comprobante o, en la consulta de saldo, el
    dashboard); en cualquier otra basta con detener la app.
    """
    if d is None:
        return
    try:
        if con_logout:
            paso9_cerrar_sesion(d)
        paso10_cerrar_app(d)
    except Exception:
        traceback.print_exc()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, threaded=True)
