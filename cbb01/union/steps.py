"""
Pasos 1-8 del flujo de login en UNImóvil Plus (Banco Unión Bolivia).

Tiempos medidos de las capturas de pantalla:
  - Lanzar app → splash screen 1 : ~1 s
  - Splash 1   → splash 2 (logo circular) : ~2 s
  - Splash 2   → pantalla login (EditText visible) : ~3-4 s  → wait(timeout=15)
  - Clic "INICIAR SESIÓN" → pantalla contraseña : ~2-3 s   → sleep(2) + wait(timeout=10)
  - Clic "INICIAR SESIÓN" (contraseña) → dashboard : ~3-5 s → sleep(3) + wait(timeout=15)
"""

import re
import time
from decimal import Decimal, InvalidOperation

import uiautomator2 as u2

from union.capturas import guardar_captura

APP_PACKAGE = "com.bancounion.unimovilplus"
BOTON_INICIAR = "INICIAR SESIÓN"


class CambioDeClaveRequerido(Exception):
    """El banco pide cambiar la contraseña tras el login (pantalla CAMBIO DE CLAVE)."""
    codigo = "cambio_clave"


def cerrar_teclado(d: u2.Device) -> None:
    # No se usa d.hide_keyboard(): en uiautomator2 3.x instala y activa como
    # teclado la app ATX, que Play Protect bloquea en Android 13 y deja la
    # request colgada en su diálogo. BACK solo se envía con el teclado visible,
    # porque sin él la app lo toma como "volver a la pantalla anterior".
    if "mInputShown=true" in d.shell("dumpsys input_method").output:
        d.press("back")


# Las coordenadas de los swipes se calibraron en el ZTE Blade A34. En pantallas
# más chicas (Alcatel 4034T 480x800, ZTE Blade A31 Lite 480x960) quedaban
# fuera de la pantalla y el scroll no hacía nada, así que se escalan.
_ANCHO_REFERENCIA = 720
_ALTO_REFERENCIA = 1612


def swipe_vertical(d: u2.Device, y_inicio: int, y_fin: int, steps: int = 8) -> None:
    """Swipe vertical con coordenadas del A34 (720x1612), escaladas a la pantalla real."""
    ancho, alto = d.window_size()
    x = int(540 * ancho / _ANCHO_REFERENCIA)
    d.swipe(x, int(y_inicio * alto / _ALTO_REFERENCIA), x, int(y_fin * alto / _ALTO_REFERENCIA), steps=steps)


def cerrar_aviso_cambio_clave(d: u2.Device) -> bool:
    # El aviso opcional "cambie sus claves cada 90 días" se abre arriba del
    # formulario y lo empuja hacia abajo: el campo Monto queda fuera de pantalla
    # y uiautomator2 no lo ve. No confundir con CAMBIO DE CLAVE obligatorio.
    boton = d(textContains="Recordar Despu")
    if not boton.exists:
        return False
    boton.click()
    time.sleep(1)
    print("[AVISO] Aviso de cambio periódico de clave cerrado (Recordar Después).")
    return True


def textos_en_pantalla(d: u2.Device) -> str:
    """Textos visibles (sin campos editables) para que el error diga qué mostró la app."""
    jerarquia = d.dump_hierarchy()
    textos = []
    for nodo in re.finditer(r'<node [^>]*?text="([^"]+)"[^>]*?class="([^"]+)"', jerarquia):
        texto, clase = nodo.groups()
        if clase != "android.widget.EditText" and texto not in textos:
            textos.append(texto)
    return " | ".join(textos[:15]) or "(sin textos)"


# ---------------------------------------------------------------------------
# Paso 1 — Encender pantalla y lanzar la app
# ---------------------------------------------------------------------------

ESPERA_DESBLOQUEO_S = 8


def _pantalla_bloqueada(d: u2.Device) -> bool:
    salida = d.shell("dumpsys window policy").output
    _, _, estado_keyguard = salida.partition("KeyguardServiceDelegate")
    coincidencia = re.search(r"showing=(true|false)", estado_keyguard)
    return coincidencia is not None and coincidencia.group(1) == "true"


def _encender_y_desbloquear(d: u2.Device) -> None:
    # No se usa d.unlock(): en uiautomator2 3.x envía la tecla POWER (apaga una
    # pantalla que ya estaba encendida) y solo desliza si la cree apagada, así
    # que deja puesto el bloqueo por deslizamiento.
    d.shell("input keyevent KEYCODE_WAKEUP")
    d.shell("wm dismiss-keyguard")
    for _ in range(ESPERA_DESBLOQUEO_S):
        if not _pantalla_bloqueada(d):
            return
        time.sleep(1)
    raise RuntimeError(
        "[PASO 1] El teléfono sigue en la pantalla de bloqueo.\n"
        "Quita el bloqueo: Ajustes → Seguridad → Bloqueo de pantalla → Ninguno."
    )


def _abrir_app(d: u2.Device) -> None:
    # No se usa d.app_start(): sin activity lanza `monkey`, que en algunos
    # teléfonos recorre /data/tombstones a ~1 s por archivo antes de terminar y
    # supera el timeout de 60 s de d.shell().
    salida = d.shell(
        "cmd package resolve-activity --brief"
        " -a android.intent.action.MAIN -c android.intent.category.LAUNCHER " + APP_PACKAGE
    ).output.strip()
    actividad = salida.splitlines()[-1].strip() if salida else ""
    if "/" not in actividad:
        raise RuntimeError(
            "[PASO 1] No se encontró la pantalla inicial de UNImóvil Plus.\n"
            "Verifica que la app esté instalada en el teléfono."
        )
    d.shell("am start -n " + actividad)


def paso1_lanzar_app(d: u2.Device) -> None:
    """Enciende la pantalla y arranca UNImóvil Plus desde cero."""
    print("[PASO 1] Encendiendo pantalla y lanzando app...")
    _encender_y_desbloquear(d)
    time.sleep(1)
    # Cerrar todo antes de lanzar: home -> force-stop -> kill background
    d.press("home")
    time.sleep(0.5)
    d.shell("am force-stop " + APP_PACKAGE)
    time.sleep(0.5)
    d.shell("am kill-all")
    time.sleep(1)
    _abrir_app(d)
    time.sleep(2)
    print("[PASO 1] App lanzada.")


# ---------------------------------------------------------------------------
# Diálogo de permisos de Android
# ---------------------------------------------------------------------------

BOTON_PERMISO_EN_USO = ".*:id/permission_allow_foreground_only_button"


def aceptar_dialogo_permiso(d: u2.Device) -> bool:
    """
    Concede "Mientras la app está en uso" si Android muestra su diálogo de
    permisos. El diálogo tapa la app entera y, sin respuesta, reaparece en
    cada arranque: el teléfono queda inutilizable hasta que alguien lo toca.
    """
    boton = d(resourceIdMatches=BOTON_PERMISO_EN_USO)
    if not boton.wait(timeout=3):
        return False
    boton.click()
    time.sleep(1)
    print("[PERMISO] Diálogo de permiso de Android aceptado (mientras la app está en uso).")
    return True


# ---------------------------------------------------------------------------
# Paso 2 — Esperar que los splash screens terminen y aparezca el login
# ---------------------------------------------------------------------------

def paso2_esperar_login(d: u2.Device) -> None:
    """
    Espera hasta que desaparezcan los dos splash screens y aparezca
    el campo de usuario (EditText) de la pantalla de login.

    Splash 1 (logo + fondo azul)  ~2 s
    Splash 2 (logo circular)       ~3 s
    Total estimado: 5 s → timeout conservador de 30 s
    """
    print("[PASO 2] Esperando pantalla de login...")
    campo = d(className="android.widget.EditText")
    if not campo.wait(timeout=30) and not (aceptar_dialogo_permiso(d) and campo.wait(timeout=30)):
        raise RuntimeError(
            "[PASO 2] El campo de usuario no apareció en 30 s.\n"
            "La app puede estar colgada en el splash o no se instaló correctamente."
        )
    print("[PASO 2] Pantalla de login lista.")


# ---------------------------------------------------------------------------
# Paso 3 — Escribir el nombre de usuario
# ---------------------------------------------------------------------------

def paso3_ingresar_usuario(d: u2.Device, usuario: str) -> None:
    """Limpia el campo de usuario y escribe el valor configurado."""
    print(f"[PASO 3] Ingresando usuario: {usuario}")
    campo = d(className="android.widget.EditText")
    campo.clear_text()
    campo.set_text(usuario)
    print("[PASO 3] Usuario ingresado.")


# ---------------------------------------------------------------------------
# Paso 4 — Clic en el botón "INICIAR SESIÓN" (primera pantalla)
# ---------------------------------------------------------------------------

def paso4_clic_iniciar_sesion(d: u2.Device) -> None:
    """
    Hace clic en el botón INICIAR SESIÓN de la pantalla de usuario.
    Usa texto exacto; si no lo encuentra prueba variantes.
    """
    print("[PASO 4] Haciendo clic en INICIAR SESIÓN...")
    btn = d(text=BOTON_INICIAR)
    # La pantalla de login sigue dibujándose tras el splash: el campo de usuario
    # aparece antes que el botón, así que una comprobación instantánea falla a veces.
    if btn.wait(timeout=5):
        btn.click()
        print("[PASO 4] Clic realizado.")
        return

    for variante in ["Iniciar sesión", "Ingresar", "Continuar", "Siguiente"]:
        btn = d(text=variante)
        if btn.exists:
            btn.click()
            print(f"[PASO 4] Clic realizado (variante: '{variante}').")
            return

    raise RuntimeError(
        "[PASO 4] No se encontró el botón INICIAR SESIÓN.\n"
        "Verifica que el campo de usuario esté lleno y la app esté en la pantalla correcta."
    )


# ---------------------------------------------------------------------------
# Paso 5 — Esperar la pantalla de contraseña
# ---------------------------------------------------------------------------

def paso5_esperar_pantalla_password(d: u2.Device, nombre_titular: str = "") -> None:
    """
    Espera que aparezca la pantalla de contraseña.
    Tiempo estimado tras el clic: ~2-3 s.

    Verifica por:
      1. El texto "INGRESAR CONTRASEÑA" (header de la pantalla)
      2. El nombre del titular si se proporcionó en BU_NOMBRE_TITULAR
    """
    print("[PASO 5] Esperando pantalla de contraseña...")
    time.sleep(2)  # pausa base antes del wait

    # Verificar por el header de la pantalla
    header = d(textContains="INGRESAR CONTRASEÑA")
    if header.wait(timeout=10):
        print("[PASO 5] Pantalla de contraseña detectada (header).")
        _verificar_titular(d, nombre_titular)
        return

    # Fallback por el checkbox de la imagen de seguridad, que solo existe en esta
    # pantalla: un EditText no sirve porque la pantalla de login también tiene uno.
    if d(className="android.widget.CheckBox").wait(timeout=5):
        print("[PASO 5] Pantalla de contraseña detectada (checkbox de seguridad).")
        _verificar_titular(d, nombre_titular)
        return

    raise RuntimeError(
        "[PASO 5] La pantalla de contraseña no apareció en el tiempo esperado.\n"
        "Posibles causas: usuario incorrecto, timeout de red, o la app mostró un error.\n"
        f"En pantalla: {textos_en_pantalla(d)}"
    )


def _verificar_titular(d: u2.Device, nombre_titular: str) -> None:
    """Log de verificación: confirma que el nombre del titular coincide."""
    if not nombre_titular:
        return
    partes = nombre_titular.upper().split()
    # Busca al menos la primera palabra del nombre para no depender del orden exacto
    if partes and d(textContains=partes[0]).exists:
        print(f"[PASO 5] Titular verificado: {nombre_titular}")
    else:
        print(f"[PASO 5] ADVERTENCIA: no se encontró '{partes[0]}' en pantalla. "
              "Verifica BU_NOMBRE_TITULAR o que el usuario sea el correcto.")


# ---------------------------------------------------------------------------
# Paso 6 — Confirmar imagen de seguridad (checkbox)
# ---------------------------------------------------------------------------

def paso6_confirmar_imagen_seguridad(d: u2.Device) -> None:
    """
    Hace clic en el checkbox que confirma que la imagen/frase de seguridad
    mostrada es la que el usuario configuró, habilitando el botón de login.
    """
    print("[PASO 6] Confirmando imagen de seguridad...")

    checkbox = d(className="android.widget.CheckBox")
    if not checkbox.wait(timeout=5):
        raise RuntimeError(
            "[PASO 6] No se encontró el checkbox de imagen de seguridad.\n"
            f"En pantalla: {textos_en_pantalla(d)}"
        )

    if checkbox.info.get("checked", False):
        print("[PASO 6] Checkbox ya estaba marcado.")
    else:
        checkbox.click()
        time.sleep(0.5)
        if not d(className="android.widget.CheckBox", checked=True).exists:
            raise RuntimeError("[PASO 6] El checkbox no quedó marcado tras el clic.")
        print("[PASO 6] Checkbox marcado. Imagen de seguridad confirmada.")


# ---------------------------------------------------------------------------
# Paso 7 — Ingresar contraseña y hacer login final
# ---------------------------------------------------------------------------

def paso7_ingresar_password(d: u2.Device, password: str) -> None:
    """
    Escribe la contraseña, cierra el teclado emergente y hace clic en INICIAR SESIÓN.
    Tiempo estimado hasta el dashboard: ~3-5 s.
    """
    print("[PASO 7] Ingresando contraseña...")
    campo = d(className="android.widget.EditText")
    if not campo.wait(timeout=8):
        raise RuntimeError(
            "[PASO 7] No se encontró el campo de contraseña.\n"
            "Verifica que el paso 6 (checkbox) se completó correctamente."
        )
    campo.clear_text()
    campo.set_text(password)
    print("[PASO 7] Contraseña ingresada.")

    # Cerrar el teclado emergente para que el botón INICIAR SESIÓN quede visible
    cerrar_teclado(d)
    time.sleep(0.5)
    print("[PASO 7] Teclado cerrado.")

    # Clic en INICIAR SESIÓN (segunda pantalla)
    btn = d(text=BOTON_INICIAR)
    if not btn.wait(timeout=5):
        raise RuntimeError("[PASO 7] No se encontró el botón INICIAR SESIÓN.")
    btn.click()
    print("[PASO 7] Clic en INICIAR SESIÓN. Esperando dashboard...")

    time.sleep(3)
    _esperar_dashboard(d)


ESPERA_DASHBOARD_S = 60
INDICADORES_DASHBOARD = ["Consolidado", "Cuentas", "Bienvenido", "Saldo", "CAJA"]
BOTONES_DIALOGO_POST_LOGIN = ["CONTINUAR", "Continuar", "Aceptar", "OK"]


def _esperar_dashboard(d: u2.Device) -> None:
    # Se revisan todas las salidas posibles en cada vuelta en lugar de esperar
    # cada indicador por separado: así el cambio de clave obligatorio se detecta
    # antes de pulsar su CONTINUAR, que no es un aviso sino el envío del formulario.
    limite = time.time() + ESPERA_DASHBOARD_S
    while time.time() < limite:
        if d(textMatches=r"(?i).*cambio de clave.*").exists:
            raise CambioDeClaveRequerido(
                "[PASO 7] El banco exige cambiar la contraseña (pantalla CAMBIO DE CLAVE).\n"
                "El cliente debe cambiarla en la app y luego hay que actualizar la clave en Gyros."
            )
        for texto in INDICADORES_DASHBOARD:
            if d(textContains=texto).exists:
                print(f"[PASO 7] Dashboard detectado ('{texto}'). Login exitoso.")
                return
        for txt in BOTONES_DIALOGO_POST_LOGIN:
            btn_alerta = d(text=txt)
            if btn_alerta.exists:
                print(f"[PASO 7] Dialogo post-login cerrado: '{txt}'. En pantalla: {textos_en_pantalla(d)}")
                btn_alerta.click()
                time.sleep(3)
                break
        else:
            time.sleep(1)

    raise RuntimeError(
        "[PASO 7] No se pudo confirmar el ingreso al dashboard.\n"
        "Posibles causas: contraseña incorrecta, sesión bloqueada o timeout de red.\n"
        f"En pantalla: {textos_en_pantalla(d)}"
    )


# ---------------------------------------------------------------------------
# Paso 8 — Leer el saldo disponible desde el dashboard
# ---------------------------------------------------------------------------

def paso8_leer_saldo(d: u2.Device) -> str:
    """
    Extrae el saldo de la cuenta de la pantalla de Consolidado de Cuentas.

    La app muestra el saldo como un número (ej: "5.11") dentro de un
    TextView justo debajo del número de cuenta y encima de "ÚLTIMOS 12 MOVIMIENTOS".
    """
    import re
    print("[PASO 8] Leyendo saldo disponible...")
    time.sleep(1)

    # Intentar por resourceId conocidos de la app
    selectores_id = [
        {"resourceIdMatches": ".*saldo.*"},
        {"resourceIdMatches": ".*balance.*"},
        {"resourceIdMatches": ".*amount.*"},
        {"resourceIdMatches": ".*monto.*"},
    ]
    for sel in selectores_id:
        elem = d(**sel)
        if elem.exists:
            texto = elem.get_text().strip()
            if texto and re.match(r"[\d,\.]+", texto):
                print(f"[PASO 8] Saldo encontrado (resourceId): {texto}")
                return texto

    # Buscar el TextView con formato numérico monetario en toda la jerarquía
    hierarchy = d.dump_hierarchy()
    montos = re.findall(r'text="(\d{1,3}(?:[,\.]\d{3})*(?:[,\.]\d{1,2})?)"', hierarchy)
    # Filtrar cadenas que sean claramente un monto (tienen punto o coma decimal)
    montos_validos = [m for m in montos if re.search(r'[,\.]\d{1,2}$', m)]
    if montos_validos:
        saldo = montos_validos[0]
        print(f"[PASO 8] Saldo encontrado (jerarquía XML): {saldo}")
        return saldo

    # Último recurso: cualquier número en la jerarquía
    todos = re.findall(r'text="(\d[\d,\.]+)"', hierarchy)
    if todos:
        saldo = todos[0]
        print(f"[PASO 8] Saldo encontrado (patrón numérico): {saldo}")
        return saldo

    raise RuntimeError(
        "[PASO 8] No se pudo extraer el saldo de la pantalla.\n"
        f"En pantalla: {textos_en_pantalla(d)}"
    )


def saldo_a_numero(texto: str) -> Decimal:
    """
    "1.250,50" o "1250.50" -> Decimal("1250.50"). Misma regla que
    gyrosfe/api/consulta_saldo.php: la coma pasa a punto y solo el último
    punto queda como separador decimal.
    """
    normalizado = texto.strip().replace(",", ".")
    normalizado = re.sub(r"\.(?=.*\.)", "", normalizado)
    try:
        return Decimal(normalizado)
    except InvalidOperation:
        raise ValueError(f"Saldo ilegible: {texto!r}") from None


# ---------------------------------------------------------------------------
# Paso 25 — Volver al dashboard desde el comprobante de la transferencia
#
# El ATM lee el saldo después de debitar sin un segundo login. paso8 toma el
# primer monto de la pantalla, así que leerlo fuera del dashboard devolvería
# el monto del comprobante: por eso la detección exige un texto propio del
# Consolidado y no los indicadores amplios del login ("Saldo", "CAJA"), que
# también aparecen en el comprobante y en el formulario.
#
# En el menú lateral "Inicio" es el encabezado de un submenú: tocarlo solo lo
# despliega o lo pliega y el menú queda abierto. La opción que navega es
# "Consolidado de Cuentas", dentro de ese submenú (captura del 02-12-2026).
# Como ese ítem también dice "Consolidado", el dashboard exige el menú cerrado.
# ---------------------------------------------------------------------------

DASHBOARD_ESTRICTO = r"(?i).*(consolidado|[uú]ltimos \d+ movimientos).*"
MENU_INICIO = "Inicio"
ITEM_MENU_DASHBOARD = r"(?i)^\s*consolidado de cuentas\s*$"
RESPUESTA_NO_SALIR = ["NO", "No", "CANCELAR", "Cancelar"]
ESPERA_DASHBOARD_PASO25_S = 15


def en_dashboard(d: u2.Device) -> bool:
    return (
        d(textMatches=DASHBOARD_ESTRICTO).exists
        and not d(textContains="EXITOSAMENTE").exists
        and not _menu_lateral_abierto(d)
    )


def _menu_lateral_abierto(d: u2.Device) -> bool:
    return d(description="Close navigation drawer").exists


def _volver_por_menu(d: u2.Device) -> bool:
    menu_btn = d(className="android.widget.ImageButton", description="Open navigation drawer")
    if not menu_btn.wait(timeout=5):
        print("[PASO 25] Botón del menú lateral no encontrado.")
        return False
    menu_btn.click()
    time.sleep(1)
    item = d(textMatches=ITEM_MENU_DASHBOARD)
    # El submenú queda desplegado si ya se usó en esta sesión: tocar de nuevo
    # "Inicio" lo plegaría.
    if not item.exists:
        encabezado = d(text=MENU_INICIO)
        if encabezado.wait(timeout=5):
            encabezado.click()
            time.sleep(1)
    if not item.wait(timeout=5):
        print(f"[PASO 25] 'Consolidado de Cuentas' no hallado en el menú. En pantalla: {textos_en_pantalla(d)}")
        d.press("back")
        time.sleep(1)
        return False
    print(f"[PASO 25] Menú lateral → '{item.get_text().strip()}'.")
    item.click()
    inicio = time.time()
    if _esperar_dashboard_limpio(d, ESPERA_DASHBOARD_PASO25_S):
        print(f"[PASO 25] Dashboard por menú en {time.time() - inicio:.1f} s.")
        return True
    print(f"[PASO 25] Tras {ESPERA_DASHBOARD_PASO25_S} s sigue sin dashboard. En pantalla: {textos_en_pantalla(d)}")
    # Este estado es el que hay que entender para calibrar el paso, así que se guarda
    # aunque el respaldo con BACK termine bien.
    guardar_captura(d, "atm-paso25-tras-menu", getattr(d, "serial", "") or "")
    return False


def _esperar_dashboard_limpio(d: u2.Device, timeout: float) -> bool:
    # Tras tocar "Inicio" la app muestra el Consolidado mientras el WebView del
    # comprobante sigue un momento en la jerarquía (prueba del 02-12-2026): una
    # sola comprobación cae en esa ventana y manda al respaldo con BACK.
    limite = time.time() + timeout
    while time.time() < limite:
        if en_dashboard(d):
            return True
        time.sleep(0.5)
    return False


def _volver_con_back(d: u2.Device) -> bool:
    for intento in range(1, 4):
        d.press("back")
        time.sleep(2)
        for texto in RESPUESTA_NO_SALIR:
            # Un BACK de más en el dashboard ofrece salir de la app.
            if d(text=texto).exists:
                d(text=texto).click()
                time.sleep(1)
                break
        if en_dashboard(d):
            print(f"[PASO 25] Dashboard tras {intento} BACK.")
            return True
        print(f"[PASO 25] BACK {intento}: aún sin dashboard. En pantalla: {textos_en_pantalla(d)}")
    return False


def paso25_volver_al_dashboard(d: u2.Device) -> None:
    print(f"[PASO 25] Volviendo al dashboard. En pantalla: {textos_en_pantalla(d)}")
    if en_dashboard(d) or _volver_por_menu(d) or _volver_con_back(d):
        print("[PASO 25] En el dashboard.")
        return
    raise RuntimeError(
        "[PASO 25] No se pudo volver al dashboard tras la transferencia.\n"
        f"En pantalla: {textos_en_pantalla(d)}"
    )


# ---------------------------------------------------------------------------
# Paso 9 — Cerrar sesión (botón off en la barra superior)
# ---------------------------------------------------------------------------

def _boton_logout(d: u2.Device):
    """
    El ícono ⏻ no tiene resource-id ni content-desc (la app los ofusca), pero en la barra
    superior es siempre el ImageView clicable pegado a la izquierda del Spinner, a 48 dp del
    borde derecho. Una coordenada fija solo sirve para una resolución: (580, 122) cae fuera
    de la pantalla en los teléfonos de 480 px de ancho.
    """
    spinner = d(className="android.widget.Spinner", packageName=APP_PACKAGE)
    if not spinner.exists:
        return None
    return spinner.left(className="android.widget.ImageView", clickable=True, packageName=APP_PACKAGE)


def paso9_cerrar_sesion(d: u2.Device) -> None:
    """
    Hace clic en el botón de logout (ícono ⏻) ubicado en la barra superior.
    Si aparece un diálogo de confirmación, acepta.
    """
    print("[PASO 9] Cerrando sesión...")

    boton = _boton_logout(d)
    if boton is not None:
        boton.click()
    else:
        # Respaldo: centro del ⏻ en el ZTE Blade A34 (720x1612), donde se calibró originalmente
        print("[PASO 9] ADVERTENCIA: botón de logout no encontrado por selector; uso la coordenada (580, 122).")
        d.click(580, 122)
    time.sleep(1)

    # Manejar diálogo de confirmación si aparece
    for txt in ["Aceptar", "ACEPTAR", "Sí", "SI", "Salir", "SALIR", "OK", "Confirmar"]:
        btn = d(text=txt)
        if btn.exists:
            btn.click()
            print(f"[PASO 9] Confirmación de cierre de sesión: '{txt}'")
            time.sleep(2)
            break

    # Verificar que volvió a la pantalla de login
    if d(textContains="INICIAR SESIÓN CON").wait(timeout=8):
        print("[PASO 9] Sesión cerrada. Pantalla de login visible.")
    else:
        print("[PASO 9] ADVERTENCIA: no se pudo confirmar el cierre de sesión.")


# ---------------------------------------------------------------------------
# Paso 10 — Cerrar la aplicación completamente
# ---------------------------------------------------------------------------

def paso10_cerrar_app(d: u2.Device) -> None:
    """Detiene el proceso de UNImóvil Plus en el dispositivo."""
    print("[PASO 10] Cerrando la aplicación...")
    d.app_stop(APP_PACKAGE)
    time.sleep(1)
    print("[PASO 10] Aplicación cerrada.")
