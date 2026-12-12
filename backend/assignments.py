"""Asignaciones de vacaciones: repositorio y reglas de negocio.

La tabla ``dbo.asignacion_vacaciones`` tiene una fila por asignación con los tres
períodos "aplanados" (``periodo1_fecha1``... ``periodo3_dias3``). La interfaz, en
cambio, trabaja con una lista de períodos. Este módulo traduce en los dos
sentidos para que el resto del sistema no sepa de esa forma aplanada.

Los datos que llegan del navegador **nunca** se escriben sin validar: los días y
los totales se recalculan aquí a partir de las fechas, no se aceptan del cliente.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from colmena import EMPRESA_COLMENA, dia_31_habil, sabado_habil
from db import Database, DatabaseUnavailable
from dias_inhabiles import dias_habiles
from employees import empresa_de_unes, unes_del_grupo
from filial import normalizar_cedula
from security import ValidationError
from temporales import dias_temporales

logger = logging.getLogger(__name__)

TABLA = "dbo.asignacion_vacaciones"

ESTADO_PENDIENTE = "pendiente"
ESTADO_APROBADA = "aprobada"
ESTADO_RECHAZADA = "rechazada"
# Hay períodos decididos de forma distinta: la asignación todavía no se puede
# dar por aprobada ni por rechazada en bloque.
ESTADO_EN_VERIFICACION = "en_verificacion"
ESTADOS_VALIDOS = (
    ESTADO_PENDIENTE,
    ESTADO_APROBADA,
    ESTADO_RECHAZADA,
    ESTADO_EN_VERIFICACION,
)

# Decisión por período. Se guarda en las columnas
# ``aprobacion_rechazo_f1``...``f3`` (VARCHAR(50)) y sólo admite estos dos
# valores; vacío significa que ese período todavía no tiene decisión.
DECISIONES_PERIODO_VALIDAS = (ESTADO_APROBADA, ESTADO_RECHAZADA)
COLUMNAS_DECISION_PERIODO = (
    "aprobacion_rechazo_f1",
    "aprobacion_rechazo_f2",
    "aprobacion_rechazo_f3",
)

# Anchos reales de las columnas de texto que recibe este módulo.
IDENTIFICACION_MAX = 50
EMPLEADO_MAX = 150
CARGO_MAX = 100
DESC_UNES_MAX = 255
UNES_MAX = 10
CORREO_MAX = 150
OBSERVACIONES_MAX = 4000
MOTIVO_MAX = 4000
TH_MAX = 100

_COLUMNAS = (
    "id, identificacion, empleado, cargo, desc_unes, unes, correo, estado_asignacion, "
    "dias_a_corte, observaciones, "
    "periodo1_fecha1, periodo1_fecha2, periodo1_dias1, "
    "periodo2_fecha1, periodo2_fecha2, periodo2_dias2, "
    "periodo3_fecha1, periodo3_fecha2, periodo3_dias3, "
    "aprobacion_rechazo_f1, aprobacion_rechazo_f2, aprobacion_rechazo_f3, "
    "fecha_regreso, fecha_reintegro_lab, total_dias_empleado, motivo_rechazo, th_asignacion, "
    "fecha_registro, fecha_update"
)

_SELECT_TODAS = f"SELECT {_COLUMNAS} FROM {TABLA} ORDER BY fecha_registro DESC, id DESC"
_SELECT_UNA = f"SELECT {_COLUMNAS} FROM {TABLA} WHERE id = ?"

# La cédula se compara normalizada, igual que en `filial.normalizar_cedula`:
# sin espacios y sin la parte decimal que arrastran algunos registros históricos
# (``1015407464.0``). Así una asignación nueva encuentra la que ya existe y no
# se crea una segunda fila para el mismo colaborador.
_CEDULA_NORMALIZADA = (
    "LTRIM(RTRIM(CASE WHEN CHARINDEX('.', identificacion) > 0 "
    "THEN LEFT(identificacion, CHARINDEX('.', identificacion) - 1) "
    "ELSE identificacion END))"
)
_SELECT_POR_IDENTIFICACION = (
    f"SELECT {_COLUMNAS} FROM {TABLA} "
    f"WHERE {_CEDULA_NORMALIZADA} = ? "
    "ORDER BY fecha_registro DESC, id DESC"
)
# ``UPDLOCK/HOLDLOCK`` serializa dos altas simultáneas del mismo colaborador:
# sin el bloqueo, dos peticiones podrían no ver la fila y ambas insertarían.
_SELECT_ID_POR_IDENTIFICACION = (
    f"SELECT TOP 1 id FROM {TABLA} WITH (UPDLOCK, HOLDLOCK) "
    f"WHERE {_CEDULA_NORMALIZADA} = ? "
    "ORDER BY fecha_registro DESC, id DESC"
)

_INSERT = (
    f"INSERT INTO {TABLA} ("
    "identificacion, empleado, cargo, desc_unes, unes, correo, estado_asignacion, "
    "dias_a_corte, observaciones, "
    "periodo1_fecha1, periodo1_fecha2, periodo1_dias1, "
    "periodo2_fecha1, periodo2_fecha2, periodo2_dias2, "
    "periodo3_fecha1, periodo3_fecha2, periodo3_dias3, "
    "aprobacion_rechazo_f1, aprobacion_rechazo_f2, aprobacion_rechazo_f3, "
    "fecha_regreso, fecha_reintegro_lab, "
    "total_dias_empleado, motivo_rechazo, th_asignacion, "
    "fecha_registro, fecha_update"
    ") OUTPUT INSERTED.id VALUES (" + ", ".join(["?"] * 28) + ")"
)

_UPDATE_PERIODOS = (
    f"UPDATE {TABLA} SET "
    "observaciones = ?, "
    "periodo1_fecha1 = ?, periodo1_fecha2 = ?, periodo1_dias1 = ?, "
    "periodo2_fecha1 = ?, periodo2_fecha2 = ?, periodo2_dias2 = ?, "
    "periodo3_fecha1 = ?, periodo3_fecha2 = ?, periodo3_dias3 = ?, "
    "aprobacion_rechazo_f1 = NULL, aprobacion_rechazo_f2 = NULL, "
    "aprobacion_rechazo_f3 = NULL, "
    "fecha_regreso = ?, fecha_reintegro_lab = ?, total_dias_empleado = ?, dias_a_corte = ?, "
    "estado_asignacion = ?, motivo_rechazo = NULL, "
    "th_asignacion = ?, fecha_update = GETDATE() "
    "WHERE id = ?"
)

# Alta repetida del mismo colaborador: en lugar de insertar otra fila se
# reemplazan sus datos y períodos. Es la misma operación que un alta nueva, pero
# conserva el radicado (`id`) y `fecha_registro`; la decisión anterior se limpia
# porque las fechas cambiaron.
_UPDATE_ASIGNACION = (
    f"UPDATE {TABLA} SET "
    "identificacion = ?, empleado = ?, cargo = ?, desc_unes = ?, unes = ?, correo = ?, "
    "estado_asignacion = ?, dias_a_corte = ?, observaciones = ?, "
    "periodo1_fecha1 = ?, periodo1_fecha2 = ?, periodo1_dias1 = ?, "
    "periodo2_fecha1 = ?, periodo2_fecha2 = ?, periodo2_dias2 = ?, "
    "periodo3_fecha1 = ?, periodo3_fecha2 = ?, periodo3_dias3 = ?, "
    "aprobacion_rechazo_f1 = NULL, aprobacion_rechazo_f2 = NULL, "
    "aprobacion_rechazo_f3 = NULL, "
    "fecha_regreso = ?, fecha_reintegro_lab = ?, total_dias_empleado = ?, "
    "motivo_rechazo = NULL, th_asignacion = ?, fecha_update = GETDATE() "
    "WHERE id = ?"
)

_UPDATE_DECISION = (
    f"UPDATE {TABLA} SET estado_asignacion = ?, motivo_rechazo = ?, "
    "observaciones = COALESCE(?, observaciones), th_asignacion = ?, "
    "aprobacion_rechazo_f1 = ?, aprobacion_rechazo_f2 = ?, aprobacion_rechazo_f3 = ?, "
    "fecha_update = GETDATE() WHERE id = ?"
)

_DELETE = f"DELETE FROM {TABLA} WHERE id = ?"


# --------------------------------------------------------------------------
# Conversión de valores
# --------------------------------------------------------------------------


def _a_iso(valor: Any) -> str | None:
    """``date``/``datetime`` → ``aaaa-mm-dd``; el resto se deja pasar."""
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return valor.date().isoformat()
    if isinstance(valor, date):
        return valor.isoformat()
    return str(valor)


def _a_iso_completo(valor: Any) -> str | None:
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return valor.isoformat()
    if isinstance(valor, date):
        return valor.isoformat()
    return str(valor)


def _a_date(valor: Any, campo: str) -> date | None:
    """``aaaa-mm-dd`` → ``date``. Se valida aquí, no en el driver."""
    if valor in (None, ""):
        return None
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    try:
        return date.fromisoformat(str(valor))
    except ValueError as exc:
        raise ValidationError("FECHA_INVALIDA", f"La fecha de {campo} no es válida.") from exc


def _texto(valor: Any, campo: str, maximo: int, *, obligatorio: bool = False) -> str | None:
    if valor is None:
        if obligatorio:
            raise ValidationError("CAMPO_REQUERIDO", f"Falta {campo}.")
        return None
    texto = " ".join(str(valor).split()) if "\n" not in str(valor) else str(valor).strip()
    if not texto:
        if obligatorio:
            raise ValidationError("CAMPO_REQUERIDO", f"Falta {campo}.")
        return None
    if len(texto) > maximo:
        raise ValidationError("CAMPO_LARGO", f"{campo} no puede superar {maximo} caracteres.")
    return texto


def _numero(valor: Any, campo: str, *, maximo: float = 3650.0) -> float | None:
    """Número con decimales, no negativo y dentro de rango.

    Los días a corte llegan con un decimal desde la vista (7.2), así que el
    validador de enteros los truncaría en silencio.
    """
    if valor in (None, ""):
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError) as exc:
        raise ValidationError("NUMERO_INVALIDO", f"{campo} debe ser un número.") from exc
    if numero != numero or numero in (float("inf"), float("-inf")):  # NaN o infinito
        raise ValidationError("NUMERO_INVALIDO", f"{campo} debe ser un número.")
    if numero < 0 or numero > maximo:
        raise ValidationError("NUMERO_FUERA_RANGO", f"{campo} está fuera del rango permitido.")
    return numero


# --------------------------------------------------------------------------
# Modelo de lectura
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Periodo:
    inicio: str | None
    fin: str | None
    dias: int | None
    decision: str | None = None


def _normalizar_decision_periodo(valor: Any) -> str | None:
    """Valor de la columna → ``aprobada``/``rechazada``/``None``.

    Se toleran mayúsculas, espacios y las variantes ``aprobado``/``rechazado``
    porque las columnas son VARCHAR y pueden haberse llenado a mano; cualquier
    valor desconocido se trata como «sin decisión» en lugar de inventar estado.
    """
    texto = str(valor or "").strip().lower()
    if texto.startswith("aprob"):
        return ESTADO_APROBADA
    if texto.startswith("rechaz"):
        return ESTADO_RECHAZADA
    return None


def _periodos_desde_fila(fila: Any) -> list[Periodo]:
    """Arma los tres períodos desde las columnas aplanadas."""
    generados = []
    for numero, col_dias in ((1, "periodo1_dias1"), (2, "periodo2_dias2"), (3, "periodo3_dias3")):
        generados.append(
            Periodo(
                inicio=_a_iso(fila[f"periodo{numero}_fecha1"]),
                fin=_a_iso(fila[f"periodo{numero}_fecha2"]),
                dias=fila[col_dias],
                decision=_normalizar_decision_periodo(
                    fila[COLUMNAS_DECISION_PERIODO[numero - 1]]
                ),
            )
        )
    return generados


def fila_a_dict(fila: Any) -> dict[str, Any]:
    """Fila de la tabla → objeto que consume el frontend.

    ``dias_a_corte`` guarda **el resultado del cálculo**: días a corte menos días
    asignados, en ese orden. Positivo significa que al colaborador le quedan días
    por disfrutar sobre lo programado; negativo, que programó más de los que
    tiene. Se calcula en el servidor y se persiste al crear la asignación y al
    cambiar sus períodos, para que la tabla, los modales, el reporte y la base no
    puedan discrepar.

    El campo se llama ``diasAUsar`` en la respuesta porque es el nombre con el
    que se muestra; en la base conserva el nombre de la columna.
    """
    total = fila["total_dias_empleado"]
    guardado = fila["dias_a_corte"]
    total_dias = float(total) if total is not None else 0.0
    dias_a_corte = float(guardado) if guardado is not None else 0.0

    return {
        "id": int(fila["id"]),
        "identificacion": normalizar_cedula(fila["identificacion"]),
        "empleado": str(fila["empleado"] or ""),
        "cargo": str(fila["cargo"] or ""),
        "descUnes": str(fila["desc_unes"] or ""),
        "unes": str(fila["unes"] or ""),
        "correo": str(fila["correo"] or ""),
        "estado": str(fila["estado_asignacion"] or ESTADO_PENDIENTE),
        "diasACorte": round(dias_a_corte, 1),
        "diasAUsar": round(dias_a_corte, 1),
        "observaciones": fila["observaciones"],
        "periodos": [
            {"inicio": p.inicio, "fin": p.fin, "dias": p.dias, "decision": p.decision}
            for p in _periodos_desde_fila(fila)
        ],
        # Las mismas decisiones con el nombre de la columna, para quien consuma
        # la API sin recorrer la lista de períodos.
        "aprobacionRechazoF1": _normalizar_decision_periodo(fila["aprobacion_rechazo_f1"]),
        "aprobacionRechazoF2": _normalizar_decision_periodo(fila["aprobacion_rechazo_f2"]),
        "aprobacionRechazoF3": _normalizar_decision_periodo(fila["aprobacion_rechazo_f3"]),
        "fechaRegreso": _a_iso(fila["fecha_regreso"]),
        # El mismo valor con el nombre que usa la interfaz, que es también el que
        # acepta el payload de entrada.
        "fechaIngreso": _a_iso(fila["fecha_regreso"]),
        # Fecha elegida a mano para el reintegro a labores; no se deriva de los
        # períodos porque puede diferir del día siguiente al último.
        "fechaReintegroLab": _a_iso(fila["fecha_reintegro_lab"]),
        "totalDias": round(total_dias, 1),
        "motivoRechazo": fila["motivo_rechazo"],
        "thAsignacion": fila["th_asignacion"],
        "fechaRegistro": _a_iso_completo(fila["fecha_registro"]),
        "fechaUpdate": _a_iso_completo(fila["fecha_update"]),
    }


# --------------------------------------------------------------------------
# Validación de la entrada
# --------------------------------------------------------------------------


def normalizar_periodos(
    periodos: Any, *, minimo: int = 1, identificacion: str = "", empresa: str = ""
) -> tuple[list[dict[str, Any]], int]:
    """Valida los tres períodos y **calcula los días a partir de las fechas**.

    El total no se acepta del cliente: se recalcula aquí. Si se confiara en el
    número que envía el navegador, cualquiera podría guardar "0 días" para un
    período de dos semanas.

    ``identificacion`` sirve para consultar ``SABADO HABIL`` en el archivo de
    Colmena: si el colaborador no trabaja sábados, esos días no suman.
    ``empresa`` es el primer dígito de la UNE (``'4-301'`` → ``4``): ``DIA 31
    HABIL`` sólo se aplica cuando es la empresa 4 (Colmena). Para cualquier otra
    cédula o empresa el cálculo es el general.

    Devuelve ``(periodos, total_dias)``.
    """
    if not isinstance(periodos, list) or len(periodos) > 3:
        raise ValidationError("PERIODOS_INVALIDOS", "Se esperan hasta tres períodos.")

    # Se consultan una vez por asignación, no una vez por período.
    sabado = sabado_habil(identificacion)
    dia31 = dia_31_habil(identificacion) if empresa == EMPRESA_COLMENA else None

    normalizados: list[dict[str, Any]] = []
    for indice, bruto in enumerate(periodos):
        if not isinstance(bruto, dict):
            raise ValidationError("PERIODOS_INVALIDOS", "El formato de los períodos no es válido.")
        inicio = _a_date(bruto.get("inicio"), f"inicio del período {indice + 1}")
        fin = _a_date(bruto.get("fin"), f"fin del período {indice + 1}")

        if inicio is None and fin is None:
            normalizados.append({"inicio": None, "fin": None, "dias": None})
            continue
        if inicio is None or fin is None:
            raise ValidationError(
                "PERIODO_INCOMPLETO",
                f"El período {indice + 1} necesita fecha de inicio y de fin.",
            )
        if fin < inicio:
            raise ValidationError(
                "RANGO_INVERTIDO",
                f"La fecha de fin del período {indice + 1} es anterior a la de inicio.",
            )
        # Días inclusivos (del 1 al 5 son 5 días) menos los domingos y festivos
        # de `fechas_inactivas.json`: los inactivos no se disfrutan como
        # vacaciones. Para un empleado de Colmena con `SABADO HABIL = NO`, los
        # sábados tampoco cuentan, y con `DIA 31 HABIL = NO` tampoco el día 31.
        # Es la misma regla que aplica la interfaz, con la misma lista, para que
        # lo guardado y lo mostrado no puedan discrepar.
        normalizados.append(
            {
                "inicio": inicio,
                "fin": fin,
                "dias": dias_habiles(
                    inicio, fin, sabado_habil=sabado, dia_31_habil=dia31
                ),
            }
        )

    while len(normalizados) < 3:
        normalizados.append({"inicio": None, "fin": None, "dias": None})

    programados = [p for p in normalizados if p["dias"] is not None]
    if len(programados) < minimo:
        raise ValidationError("SIN_PERIODOS", "Programa al menos un período de vacaciones.")

    # Cruces: el error que descuadra el total y la nómina.
    for i in range(len(programados)):
        for j in range(i + 1, len(programados)):
            a, b = programados[i], programados[j]
            if a["inicio"] <= b["fin"] and b["inicio"] <= a["fin"]:
                raise ValidationError(
                    "PERIODOS_CRUZADOS",
                    "Dos períodos se cruzan. Revisa las fechas antes de guardar.",
                )

    total = sum(p["dias"] for p in programados)
    return normalizados, total


def validar_datos_empleado(payload: dict[str, Any]) -> dict[str, Any]:
    """Valida los datos del colaborador de una asignación nueva.

    ``diasACorte`` es el corte que trae la vista del colaborador —o el campo
    ``DIAS`` de ``temporales.json`` para los temporales de Colmena—. Es la
    entrada del cálculo; lo que se persiste en la columna ``dias_a_corte`` es el
    resultado, y de eso se encarga el servicio.
    """
    identificacion = _texto(
        payload.get("identificacion"), "la identificación", IDENTIFICACION_MAX, obligatorio=True
    )
    empleado = _texto(payload.get("empleado"), "el nombre del colaborador", EMPLEADO_MAX, obligatorio=True)
    return {
        # Los registros históricos guardan la cédula sin decimales; se normaliza
        # al entrar para que un alta nueva no agregue otra variante del mismo
        # número (`1015407464.0`) y el cruce con la vista siga encontrándola.
        "identificacion": normalizar_cedula(identificacion) or identificacion,
        "empleado": empleado,
        "cargo": _texto(payload.get("cargo"), "el cargo", CARGO_MAX) or "",
        "desc_unes": _texto(payload.get("descUnes"), "la descripción de UNES", DESC_UNES_MAX) or "",
        "unes": _texto(payload.get("unes"), "la UNES", UNES_MAX) or "",
        "correo": _texto(payload.get("correo"), "el correo", CORREO_MAX),
        # El corte puede traer decimales (7.2 en la vista), así que se acepta
        # como número, no como entero.
        "dias_a_corte": _numero(payload.get("diasACorte"), "los días a corte") or 0.0,
        "observaciones": _texto(payload.get("observaciones"), "las observaciones", OBSERVACIONES_MAX),
        # Fecha de reintegro a labores: la elige quien registra la asignación.
        # Es opcional, pero si viene se valida aquí para no guardar basura.
        "fecha_reintegro_lab": _a_date(payload.get("fechaReintegroLab"), "reintegro a labores"),
    }


def fecha_regreso_sugerida(periodos: list[dict[str, Any]]) -> date | None:
    """Día siguiente al último día programado.

    Se calcula, no se pide: la persona vuelve a trabajar al día siguiente de
    terminar sus vacaciones salvo que indique otra cosa.
    """
    fines = [p["fin"] for p in periodos if p.get("fin") is not None]
    if not fines:
        return None
    return max(fines) + timedelta(days=1)


def validar_periodos_entrantes(
    payload: dict[str, Any], *, identificacion: str = "", empresa: str = ""
) -> dict[str, Any]:
    """Valida lo que llega al guardar períodos de una asignación existente."""
    periodos, total = normalizar_periodos(
        payload.get("periodos"), identificacion=identificacion, empresa=empresa
    )
    fecha_regreso = _a_date(payload.get("fechaIngreso"), "ingreso") or fecha_regreso_sugerida(periodos)
    return {
        "periodos": periodos,
        "total_dias": total,
        "fecha_regreso": fecha_regreso,
        # Reintegro a labores elegido a mano; no se deriva de los períodos.
        "fecha_reintegro_lab": _a_date(payload.get("fechaReintegroLab"), "reintegro a labores"),
        "observaciones": _texto(payload.get("observaciones"), "las observaciones", OBSERVACIONES_MAX),
    }


def normalizar_decisiones_periodo(
    payload: dict[str, Any], actual: dict[str, Any]
) -> list[str | None]:
    """Valida la decisión de cada período y devuelve siempre tres posiciones.

    La clave ``decisionesPeriodos`` es una lista alineada con los tres períodos:
    ``"aprobada"``, ``"rechazada"`` o ``None``. Si el cliente no la envía se
    conservan las decisiones que ya estaban guardadas, para que una llamada
    antigua que sólo manda la decisión global no borre el detalle por período.

    Sólo se admite decidir períodos que tengan fechas: aprobar un período vacío
    dejaría un registro que no corresponde a ninguna vacación.
    """
    periodos_actuales = actual.get("periodos") or []
    if "decisionesPeriodos" not in payload or payload.get("decisionesPeriodos") is None:
        guardadas = [
            _normalizar_decision_periodo((periodos_actuales[i] or {}).get("decision"))
            if i < len(periodos_actuales)
            else None
            for i in range(3)
        ]
        return guardadas

    bruto = payload.get("decisionesPeriodos")
    if not isinstance(bruto, list) or len(bruto) > 3:
        raise ValidationError(
            "DECISIONES_PERIODO_INVALIDAS",
            "La decisión por período debe tener hasta tres valores.",
        )

    decisiones: list[str | None] = []
    for indice in range(3):
        valor = bruto[indice] if indice < len(bruto) else None
        if isinstance(valor, dict):
            valor = valor.get("decision")
        texto = str(valor or "").strip().lower()
        if not texto:
            decisiones.append(None)
            continue
        canonica = _normalizar_decision_periodo(texto)
        if canonica is None:
            raise ValidationError(
                "DECISION_PERIODO_INVALIDA",
                f"La decisión del período {indice + 1} debe ser aprobar o rechazar.",
            )
        periodo = periodos_actuales[indice] if indice < len(periodos_actuales) else None
        if not periodo or periodo.get("dias") is None:
            raise ValidationError(
                "PERIODO_SIN_PROGRAMAR",
                f"El período {indice + 1} no está programado y no admite una decisión.",
            )
        decisiones.append(canonica)
    return decisiones


def _indices_programados(periodos: list[dict[str, Any]]) -> list[int]:
    """Posiciones de los períodos que tienen días programados."""
    return [
        indice
        for indice in range(3)
        if indice < len(periodos) and (periodos[indice] or {}).get("dias") is not None
    ]


def decisiones_uniformes(
    periodos: list[dict[str, Any]], decision: str
) -> list[str | None]:
    """Decisión para todos los períodos programados; los vacíos quedan en ``None``."""
    return [
        decision if indice in _indices_programados(periodos) else None
        for indice in range(3)
    ]


def estado_derivado(
    periodos: list[dict[str, Any]], decisiones: list[str | None]
) -> str:
    """Estado de la asignación a partir de la decisión de sus períodos.

    Reglas del negocio:
      * todos los períodos programados aprobados → ``aprobada``;
      * todos los períodos programados rechazados → ``rechazada``;
      * hay al menos un rechazo, pero no todos → ``en_verificacion``;
      * todavía no hay rechazos ni están todos aprobados → ``pendiente``.
    """
    indices = _indices_programados(periodos)
    if not indices:
        return ESTADO_PENDIENTE

    valores = [decisiones[indice] if indice < len(decisiones) else None for indice in indices]
    if all(valor == ESTADO_APROBADA for valor in valores):
        return ESTADO_APROBADA
    if all(valor == ESTADO_RECHAZADA for valor in valores):
        return ESTADO_RECHAZADA
    if any(valor == ESTADO_RECHAZADA for valor in valores):
        return ESTADO_EN_VERIFICACION
    return ESTADO_PENDIENTE


# --------------------------------------------------------------------------
# Repositorio
# --------------------------------------------------------------------------


class AssignmentRepository:
    """Único punto que lee y escribe ``dbo.asignacion_vacaciones``."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def listar(self) -> list[dict[str, Any]]:
        """Todas las asignaciones registradas, sin recortar la lista.

        El tablero cruza estas filas con la plantilla por cédula: si la consulta
        se quedara con las primeras 500 (el tope por defecto de
        :meth:`Database.query_named`), las asignaciones más antiguas dejarían de
        existir para la pantalla y el colaborador aparecería «sin programar»
        aunque su registro sí esté en la base. La tabla completa es la fuente
        para ese cruce, así que se pide sin límite.
        """
        return [
            fila_a_dict(fila)
            for fila in self._database.query_named(_SELECT_TODAS, limit=0)
        ]

    def obtener(self, assignment_id: int) -> dict[str, Any] | None:
        filas = self._database.query_named(_SELECT_UNA, (assignment_id,))
        return fila_a_dict(filas[0]) if filas else None

    def listar_por_identificacion(self, identificacion: str) -> list[dict[str, Any]]:
        """Asignaciones del colaborador, de la más reciente a la más antigua.

        La comparación es por cédula normalizada, no por el texto crudo: un
        registro histórico pudo guardarse como ``1015407464.0`` y la vista
        devolver ``1015407464``.
        """
        clave = normalizar_cedula(identificacion)
        if not clave:
            return []
        return [
            fila_a_dict(fila)
            for fila in self._database.query_named(
                _SELECT_POR_IDENTIFICACION, (clave,), limit=0
            )
        ]

    def crear(
        self,
        datos: dict[str, Any],
        periodos: list[dict[str, Any]],
        total: int,
        fecha_regreso: date,
        th: str,
    ) -> tuple[int, bool]:
        """Registra o reemplaza la asignación del colaborador.

        Devuelve ``(id, creada)``. Si ya existe una asignación para la misma
        cédula se **actualiza** en lugar de insertar otra fila: dos peticiones
        del mismo alta (un doble clic, un reintento de la red o volver a
        programar las fechas) no pueden dejar registros duplicados en la base.

        La búsqueda y la escritura van en la misma transacción y con
        ``UPDLOCK/HOLDLOCK`` para que dos altas simultáneas tampoco se cuelen
        entre el ``SELECT`` y el ``INSERT``.
        """
        datos_comunes = (
            datos["identificacion"],
            datos["empleado"],
            datos["cargo"],
            datos["desc_unes"],
            datos["unes"],
            datos["correo"],
            ESTADO_PENDIENTE,
            datos["dias_a_corte"],
            datos["observaciones"],
            periodos[0]["inicio"], periodos[0]["fin"], periodos[0]["dias"],
            periodos[1]["inicio"], periodos[1]["fin"], periodos[1]["dias"],
            periodos[2]["inicio"], periodos[2]["fin"], periodos[2]["dias"],
        )
        valores_alta = (
            *datos_comunes,
            None, None, None,
            fecha_regreso,
            datos.get("fecha_reintegro_lab"),
            total,
            None,
            th,
            datetime.now(),
            datetime.now(),
        )
        valores_actualizacion = (
            *datos_comunes,
            fecha_regreso,
            datos.get("fecha_reintegro_lab"),
            total,
            th,
        )

        with self._database.cursor(commit=True) as cursor:
            cursor.execute(
                _SELECT_ID_POR_IDENTIFICACION,
                (normalizar_cedula(datos["identificacion"]) or datos["identificacion"],),
            )
            existente = cursor.fetchone()
            if existente is not None:
                assignment_id = int(existente[0])
                cursor.execute(
                    _UPDATE_ASIGNACION, (*valores_actualizacion, assignment_id)
                )
                return assignment_id, False

            cursor.execute(_INSERT, valores_alta)
            fila = cursor.fetchone()
        if fila is None:
            raise DatabaseUnavailable("No se pudo registrar la asignación.")
        return int(fila[0]), True

    def guardar_periodos(self, assignment_id: int, datos: dict[str, Any], th: str) -> int:
        """Actualiza períodos y **recalcula el resultado** de días a corte.

        El valor guardado es ``corte − total``. El corte original no vive en esta
        tabla, así que se despeja del valor almacenado (``resultado + total``) y
        se vuelve a aplicar con el total nuevo. Sin ese paso, editar los períodos
        dejaría el resultado viejo y la base contradiría a la pantalla.
        """
        periodos = datos["periodos"]
        total_nuevo = datos["total_dias"]
        actual = self.obtener(assignment_id) or {}
        # Los temporales de Colmena tienen el corte en `temporales.json`, no en
        # la vista. Se usa ese valor para que editar los períodos no recomponga
        # el resultado a partir de un corte distinto al de la pantalla.
        temporal = dias_temporales(
            actual.get("identificacion"), empresa_de_unes(actual.get("unes"))
        )
        if temporal is not None:
            corte_original = temporal
        else:
            corte_original = float(actual.get("diasAUsar") or 0) + float(
                actual.get("totalDias") or 0
            )
        resultado = round(corte_original - total_nuevo, 1)
        return self._database.execute(
            _UPDATE_PERIODOS,
            (
                datos["observaciones"],
                periodos[0]["inicio"], periodos[0]["fin"], periodos[0]["dias"],
                periodos[1]["inicio"], periodos[1]["fin"], periodos[1]["dias"],
                periodos[2]["inicio"], periodos[2]["fin"], periodos[2]["dias"],
                datos["fecha_regreso"],
                datos.get("fecha_reintegro_lab"),
                total_nuevo,
                resultado,
                ESTADO_PENDIENTE,
                th,
                assignment_id,
            ),
        )

    def registrar_decision(
        self,
        assignment_id: int,
        *,
        estado: str,
        motivo: str | None,
        observaciones: str | None,
        th: str,
        decisiones_periodo: list[str | None] | None = None,
    ) -> int:
        decisiones = list(decisiones_periodo or [])[:3]
        decisiones += [None] * (3 - len(decisiones))
        return self._database.execute(
            _UPDATE_DECISION,
            (
                estado,
                motivo,
                observaciones,
                th,
                decisiones[0],
                decisiones[1],
                decisiones[2],
                assignment_id,
            ),
        )

    def eliminar(self, assignment_id: int) -> int:
        return self._database.execute(_DELETE, (assignment_id,))


# --------------------------------------------------------------------------
# Servicio
# --------------------------------------------------------------------------


class AssignmentService:
    """Reglas de negocio de las asignaciones."""

    def __init__(self, database: Database) -> None:
        self._repository = AssignmentRepository(database)

    @property
    def repository(self) -> AssignmentRepository:
        return self._repository

    def listar(self) -> list[dict[str, Any]]:
        return self._repository.listar()

    def obtener(self, assignment_id: int) -> dict[str, Any] | None:
        return self._repository.obtener(assignment_id)

    def crear(self, payload: dict[str, Any], usuario: Any) -> tuple[int, dict[str, Any]]:
        """Registra una asignación nueva o reemplaza la del colaborador.

        Antes de guardar se calcula y se persiste el resultado de
        ``días a corte − días asignados`` en la columna ``dias_a_corte``.

        Si el colaborador ya tiene una asignación, se reutiliza su radicado en
        lugar de insertar una segunda fila. Así un doble clic, un reintento o
        volver a programar las fechas no duplica el registro en la base.
        """
        datos = validar_datos_empleado(payload)
        # Para los temporales de Colmena manda el archivo, aunque el cliente
        # envíe otro corte: el cálculo se hace siempre sobre los días del JSON.
        temporal = dias_temporales(
            datos["identificacion"], empresa_de_unes(datos["unes"])
        )
        if temporal is not None:
            datos["dias_a_corte"] = temporal
        periodos, total = normalizar_periodos(
            payload.get("periodos"),
            minimo=1,
            identificacion=datos["identificacion"],
            empresa=empresa_de_unes(datos["unes"]),
        )
        # La fecha de regreso se toma de la petición si viene; si no, se calcula.
        fecha_regreso = (
            _a_date(payload.get("fechaIngreso"), "ingreso") or fecha_regreso_sugerida(periodos)
        )
        if fecha_regreso is None:
            raise ValidationError("SIN_PERIODOS", "Programa al menos un período de vacaciones.")
        observaciones = _texto(
            payload.get("observaciones"), "las observaciones", OBSERVACIONES_MAX
        )
        datos["observaciones"] = observaciones
        # El resultado se calcula sobre el corte validado (vista o archivo de
        # temporales) y el total que el servidor acaba de calcular.
        datos["dias_a_corte"] = round(float(datos["dias_a_corte"]) - float(total), 1)

        nuevo_id, _ = self._repository.crear(
            datos, periodos, total, fecha_regreso, usuario.nombre
        )
        asignacion = self._repository.obtener(nuevo_id) or {}
        self._consolidar_duplicados(asignacion, nuevo_id)
        return nuevo_id, asignacion

    def guardar_periodos(self, assignment_id: int, payload: dict[str, Any], usuario: Any) -> dict[str, Any]:
        actual = self._repository.obtener(assignment_id)
        if actual is None:
            raise ValidationError("ASIGNACION_NO_EXISTE", "La asignación ya no existe.")
        validado = validar_periodos_entrantes(
            payload,
            identificacion=actual.get("identificacion", ""),
            empresa=empresa_de_unes(actual.get("unes", "")),
        )
        afectadas = self._repository.guardar_periodos(assignment_id, validado, usuario.nombre)
        if afectadas == 0:
            raise ValidationError("ASIGNACION_NO_EXISTE", "La asignación ya no existe.")
        actualizada = self._repository.obtener(assignment_id) or {}
        self._consolidar_duplicados(actualizada, assignment_id)
        return actualizada

    def registrar_decision(
        self, assignment_id: int, payload: dict[str, Any], usuario: Any
    ) -> dict[str, Any]:
        """Aprobación o rechazo de la asignación completa.

        «Aprobar asignación» aprueba **todos** los períodos programados y deja el
        estado en ``aprobada``; «Rechazar asignación» los rechaza todos y deja el
        estado en ``rechazada``.

        Si el cliente envía ``decisionesPeriodos`` se respetan una por una y el
        estado se deriva de ellas. Es lo que permite guardar el motivo de unos
        rechazos ya decididos sin aprobar ni rechazar de más los demás períodos
        (por ejemplo, 1 rechazado y 2 aprobados queda en ``en_verificacion``).
        Sin esa lista, la decisión se aplica de forma uniforme como antes.
        """
        actual = self._repository.obtener(assignment_id)
        if actual is None:
            raise ValidationError("ASIGNACION_NO_EXISTE", "La asignación ya no existe.")

        decision = str(payload.get("decision") or "").strip().lower()
        if decision not in (ESTADO_APROBADA, ESTADO_RECHAZADA):
            raise ValidationError(
                "DECISION_INVALIDA", "La decisión debe ser aprobar o rechazar."
            )

        periodos = actual.get("periodos") or []
        if payload.get("decisionesPeriodos") is not None:
            decisiones = normalizar_decisiones_periodo(payload, actual)
        else:
            decisiones = decisiones_uniformes(periodos, decision)
        estado = estado_derivado(periodos, decisiones)

        motivo = _texto(payload.get("motivo"), "el motivo del rechazo", MOTIVO_MAX)
        deja_rechazo = estado in (ESTADO_RECHAZADA, ESTADO_EN_VERIFICACION)
        if deja_rechazo and not motivo:
            # Rechazar sin motivo obliga a la persona a preguntar por correo, que
            # es justo el trámite que esta herramienta viene a quitar.
            raise ValidationError(
                "MOTIVO_REQUERIDO", "Escribe el motivo del rechazo antes de continuar."
            )

        observaciones = _texto(payload.get("observaciones"), "las observaciones", OBSERVACIONES_MAX)
        self._repository.registrar_decision(
            assignment_id,
            estado=estado,
            motivo=motivo if deja_rechazo else None,
            observaciones=observaciones,
            th=usuario.nombre,
            decisiones_periodo=decisiones,
        )
        actualizada = self._repository.obtener(assignment_id) or {}
        self._consolidar_duplicados(actualizada, assignment_id)
        return actualizada

    def registrar_decision_periodo(
        self,
        assignment_id: int,
        numero_periodo: int,
        payload: dict[str, Any],
        usuario: Any,
    ) -> dict[str, Any]:
        """Guarda la decisión de **un** período y recalcula el estado.

        Se llama en el momento en que Talento Humano aprueba o rechaza el
        período desde la tabla del modal; no espera a la confirmación general.
        Los demás períodos conservan lo que ya tenían.
        """
        actual = self._repository.obtener(assignment_id)
        if actual is None:
            raise ValidationError("ASIGNACION_NO_EXISTE", "La asignación ya no existe.")

        if numero_periodo < 1 or numero_periodo > 3:
            raise ValidationError(
                "PERIODO_INVALIDO", "El período debe estar entre 1 y 3."
            )
        indice = numero_periodo - 1
        periodos = actual.get("periodos") or []
        if indice >= len(periodos) or (periodos[indice] or {}).get("dias") is None:
            raise ValidationError(
                "PERIODO_SIN_PROGRAMAR",
                f"El período {numero_periodo} no está programado y no admite una decisión.",
            )

        decision = str(payload.get("decision") or "").strip().lower()
        if decision not in DECISIONES_PERIODO_VALIDAS:
            raise ValidationError(
                "DECISION_PERIODO_INVALIDA",
                f"La decisión del período {numero_periodo} debe ser aprobar o rechazar.",
            )

        decisiones = normalizar_decisiones_periodo({}, actual)
        decisiones[indice] = decision
        estado = estado_derivado(periodos, decisiones)

        # El motivo acompaña a la asignación mientras quede algún rechazo. Al
        # aprobar todo se limpia, y un rechazo nuevo puede aportar el suyo.
        motivo = _texto(payload.get("motivo"), "el motivo del rechazo", MOTIVO_MAX)
        motivo = motivo or actual.get("motivoRechazo")
        if estado not in (ESTADO_RECHAZADA, ESTADO_EN_VERIFICACION):
            motivo = None

        self._repository.registrar_decision(
            assignment_id,
            estado=estado,
            motivo=motivo,
            # ``None`` conserva las observaciones que ya tuviera la asignación.
            observaciones=None,
            th=usuario.nombre,
            decisiones_periodo=decisiones,
        )
        actualizada = self._repository.obtener(assignment_id) or {}
        self._consolidar_duplicados(actualizada, assignment_id)
        return actualizada

    def _consolidar_duplicados(
        self, actual: dict[str, Any], conservar_id: int
    ) -> int:
        """Elimina copias exactas de la misma asignación.

        El sistema mantiene **una asignación por colaborador**. Las versiones
        anteriores podían insertar una fila nueva al volver a programar las
        fechas, y esas copias quedaban en la tabla aunque la pantalla mostrara
        una sola. Al crear, guardar períodos o decidir (también período por
        período) se limpian las copias que tienen exactamente los mismos
        períodos y el mismo total, conservando la fila que se acaba de usar.

        Si las fechas difieren no se borra nada: puede ser información distinta
        y el servidor no puede elegir por su cuenta cuál vale.
        """
        periodos_actuales = [
            (periodo.get("inicio"), periodo.get("fin"), periodo.get("dias"))
            for periodo in actual.get("periodos") or []
        ]
        total_actual = float(actual.get("totalDias") or 0)
        eliminadas = 0
        for otra in self._repository.listar_por_identificacion(
            actual.get("identificacion") or ""
        ):
            if int(otra.get("id") or 0) == conservar_id:
                continue
            periodos_otra = [
                (periodo.get("inicio"), periodo.get("fin"), periodo.get("dias"))
                for periodo in otra.get("periodos") or []
            ]
            if periodos_otra != periodos_actuales:
                continue
            if float(otra.get("totalDias") or 0) != total_actual:
                continue
            eliminadas += self._repository.eliminar(int(otra["id"]))
        if eliminadas:
            logger.info(
                "Se eliminaron %s copias exactas de la asignación %s (%s).",
                eliminadas,
                conservar_id,
                actual.get("identificacion"),
            )
        return eliminadas

    # -- cruce con el directorio de colaboradores ---------------------------

    def _clave_correo(self, valor: Any) -> str:
        """Correo normalizado para cruzar la vista con `dbo.Usuarios`.

        Acepta una cadena o un diccionario de asignación: los dos lados del
        cruce tienen el correo, pero en sitios distintos.
        """
        if isinstance(valor, dict):
            valor = valor.get("correo")
        return str(valor or "").strip().lower()

    def tablero_de_unes(
        self,
        colaboradores: list[Any],
        *,
        propietarios: dict[str, int | None] | None = None,
        unes: str = "",
        empresa: int = 0,
    ) -> list[dict[str, Any]]:
        """Tablero de una UNES: sus colaboradores con la asignación que tengan.

        Cada fila es **un colaborador de la UNES**, no una asignación. Los que
        todavía no tienen fechas programadas aparecen igual —con `sinAsignacion`
        en `True`— porque son justamente a quienes hay que asignárselas.

        Los campos que vienen de la vista (descripción de UNES, colaborador,
        identificación, UNES, cargo, días a corte) se toman de la vista, que es
        la fuente autoritativa de la plantilla. La asignación aporta el estado,
        los períodos y las fechas.

        ``unes`` acota también las asignaciones huérfanas —las de colaboradores
        que ya no están en la vista—: sin ese filtro se colarían registros de
        otras UNES, que es justo lo que el filtro por UNES debe impedir. Si la
        UNES de la sesión cubre un grupo (ver ``GRUPOS_UNES``), se incluyen las
        asignaciones de todas las UNES del grupo.
        ``empresa`` hace lo mismo por el primer dígito de la UNES guardada
        (``'4-301'`` → ``'4'``), para que la plantilla de una empresa no arrastre
        movimientos de otra.
        """
        unes_del_tablero = unes_del_grupo(unes)
        # La llave es la cédula normalizada, no el texto crudo: la vista puede
        # devolverla como número (`1015407464.0`) y los registros históricos
        # guardan sólo los dígitos. Comparar los textos tal cual hacía que una
        # asignación existente no se encontrara y el colaborador apareciera «sin
        # programar» aunque sus fechas sí estuvieran registradas.
        porIdentificacion: dict[str, dict[str, Any]] = {}
        for asignacion in self._repository.listar():
            clave = normalizar_cedula(asignacion.get("identificacion"))
            if clave:
                # La lista llega de la más reciente a la más antigua: si hubiera
                # más de una asignación para la misma cédula, manda la primera.
                porIdentificacion.setdefault(clave, asignacion)

        tablero: list[dict[str, Any]] = []

        for colaborador in colaboradores:
            datos = colaborador.to_dict()
            identificacion = normalizar_cedula(datos["identificacion"])
            asignacion = porIdentificacion.pop(identificacion, None)

            totalAsignado = float(asignacion["totalDias"]) if asignacion else 0.0
            # El corte bueno es el de la vista: es la fuente autoritativa y el
            # dato con el que se calculó el resultado que se guardó. El valor
            # almacenado se usa sólo para quien ya no está en la plantilla.
            corteEsDeLaVista = True
            diasACorte = float(datos["diasACorte"])
            if asignacion is not None and datos["diasACorte"] is None:
                diasACorte = float(asignacion["diasAUsar"]) + totalAsignado
                corteEsDeLaVista = False

            fila = {
                # Sin asignación todavía: el `id` del colaborador no es un
                # radicado. `sinAsignacion` lo deja explícito para que la
                # interfaz no lo confunda con una asignación real.
                "id": asignacion["id"] if asignacion else None,
                "sinAsignacion": asignacion is None,
                "identificacion": identificacion,
                "empleado": datos["empleado"],
                "cargo": datos["cargo"],
                "descUnes": datos["descUnes"],
                "unes": datos["unes"],
                "correo": datos["correoParaUsar"],
                "estado": asignacion["estado"] if asignacion else ESTADO_PENDIENTE,
                "diasACorte": round(diasACorte, 1),
                "diasAsignados": round(totalAsignado, 1),
                # Días a corte menos días asignados, en ese orden. Positivo si le
                # quedan días por disfrutar sobre lo programado; negativo si
                # programó más de los que tiene. Es el mismo valor que se
                # persiste en `dias_a_corte` al guardar.
                "diasAUsar": round(diasACorte - totalAsignado, 1),
                "corteDesdeLaVista": corteEsDeLaVista,
                "periodos": asignacion["periodos"] if asignacion else [],
                "fechaRegreso": asignacion["fechaRegreso"] if asignacion else None,
                "fechaIngreso": asignacion["fechaIngreso"] if asignacion else None,
                "fechaReintegroLab": asignacion["fechaReintegroLab"] if asignacion else None,
                "observaciones": asignacion["observaciones"] if asignacion else None,
                "motivoRechazo": asignacion["motivoRechazo"] if asignacion else None,
                "thAsignacion": asignacion["thAsignacion"] if asignacion else None,
                "diasAcumulados": datos["diasAcumulados"],
                # Fecha de ingreso a la empresa (de la vista). Sólo la usa la
                # planilla en PDF; no forma parte de la asignación.
                "fechaIngresoLaboral": datos.get("fechaIngresoLaboral"),
                "fechaRegistro": asignacion["fechaRegistro"] if asignacion else None,
                "fechaUpdate": asignacion["fechaUpdate"] if asignacion else None,
                # Usuario dueño de estas fechas, para poder notificarle. El
                # correo es el dato que comparten la vista y `dbo.Usuarios`.
                "usuarioId": (propietarios or {}).get(
                    self._clave_correo(
                        asignacion["correo"] if asignacion else datos["correoParaUsar"]
                    )
                ),
            }
            if asignacion:
                fila["asignacionId"] = asignacion["id"]
            tablero.append(fila)

        # Asignaciones cuyo colaborador ya no está en la vista (retirado, o de la
        # plantilla actualizada). Se agregan al final para no perder el registro,
        # pero **sólo si son de esta UNES**: si no, un usuario vería movimientos
        # de otras UNES por la vía de un colaborador retirado.
        for asignacion in porIdentificacion.values():
            if unes_del_tablero and not any(
                str(asignacion.get("unes") or "").strip().endswith(unes_grupo)
                for unes_grupo in unes_del_tablero
            ):
                continue
            if empresa:
                # Sin prefijo reconocible se asume GyJ (2): es el dato histórico
                # de la aplicación, no una tercera empresa.
                prefijo = empresa_de_unes(asignacion.get("unes")) or "2"
                if prefijo != str(empresa):
                    continue
            tablero.append(
                {
                    **asignacion,
                    "sinAsignacion": False,
                    "diasAsignados": asignacion["totalDias"],
                    "sinColaborador": True,
                }
            )

        return tablero
