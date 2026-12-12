"""API HTTP de autenticacion y datos para el frontend (Flask).

Arranque en desarrollo:

    cd backend
    python app.py

Endpoints: ver ``/api`` o el README. Reglas de construccion aplicadas aqui:

* toda escritura/lectura de SQL Server pasa por :mod:`db` con parametros;
* toda respuesta de error es generica y con ``code`` estable, sin detalles del
  motor, del esquema ni de si una cuenta existe;
* CORS con lista exacta de origenes y sin comodin;
* cabeceras de seguridad en todas las respuestas, incluidas las de error.
"""

from __future__ import annotations

import io
import logging
from datetime import date
from functools import wraps
from typing import Any, Callable, TypeVar

import pyodbc
from flask import Flask, Response, g, jsonify, request, send_file
from flask_cors import CORS

from areas import anotar_areas, cargar_indice_admin, cargar_indice_empresa
from assignments import AssignmentService
from auth import AuthService
from colmena import (
    TIPO_GRUPO,
    alcance_de,
    anotar_reglas_colmena,
    correo_en_colmena,
    filtrar_filas,
)
from config import ConfigError, Settings, load_settings
from dashboard import DashboardService
from db import Database, DatabaseUnavailable
from employees import (
    EmployeeDirectory,
    empresa_de_unes,
    normalizar_unes,
    unes_del_grupo,
    validar_unes_login,
)
from filial import filtrar_por_filial
from notifications import NotificationService
from plazos import debe_aplicar_corte
from reports import (
    generar_informe_por_fechas_excel,
    generar_informe_vacaciones_excel,
    generar_pdf_reporte_vacaciones,
    generar_plano_unoee,
)
from security import ValidationError, hash_password, normalize_email, validate_password
from temporales import anotar_temporales
from users import (
    CARGO_ADMIN,
    CARGO_TALENTO_HUMANO,
    User,
    UserRepository,
    a_booleano,
    company_desde_bd,
    normalizar_cargo,
    validar_cargo,
    validar_company,
    validar_nombre,
    validar_usuario_nuevo,
)

F = TypeVar("F", bound=Callable[..., Any])

API_VERSION = "2.0.0"
BEARER_PREFIX = "bearer "
MAX_CONTENT_LENGTH = 64 * 1024  # 64 KB: un login o una asignación no necesitan más

# Tipo MIME del libro de Excel que devuelve el plano UNOEE.
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Cabeceras de seguridad. La CSP del backend es irrelevante para el navegador
# (sirve JSON), pero se deja explícita para que un proxy mal configurado no
# herede una política laxa si algún día sirve HTML.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-site",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=(), payment=()",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
    "Cache-Control": "no-store",
}

logger = logging.getLogger("gestion_vacaciones.api")


# --------------------------------------------------------------------------
# Respuestas
# --------------------------------------------------------------------------


def ok(payload: dict[str, Any] | None = None, status: int = 200) -> tuple[Response, int]:
    body: dict[str, Any] = {"ok": True}
    if payload:
        body.update(payload)
    return jsonify(body), status


def fail(
    message: str,
    *,
    code: str,
    status: int,
    details: dict[str, Any] | None = None,
) -> tuple[Response, int]:
    """Error uniforme.

    ``message`` está escrito para la persona que usa la herramienta y ``code``
    para el programa. Nunca se incluye la excepción original.
    """
    body: dict[str, Any] = {"ok": False, "code": code, "message": message}
    if details:
        body["details"] = details
    return jsonify(body), status


# --------------------------------------------------------------------------
# Autenticacion
# --------------------------------------------------------------------------


def extract_bearer_token() -> str:
    """Lee el token del encabezado ``Authorization: Bearer <token>``.

    Se usa un encabezado y no una cookie a proposito: sin cookies no hay CSRF
    posible, y el token no viaja solo porque el navegador decida adjuntarlo.
    """
    header = request.headers.get("Authorization", "")
    if not header:
        return ""
    if header[: len(BEARER_PREFIX)].lower() != BEARER_PREFIX:
        return ""
    return header[len(BEARER_PREFIX) :].strip()


def require_auth(view: F) -> F:
    """Exige una sesion valida y deja el usuario y su UNES en ``flask.g``.

    Se guarda la sesión completa (``g.current_session``) y no sólo el usuario,
    porque la UNES con la que se entró no vive en la base: es un dato de la
    sesión y hay endpoints que la necesitan para filtrar.
    """

    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any):
        token = extract_bearer_token()
        if not token:
            return fail(
                "Tu sesión no está activa. Inicia sesión para continuar.",
                code="SESSION_REQUIRED",
                status=401,
            )
        sesion = current_service().authenticate(token)
        if sesion is None:
            return fail(
                "Tu sesión expiró. Vuelve a iniciar sesión.",
                code="SESSION_EXPIRED",
                status=401,
            )
        g.current_session = sesion
        g.current_user = sesion.user
        g.session_token = token
        return view(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def require_edicion(view: F) -> F:
    """Exige que la cuenta tenga la edición de fechas habilitada.

    `act_edicion` vive en la base y se refresca en cada petición. Deshabilitarla
    no cierra la sesión ni impide consultar: sólo bloquea programar o modificar
    períodos. Ocultar los botones en el navegador no es el control; esto sí.
    """

    @require_auth
    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any):
        if not current_user().puede_editar:
            logger.warning(
                "Edición de fechas deshabilitada para el usuario id=%s.",
                current_user().id,
            )
            return fail(
                "La edición de fechas está deshabilitada para tu usuario. "
                "Pídele a administración que la active.",
                code="EDICION_DESHABILITADA",
                status=403,
            )
        return view(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def require_talento_humano(view: F) -> F:
    """Exige el cargo de Talento Humano o de administración.

    La decisión se toma con el ``cargo`` que está **en la base**, leído en cada
    petición a través de la sesión. No se acepta un cargo enviado por el
    navegador, y ocultar la opción en la interfaz no es el control: esto sí lo
    es. Sin este decorador, cualquiera con una sesión válida podría llamar a la
    API directamente.

    Se usa para las decisiones sobre asignaciones y el plano UNOEE. El admin
    puede hacer lo mismo que Talento Humano en esas operaciones; administrar
    cuentas sigue siendo exclusivo del admin (``require_admin``).
    """

    @require_auth
    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any):
        usuario = current_user()
        if not (usuario.es_talento_humano or usuario.es_admin):
            logger.warning(
                "Acceso denegado a una ruta de Talento Humano para el cargo %r.",
                usuario.cargo,
            )
            return fail(
                "Esta opción es exclusiva de Talento Humano y administración.",
                code="FORBIDDEN_ROLE",
                status=403,
            )
        return view(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def require_admin(view: F) -> F:
    """Exige que el usuario autenticado tenga el cargo ``admin``.

    Administración de usuarios es exclusiva del administrador. Igual que el
    resto de guardas, el cargo se lee de la base en cada petición y no de nada
    que envíe el navegador.
    """

    @require_auth
    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any):
        if not current_user().es_admin:
            logger.warning(
                "Acceso denegado a una ruta de administración para el cargo %r.",
                current_user().cargo,
            )
            return fail(
                "Esta opción es exclusiva del administrador.",
                code="FORBIDDEN_ROLE",
                status=403,
            )
        return view(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def current_user() -> User:
    return g.current_user


def current_unes() -> str:
    """UNES con la que se inició sesión. Cadena vacía si no se digitó."""
    return getattr(g.current_session, "unes", "") or ""


def current_company() -> int:
    """Empresa de la cuenta (``Usuarios.company``), leída de la base.

    Es la que decide qué plantilla se devuelve. Se refresca en cada petición
    porque ``authenticate`` vuelve a leer el usuario, así que cambiarla desde
    Administración surte efecto sin pedir un nuevo inicio de sesión.
    """
    return company_desde_bd(getattr(current_user(), "company", None))


def empresa_para_tablero() -> int:
    """Empresa que acota el tablero y la planilla.

    El **admin** ve la información de todas las empresas del grupo, sin importar
    la empresa de su cuenta: devuelve ``0``, que en el directorio significa "sin
    filtro". Talento Humano y los demás cargos quedan acotados a la empresa de su
    cuenta, que es la regla de acceso que ya existía.
    """
    if current_user().es_admin:
        return 0
    return current_company()


# --------------------------------------------------------------------------
# Aplicacion
# --------------------------------------------------------------------------


def current_service() -> AuthService:
    return g.services.auth  # type: ignore[no-any-return]


def servicios() -> Any:
    return g.services


def _json_body() -> dict[str, Any]:
    """Cuerpo JSON con validacion estricta de tipo y tamano."""
    if not request.is_json:
        raise ValidationError(
            "CONTENT_TYPE",
            "La petición debe enviarse como JSON.",
        )
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValidationError("BODY_INVALID", "La petición no tiene el formato esperado.")
    return payload


def _entero_de_ruta(valor: Any, nombre: str) -> int:
    """Convierte un identificador de la URL y rechaza lo que no sea entero."""
    try:
        numero = int(valor)
    except (TypeError, ValueError) as exc:
        raise ValidationError("ID_INVALIDO", f"El {nombre} de la ruta no es válido.") from exc
    if numero <= 0:
        raise ValidationError("ID_INVALIDO", f"El {nombre} de la ruta no es válido.")
    return numero


def create_app(settings: Settings | None = None) -> Flask:
    if settings is None:
        settings = load_settings()

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    app = Flask(__name__)
    app.config.update(
        DEBUG=False,
        TESTING=False,
        PROPAGATE_EXCEPTIONS=False,
        MAX_CONTENT_LENGTH=MAX_CONTENT_LENGTH,
        # Sin sesiones de Flask ni cookies: el token va en el encabezado.
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=True,
        JSON_SORT_KEYS=False,
    )

    database = Database(settings.database)
    auth_service = AuthService(settings, database)

    # Segunda conexión, opcional: la vista corporativa de colaboradores. Si no
    # está configurada, `EmployeeDirectory` queda no disponible y los endpoints
    # que dependen de ella avisan en lugar de tumbar el servicio.
    directorio_db = Database(settings.directorio) if settings.directorio else None

    class _Services:
        db = database
        users = UserRepository(database)
        auth = auth_service
        assignments = AssignmentService(database)
        notifications = NotificationService(database)
        dashboard = DashboardService(database)
        employees = EmployeeDirectory(directorio_db)
        config = settings

    services = _Services()

    # Corte de vacaciones colectivas. Se aplica una vez por proceso y por día:
    # cuando ya pasó la fecha límite, inicializa `act_edicion` para que sólo
    # admin y Talento Humano sigan programando fechas. Las cuentas **no** se
    # desactivan: `activo` se queda en 'si'. El aviso de la interfaz es
    # informativo; el corte es del servidor.
    _ultimo_corte_usuarios: date | None = None

    def aplicar_corte_usuarios() -> None:
        nonlocal _ultimo_corte_usuarios
        hoy = date.today()
        if not debe_aplicar_corte(hoy) or _ultimo_corte_usuarios == hoy:
            return
        try:
            cambiados = services.users.aplicar_corte_edicion()
            _ultimo_corte_usuarios = hoy
            logger.warning(
                "Corte de vacaciones colectivas (%s): %d cuentas con edición inicializada.",
                hoy.isoformat(),
                cambiados,
            )
        except Exception:  # noqa: BLE001 - no debe tumbar la petición en curso
            logger.exception("No se pudo aplicar el corte de vacaciones colectivas.")

    # Solo los origenes exactos enumerados en la configuracion. Sin comodin:
    # '*' con credenciales permitiria a cualquier sitio leer la sesion.
    CORS(
        app,
        resources={r"/api/*": {"origins": list(settings.cors_origins)}},
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        # El navegador necesita leer el nombre del archivo (y su extensión) que
        # propone el servidor al descargar la planilla o el plano.
        expose_headers=["Content-Disposition"],
        supports_credentials=False,
        max_age=600,
        vary_header=True,
    )

    @app.before_request
    def _attach_services() -> None:
        g.services = services
        # Si ya pasó el plazo, cualquier petición aplica el corte una vez al día.
        aplicar_corte_usuarios()

    @app.after_request
    def _apply_security_headers(response: Response) -> Response:
        for header, value in SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        return response

    # -- manejadores de error ----------------------------------------------

    @app.errorhandler(ValidationError)
    def _handle_validation(error: ValidationError):
        return fail(error.message, code=error.code, status=400)

    @app.errorhandler(DatabaseUnavailable)
    def _handle_database(error: DatabaseUnavailable):
        logger.error("Petición no atendida por fallo de base de datos.")
        return fail(
            "No pudimos consultar la información en este momento. Intenta de nuevo en unos segundos.",
            code="DATABASE_UNAVAILABLE",
            status=503,
        )

    @app.errorhandler(pyodbc.IntegrityError)
    def _handle_integrity(_error):
        """Violación de una restricción de la base.

        El caso frecuente es el correo duplicado (``correo`` tiene índice único
        en ``Usuarios``). Se responde 409 con un mensaje que la persona entiende
        en lugar de un 500 genérico, y sin repetir el texto del motor, que
        nombra la restricción y el esquema.
        """
        logger.warning("Restricción de integridad violada en %s.", request.path)
        return fail(
            "Ese dato ya existe o no cumple una restricción de la base. "
            "Revisa el correo: no puede repetirse.",
            code="CONFLICTO_DE_DATOS",
            status=409,
        )

    @app.errorhandler(404)
    def _handle_404(_error):
        return fail("La ruta solicitada no existe.", code="NOT_FOUND", status=404)

    @app.errorhandler(405)
    def _handle_405(_error):
        return fail(
            "El método HTTP no está permitido para esta ruta.",
            code="METHOD_NOT_ALLOWED",
            status=405,
        )

    @app.errorhandler(413)
    def _handle_413(_error):
        return fail("La petición es demasiado grande.", code="PAYLOAD_TOO_LARGE", status=413)

    @app.errorhandler(429)
    def _handle_429(_error):
        return fail(
            "Demasiadas solicitudes. Espera un momento antes de reintentar.",
            code="RATE_LIMITED",
            status=429,
        )

    @app.errorhandler(Exception)
    def _handle_unexpected(error: Exception):
        # El detalle va al log del servidor; al cliente solo un mensaje neutro.
        logger.exception("Error no controlado atendiendo %s", request.path)
        return fail(
            "Ocurrió un error inesperado. Intenta de nuevo o contacta a Soporte.",
            code="INTERNAL_ERROR",
            status=500,
        )

    # -- rutas --------------------------------------------------------------
    
    @app.get("/api")
    def api_index():
        return ok(
            {
                "service": "Gestión de Vacaciones G&J",
                "version": API_VERSION,
                "endpoints": [
                    "POST   /api/auth/login",
                    "POST   /api/auth/logout",
                    "GET    /api/auth/session",
                    "GET    /api/health",
                    "GET    /api/resumen",
                    "GET    /api/asignaciones",
                    "POST   /api/asignaciones",
                    "PUT    /api/asignaciones/{id}/periodos",
                    "POST   /api/asignaciones/{id}/decision",
                    "POST   /api/asignaciones/{id}/periodos/{n}/decision",
                    "GET    /api/reportes/planilla",
                    "GET    /api/reportes/plano-unoee",
                    "GET    /api/reportes/informe-vacaciones",
                    "GET    /api/reportes/informe-por-fechas",
                    "GET    /api/notificaciones",
                    "GET    /api/usuarios",
                    "POST   /api/usuarios",
                    "PUT    /api/usuarios/{id}",
                    "PATCH  /api/usuarios/{id}/activo",
                    "PATCH  /api/usuarios/{id}/edicion",
                    "DELETE /api/usuarios/{id}",
                ],
            }
        )

    @app.get("/api/health")
    def health():
        """Diagnóstico para desarrollo. No expone servidor, base ni usuario."""
        healthy, reason = database.health()
        if not healthy:
            return fail(
                "El servicio no puede consultar la base de datos.",
                code="DATABASE_UNAVAILABLE",
                status=503,
                details={"db": reason},
            )
        # El estado del directorio corporativo no es un fallo del servicio: la
        # aplicación funciona sin él, sólo sin el listado de colaboradores.
        directorio_ok, directorio_motivo = servicios().employees.health()
        return ok(
            {
                "db": "ok",
                "directorio": directorio_motivo if directorio_ok else f"no disponible ({directorio_motivo})",
                "version": API_VERSION,
                "sessions": auth_service.sessions.active_count(),
            }
        )

    @app.post("/api/auth/login")
    def login():
        payload = _json_body()
        # La UNES es opcional: Talento Humano entra sólo con correo y
        # contraseña. Si viene escrita, se valida antes de gastar un intento del
        # limitador —un formato equivocado no es un intento de adivinar la
        # contraseña—; si viene vacía, quien decide si hacía falta es el servicio,
        # que ya conoce el cargo de la cuenta.
        #
        # Los correos de jefe de Colmena son la excepción: su alcance sale de
        # `colmena.json` (las cédulas de su equipo) y no de una UNES, así que el
        # campo no se valida ni se usa. Se normaliza el correo antes para poder
        # consultarlo.
        correo = normalize_email(payload.get("correo"))
        unes_cruda = payload.get("unes")
        if correo_en_colmena(correo):
            unes = ""
        else:
            unes = (
                validar_unes_login(unes_cruda)
                if unes_cruda is not None and str(unes_cruda).strip()
                else ""
            )

        outcome = auth_service.login(
            correo,
            payload.get("password"),
            origin=request.remote_addr or "",
            unes=unes,
        )

        if outcome.status == "rate_limited":
            response, status = fail(
                "Demasiados intentos fallidos. Por seguridad, espera unos minutos antes de volver a intentar.",
                code="TOO_MANY_ATTEMPTS",
                status=429,
                details={"retry_after_seconds": outcome.retry_after},
            )
            response.headers["Retry-After"] = str(outcome.retry_after)
            return response, status

        if outcome.status == "unes_required":
            # Las credenciales eran correctas, pero el cargo no es de Talento
            # Humano y su listado se filtra por UNES. No es un fallo de
            # credenciales y el mensaje lo dice.
            return fail(
                "Escribe la UNES con la que vas a trabajar.",
                code="UNES_REQUERIDA",
                status=400,
            )

        if outcome.status != "ok" or outcome.user is None or outcome.token is None:
            # Un solo mensaje para correo inexistente, contraseña incorrecta o
            # cuenta sin acceso: la respuesta no debe permitir enumerar cuentas.
            return fail(
                "El correo o la contraseña no son correctos.",
                code="INVALID_CREDENTIALS",
                status=401,
            )

        return ok(
            {
                "token": outcome.token,
                "token_type": "Bearer",
                "expires_in": settings.session_ttl_seconds,
                "usuario": {**outcome.user.to_public_dict(), "unes": outcome.unes},
            }
        )

    @app.post("/api/auth/logout")
    @require_auth
    def logout():
        token = getattr(g, "session_token", "")
        revoked = auth_service.logout(token)
        return ok({"revoked": revoked})

    @app.get("/api/auth/session")
    @require_auth
    def session_info():
        return ok({"usuario": {**current_user().to_public_dict(), "unes": current_unes()}})

    @app.get("/api/auth/me")
    @require_auth
    def me():
        return ok({"usuario": {**current_user().to_public_dict(), "unes": current_unes()}})

    # -- administración de usuarios (sólo admin) ----------------------------

    @app.get("/api/usuarios")
    @require_admin
    def listar_usuarios():
        usuarios = servicios().users.listar()
        return ok({"usuarios": usuarios, "total": len(usuarios)})

    @app.post("/api/usuarios")
    @require_admin
    def crear_usuario():
        payload = _json_body()
        datos = validar_usuario_nuevo(payload)

        repositorio: UserRepository = servicios().users
        if repositorio.correo_en_uso(datos["correo"]):
            return fail(
                "Ya existe un usuario con ese correo.",
                code="CORREO_DUPLICADO",
                status=409,
            )

        nuevo_id = repositorio.crear(
            nombre=datos["nombre"],
            correo=datos["correo"],
            password_hash=hash_password(datos["password"]),
            cargo=datos["cargo"],
            company=datos["company"],
            activo=datos["activo"],
        )
        creado = repositorio.find_by_id(nuevo_id)
        return ok({"usuario": creado.to_public_dict() if creado else None}, 201)

    @app.put("/api/usuarios/<int:user_id>")
    @require_admin
    def actualizar_usuario(user_id: int):
        payload = _json_body()
        repositorio: UserRepository = servicios().users
        actual = repositorio.find_by_id(user_id)
        if actual is None:
            return fail("El usuario no existe.", code="USUARIO_NO_EXISTE", status=404)

        # Se valida sólo lo que llega: así el mismo endpoint sirve para editar el
        # nombre, el cargo o la contraseña por separado.
        nombre = validar_nombre(payload.get("nombre", actual.nombre))
        cargo = validar_cargo(payload.get("cargo", actual.cargo))
        correo = normalize_email(payload.get("correo", actual.correo))
        company = validar_company(payload.get("company", actual.company))

        if repositorio.correo_en_uso(correo, excluir_id=user_id):
            return fail(
                "Otro usuario ya tiene ese correo.",
                code="CORREO_DUPLICADO",
                status=409,
            )

        # Evita quedarse sin quien administre las cuentas ni sin quien apruebe.
        # Se cuentan los que están **activos**: degradar a alguien ya desactivado
        # no cambia nada.
        if actual.es_admin and normalizar_cargo(cargo) != CARGO_ADMIN:
            if repositorio.contar_admin_activo(excluir_id=user_id) == 0:
                return fail(
                    "Debe quedar al menos un usuario administrador activo con acceso.",
                    code="ULTIMO_ADMIN",
                    status=409,
                )

        if actual.es_talento_humano and normalizar_cargo(cargo) != CARGO_TALENTO_HUMANO:
            if repositorio.contar_talento_humano_activo(excluir_id=user_id) == 0:
                return fail(
                    "Debe quedar al menos un usuario de Talento Humano activo con acceso.",
                    code="ULTIMO_TALENTO_HUMANO",
                    status=409,
                )

        repositorio.actualizar(
            user_id, nombre=nombre, correo=correo, cargo=cargo, company=company
        )

        if payload.get("password"):
            repositorio.actualizar_password_hash(
                user_id, hash_password(validate_password(payload.get("password")))
            )

        actualizado = repositorio.find_by_id(user_id)
        return ok({"usuario": actualizado.to_public_dict() if actualizado else None})

    @app.patch("/api/usuarios/<int:user_id>/activo")
    @require_admin
    def activar_usuario(user_id: int):
        """Activa o desactiva una cuenta.

        Desactivar surte efecto de inmediato: se cierran sus sesiones abiertas y
        `authenticate` vuelve a comprobar el estado en la base en cada petición,
        así que el token deja de servir en el acto.
        """
        payload = _json_body()
        repositorio: UserRepository = servicios().users
        actual = repositorio.find_by_id(user_id)
        if actual is None:
            return fail("El usuario no existe.", code="USUARIO_NO_EXISTE", status=404)

        activo = a_booleano(payload.get("activo"), por_defecto=not actual.activo)

        if actual.id == current_user().id and not activo:
            return fail(
                "No puedes desactivar tu propio usuario.",
                code="NO_SE_PUEDE_DESACTIVAR_A_SI_MISMO",
                status=409,
            )

        # Sin esto se podría dejar el sistema sin quien administre las cuentas o
        # sin quien apruebe las asignaciones.
        if (
            not activo
            and actual.es_admin
            and repositorio.contar_admin_activo(excluir_id=user_id) == 0
        ):
            return fail(
                "Debe quedar al menos un usuario administrador activo con acceso.",
                code="ULTIMO_ADMIN",
                status=409,
            )

        if (
            not activo
            and actual.es_talento_humano
            and repositorio.contar_talento_humano_activo(excluir_id=user_id) == 0
        ):
            return fail(
                "Debe quedar al menos un usuario de Talento Humano activo con acceso.",
                code="ULTIMO_TALENTO_HUMANO",
                status=409,
            )

        repositorio.actualizar_activo(user_id, activo)
        cerradas = 0
        if not activo:
            cerradas = auth_service.revocar_sesiones(user_id)

        actualizado = repositorio.find_by_id(user_id)
        return ok(
            {
                "usuario": actualizado.to_public_dict() if actualizado else None,
                "sesionesCerradas": cerradas,
            }
        )

    @app.patch("/api/usuarios/<int:user_id>/edicion")
    @require_admin
    def cambiar_edicion_usuario(user_id: int):
        """Activa o desactiva la edición de fechas de una cuenta.

        `act_edicion` no cierra sesiones ni cambia el acceso: la cuenta sigue
        entrando y consultando. Sólo habilita o bloquea programar y modificar
        períodos. El corte del 1 de diciembre la deja en 'no' para los cargos
        sin privilegios, y el admin puede volver a activarla aquí.
        """
        payload = _json_body()
        repositorio: UserRepository = servicios().users
        actual = repositorio.find_by_id(user_id)
        if actual is None:
            return fail("El usuario no existe.", code="USUARIO_NO_EXISTE", status=404)

        act_edicion = a_booleano(
            payload.get("actEdicion", payload.get("act_edicion")),
            por_defecto=not actual.act_edicion,
        )
        repositorio.actualizar_act_edicion(user_id, act_edicion)
        actualizado = repositorio.find_by_id(user_id)
        return ok({"usuario": actualizado.to_public_dict() if actualizado else None})

    @app.delete("/api/usuarios/<int:user_id>")
    @require_admin
    def eliminar_usuario(user_id: int):
        repositorio: UserRepository = servicios().users
        actual = repositorio.find_by_id(user_id)
        if actual is None:
            return fail("El usuario no existe.", code="USUARIO_NO_EXISTE", status=404)

        # Tres protecciones que evitan dejar el sistema sin administración o
        # cerrar la propia sesión sin querer.
        if actual.id == current_user().id:
            return fail(
                "No puedes eliminar tu propio usuario.",
                code="NO_SE_PUEDE_ELIMINAR_A_SI_MISMO",
                status=409,
            )
        if actual.es_admin:
            if repositorio.contar_admin_activo(excluir_id=user_id) == 0:
                return fail(
                    "Debe quedar al menos un usuario administrador activo con acceso.",
                    code="ULTIMO_ADMIN",
                    status=409,
                )
        if actual.es_talento_humano:
            if repositorio.contar_talento_humano_activo(excluir_id=user_id) == 0:
                return fail(
                    "Debe quedar al menos un usuario de Talento Humano activo con acceso.",
                    code="ULTIMO_TALENTO_HUMANO",
                    status=409,
                )

        repositorio.eliminar(user_id)
        # Se cierran sus sesiones abiertas: si no, el token seguiría sirviendo
        # hasta su caducidad natural.
        revocadas = auth_service.revocar_sesiones(user_id)
        return ok({"eliminado": True, "sesionesCerradas": revocadas})

    # -- asignaciones -------------------------------------------------------

    def _propietarios_por_correo() -> dict[str, int | None]:
        """Mapa ``correo (minúsculas) → id de usuario``.

        Es el puente entre la vista de colaboradores y ``dbo.Usuarios``: el
        correo es el único dato que ambos lados comparten. Se arma con una sola
        consulta y no con una por fila.
        """
        return {
            str(usuario["correo"]).strip().lower(): int(usuario["id"])
            for usuario in servicios().users.listar()
            if usuario.get("correo")
        }

    def _solo_filial(filas: list[dict[str, Any]], unes_objetivo: str) -> list[dict[str, Any]]:
        """Acota la lista a la filial del jefe cuando la UNES es 106.

        El jefe de filial entra con la UNES 106 y su **correo** (el de la sesión)
        identifica su equipo en ``data filial/filial.json``: sólo debe ver esas
        cédulas. Si el correo no figura en el archivo, no se filtra —se ve toda
        la UNES— para no dejar la pantalla en blanco.
        """
        return filtrar_por_filial(filas, current_user().correo, unes=unes_objetivo)

    def _filas_tablero(
        *,
        ve_toda_la_plantilla: bool,
        unes_sesion: str,
        unes_solicitada: str = "",
        empresa: int = 0,
        con_propietarios: bool = True,
    ) -> tuple[list[dict[str, Any]], str]:
        """Colaboradores con su asignación, aplicando la regla de acceso.

        La **empresa** acota a Talento Humano y a los demás cargos: la vista V2
        reúne la plantilla de GyJ, Almasa y Colmena, y ninguna cuenta debe ver la
        de otra. El admin es la excepción: se llama con ``empresa=0`` (sin
        filtro) y ve la plantilla de todas las empresas. Dentro de esa empresa,
        Talento Humano y el admin reciben toda la plantilla; si además pidieron
        una UNES concreta, sólo esa. Cualquier otro cargo recibe exclusivamente
        la UNES de su sesión: ``unes_solicitada`` se ignora para no ampliar lo
        que ve por la puerta del parámetro.

        Además, cuando la UNES es la de filial (106), se acota a las cédulas del
        equipo del jefe de filial que inició sesión (ver :mod:`filial`).

        Algunas UNES cubren un **grupo** (ver ``GRUPOS_UNES``): en ese caso el
        directorio devuelve las filas de todas las UNES del grupo y el tablero
        incluye también sus asignaciones huérfanas.

        Los **temporales de Colmena** (``data colmena/temporales.json``) llevan
        el corte en el archivo, no en la vista: :func:`temporales.anotar_temporales`
        ajusta esa columna y recalcula los días a usar con la misma fórmula.

        Si la vista corporativa no responde, se degrada al listado local de
        asignaciones en lugar de dejar la pantalla en blanco. Devuelve
        ``(filas, origen)`` con ``origen`` en ``"vista"`` o ``"local"``.
        """
        directorio = servicios().employees
        unes_objetivo = unes_solicitada if ve_toda_la_plantilla else unes_sesion
        ver_todo = ve_toda_la_plantilla and not unes_objetivo

        if directorio.disponible and (ver_todo or unes_objetivo):
            try:
                colaboradores = (
                    directorio.listar_todos(empresa=empresa)
                    if ver_todo
                    else directorio.listar_por_unes(unes_objetivo, empresa=empresa)
                )
                filas = servicios().assignments.tablero_de_unes(
                    colaboradores,
                    propietarios=_propietarios_por_correo() if con_propietarios else None,
                    # Para Talento Humano sin UNES no se acota por unidad: ve
                    # también las asignaciones huérfanas de su empresa.
                    unes="" if ver_todo else unes_objetivo,
                    empresa=empresa,
                )
                filas = _solo_filial(filas, unes_objetivo)
                return anotar_temporales(filas), "vista"
            except DatabaseUnavailable as exc:
                # El servidor corporativo no respondió. Se degrada al listado
                # local en lugar de dejar la pantalla en blanco. La causa real
                # (vista inexistente, columna que falta, red caída) va al log del
                # servidor: sin ella este aviso no dice qué corregir.
                logger.warning(
                    "La vista de colaboradores no respondió; se usa el listado local. Causa: %s",
                    exc.__cause__ or exc,
                )

        locales = servicios().assignments.listar()
        if empresa:
            # El registro local guarda la UNES completa ('4-301'), así que la
            # empresa se deduce de su primer dígito. Las UNES antiguas sin
            # prefijo se consideran de GyJ, que es de donde viene la aplicación.
            prefijo = str(empresa)
            locales = [
                fila
                for fila in locales
                if (empresa_de_unes(fila.get("unes")) or "2") == prefijo
            ]
        return anotar_temporales(_solo_filial(locales, unes_objetivo)), "local"

    def _unes_para_reporte() -> str:
        """UNES que se aplica a un reporte, según el cargo de la sesión.

        Talento Humano y el admin pueden pedir una UNES concreta con ``?unes=``;
        sin ella, el reporte cubre toda la plantilla. Para cualquier otro cargo
        el parámetro se ignora y manda la UNES de la sesión: el reporte es una
        regla de acceso y no puede ampliarse desde el navegador.
        """
        if current_user().ve_toda_la_plantilla:
            return normalizar_unes(request.args.get("unes"))
        return current_unes()

    def _colaboradores_de_unes(unes: str, empresa: int = 0) -> int:
        """Cuántos colaboradores tiene la UNES y la empresa en la vista.

        ``dbo.Usuarios`` no guarda la UNES —es un dato de la sesión, no de la
        cuenta—, así que el total de colaboradores de una unidad sale del
        directorio. Si la vista no está configurada o no responde, devuelve 0: el
        resumen sigue siendo útil con las cifras de asignaciones, que salen de
        la base propia.
        """
        directorio = servicios().employees
        if not unes or not directorio.disponible:
            return 0
        try:
            return len(directorio.listar_por_unes(unes, empresa=empresa))
        except DatabaseUnavailable as exc:
            logger.warning(
                "La vista de colaboradores no respondió; el total de la UNES queda en cero. Causa: %s",
                exc.__cause__ or exc,
            )
            return 0

    def _enviar_archivo(contenido: bytes, nombre: str, mimetype: str):
        """Devuelve un archivo adjunto sin pasar por disco."""
        return send_file(
            io.BytesIO(contenido),
            mimetype=mimetype,
            as_attachment=True,
            download_name=nombre,
        )

    def _anotar_asignacion(
        asignacion: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Agrega ``sabadoHabil`` y ``dia31Habil`` a una asignación de la API.

        Las reglas de Colmena viajan también en las respuestas de crear, guardar
        y decidir: si la fila que reemplaza el estado del navegador perdiera esos
        campos, la próxima previsualización calcularía los días con otra regla.
        """
        if not asignacion:
            return asignacion
        return anotar_reglas_colmena([asignacion])[0]

    @app.get("/api/asignaciones")
    @require_auth
    def listar_asignaciones():
        """Tablero de colaboradores que le corresponde a la sesión.

        Si hay conexión con la vista corporativa, la tabla son **los
        colaboradores** con la asignación que tengan (o ninguna):

        * Talento Humano entra sin UNES y recibe **toda la plantilla de su
          empresa**.
        * El **admin** entra sin UNES y recibe la plantilla de **todas las
          empresas del grupo**, sin acotar por la empresa de su cuenta.
        * Los demás cargos reciben sólo los de la UNES con la que entraron: el
          filtro es una regla de acceso y lo aplica el servidor en el ``WHERE``.
        * Los **jefes de Colmena** (correos de ``data colmena/colmena.json``)
          reciben únicamente las cédulas de su equipo. Los tres correos de
          dirección del grupo reciben las cédulas registradas **a nombre de su
          propio correo** en ``colmena.json`` y ``data filial/filial.json``. En
          ambos casos manda el archivo, no la UNES ni la empresa de la cuenta.
        * Los **temporales de Colmena** (``data colmena/temporales.json``) llevan
          la columna «Corte» con el campo ``DIAS`` del archivo, no con el valor
          de la vista, y los días a usar se recalculan con esa cifra.

        Si la vista no responde, se devuelven sólo las asignaciones registradas:
        la pantalla sigue siendo útil aunque el servidor corporativo falle.
        """
        unes = current_unes()
        correo = current_user().correo
        alcance_colmena = alcance_de(correo)

        # El alcance de Colmena manda sobre la regla del cargo: un jefe de
        # equipo ve su lista de cédulas aunque no sea Talento Humano, y la
        # dirección del grupo ve la unión de las dos entradas de su propio
        # correo aunque su cuenta sea de una sola empresa. Se pide el máximo de
        # filas y se acota después por cédula.
        ve_toda_la_plantilla = (
            current_user().ve_toda_la_plantilla or alcance_colmena is not None
        )
        empresa = empresa_para_tablero()
        if alcance_colmena is not None:
            empresa = 0 if alcance_colmena.tipo == TIPO_GRUPO else 4

        filas, origen = _filas_tablero(
            ve_toda_la_plantilla=ve_toda_la_plantilla,
            unes_sesion=unes,
            empresa=empresa,
        )
        filas = filtrar_filas(filas, alcance_colmena)
        # SABADO HABIL y DIA 31 HABIL de los empleados de Colmena: la pantalla
        # los usa para previsualizar los días con la misma regla que el servidor.
        filas = anotar_reglas_colmena(filas)

        # El filtro por área es una herramienta de Talento Humano y del admin:
        # sólo a ellos se les anotan las filas y se les envía la lista de áreas.
        # Para el resto de cargos la respuesta queda exactamente como antes.
        #
        # El archivo de áreas depende de la empresa de la cuenta: GyJ (2) usa
        # ``areas_filial.json`` y Colmena (4) usa ``areas_colmena.json``. El
        # admin ve las dos plantillas, así que recibe las dos listas unidas. La
        # dirección del grupo también, porque su conjunto mezcla colaboradores
        # de los dos archivos.
        areas: list[str] = []
        if current_user().ve_toda_la_plantilla or alcance_colmena is not None:
            usa_las_dos_listas = current_user().es_admin or (
                alcance_colmena is not None and alcance_colmena.tipo == TIPO_GRUPO
            )
            indice = (
                cargar_indice_admin()
                if usa_las_dos_listas
                else cargar_indice_empresa(
                    4 if alcance_colmena is not None else current_company()
                )
            )
            filas = anotar_areas(filas, indice)
            areas = list(indice.areas)

        return ok(
            {
                "asignaciones": filas,
                "total": len(filas),
                "origen": origen,
                "unes": unes,
                "areas": areas,
                "alcanceColmena": alcance_colmena.tipo if alcance_colmena else "",
            }
        )

    @app.get("/api/asignaciones/<int:assignment_id>")
    @require_auth
    def obtener_asignacion(assignment_id: int):
        asignacion = servicios().assignments.obtener(assignment_id)
        if asignacion is None:
            return fail("La asignación no existe.", code="ASIGNACION_NO_EXISTE", status=404)
        return ok({"asignacion": _anotar_asignacion(asignacion)})

    @app.post("/api/asignaciones")
    @require_edicion
    def crear_asignacion():
        payload = _json_body()
        _, asignacion = servicios().assignments.crear(payload, current_user())
        servicios().notifications.avisar_asignacion(asignacion, current_user())
        return ok({"asignacion": _anotar_asignacion(asignacion)}, 201)

    @app.put("/api/asignaciones/<int:assignment_id>/periodos")
    @require_edicion
    def guardar_periodos(assignment_id: int):
        payload = _json_body()
        antes = servicios().assignments.obtener(assignment_id)
        asignacion = servicios().assignments.guardar_periodos(
            assignment_id, payload, current_user()
        )

        # Cada cambio relevante deja su aviso con la UNES de la asignación:
        # fechas distintas → aviso de asignación; observación nueva o corregida
        # → aviso con el texto. Si no cambió nada, no se ensucia la bandeja.
        notificaciones = servicios().notifications
        periodos_antes = [
            ((periodo or {}).get("inicio"), (periodo or {}).get("fin"))
            for periodo in ((antes or {}).get("periodos") or [])
        ]
        periodos_despues = [
            ((periodo or {}).get("inicio"), (periodo or {}).get("fin"))
            for periodo in (asignacion.get("periodos") or [])
        ]
        periodos_cambiados = periodos_antes != periodos_despues
        observaciones_antes = str((antes or {}).get("observaciones") or "").strip()
        observaciones_despues = str(asignacion.get("observaciones") or "").strip()

        if periodos_cambiados:
            notificaciones.avisar_asignacion(asignacion, current_user())
        if observaciones_despues and observaciones_despues != observaciones_antes:
            notificaciones.avisar_observacion(
                asignacion, current_user(), observaciones_despues
            )
        return ok({"asignacion": _anotar_asignacion(asignacion)})

    @app.post("/api/asignaciones/<int:assignment_id>/decision")
    @require_talento_humano
    def decidir_asignacion(assignment_id: int):
        """Aprobar o rechazar. Talento Humano y el admin pueden hacerlo.

        El decorador es el control real: ocultar la opción en la interfaz no
        impide que alguien llame a la API directamente.
        """
        payload = _json_body()
        asignacion = servicios().assignments.registrar_decision(
            assignment_id, payload, current_user()
        )
        servicios().notifications.avisar_decision(asignacion, current_user())
        return ok({"asignacion": _anotar_asignacion(asignacion)})

    @app.post("/api/asignaciones/<int:assignment_id>/periodos/<int:numero_periodo>/decision")
    @require_talento_humano
    def decidir_periodo_asignacion(assignment_id: int, numero_periodo: int):
        """Aprueba o rechaza un período concreto y guarda el estado resultante.

        Se persiste en el acto, sin esperar la decisión general del modal. El
        estado se deriva de los tres períodos: aprobada, rechazada, pendiente o
        en verificación.
        """
        payload = _json_body()
        asignacion = servicios().assignments.registrar_decision_periodo(
            assignment_id, numero_periodo, payload, current_user()
        )
        # La aprobación o el rechazo de un período también deja constancia en la
        # bandeja de Talento Humano y del admin, con la UNES de la asignación.
        servicios().notifications.avisar_decision_periodo(
            asignacion,
            current_user(),
            numero_periodo,
            str(payload.get("decision") or "").strip().lower(),
        )
        return ok({"asignacion": _anotar_asignacion(asignacion)})

    # -- reportes descargables ----------------------------------------------

    @app.get("/api/reportes/planilla")
    @require_auth
    def exportar_reporte_pdf():
        """Planilla de vacaciones en PDF, con la plantilla institucional.

        La cubre cualquier sesión: quien entra con una UNES sólo obtiene la de su
        unidad; Talento Humano, la que pida o toda la plantilla de su empresa; y
        el admin, la que pida o la de todas las empresas del grupo.
        """
        unes_filtro = _unes_para_reporte()
        filas, origen = _filas_tablero(
            ve_toda_la_plantilla=current_user().ve_toda_la_plantilla,
            unes_sesion=current_unes(),
            unes_solicitada=unes_filtro,
            empresa=empresa_para_tablero(),
            con_propietarios=False,
        )

        # Quien entra con una UNES sólo descarga su planilla cuando todo su
        # personal tiene las vacaciones aprobadas. Talento Humano y el admin
        # están exentos: generan el documento de cualquier UNES. El botón de la
        # interfaz se desactiva por la misma regla, pero el control real es este:
        # una llamada directa a la API no puede saltárselo.
        if not current_user().ve_toda_la_plantilla:
            if origen != "vista" or not filas or any(
                fila.get("estado") != "aprobada" for fila in filas
            ):
                return fail(
                    "La planilla estará disponible cuando todas las vacaciones "
                    "de tu UNES estén aprobadas.",
                    code="PLANILLA_PENDIENTE_APROBACION",
                    status=409,
                )

        # La descripción sólo tiene sentido cuando el reporte es de una UNES.
        desc_unes = ""
        if unes_filtro:
            desc_unes = next(
                (str(f.get("descUnes") or "") for f in filas if f.get("descUnes")), ""
            )

        pdf_bytes = generar_pdf_reporte_vacaciones(filas, unes_filtro or "", desc_unes)

        unes_part = unes_filtro or "todos"
        if not unes_part.lower().startswith("2-"):
            unes_part = f"2-{unes_part}"
        return _enviar_archivo(pdf_bytes, f"{unes_part}_vacaciones.pdf", "application/pdf")

    @app.get("/api/reportes/plano-unoee")
    @require_talento_humano
    def generar_plano():
        """Plano UNOEE en Excel sobre la plantilla oficial.

        El plano se arma **directamente desde las asignaciones registradas en la
        base** (``dbo.asignacion_vacaciones``, el equivalente en la V2 a
        ``inf_asignacion``), y no desde la vista corporativa. Lo que se descarga
        para importar tiene que ser exactamente lo grabado, aunque un colaborador
        ya no aparezca en la plantilla.

        Dos alcances:

        * **general** — sin ``?unes=``: todas las asignaciones.
        * **por UNES** — con ``?unes=``: sólo las de esa unidad. El filtro usa los
          tres últimos dígitos de la UNES (acepta ``106`` y ``2-106``), igual que
          el resto del sistema.

        Talento Humano y el admin pueden generarlo. El decorador es el control
        real: ocultar la opción en la interfaz no impide que alguien llame a la
        API directamente.
        """
        unes_filtro = _unes_para_reporte()
        filas = servicios().assignments.listar()

        if unes_filtro:
            sufijos = unes_del_grupo(unes_filtro)
            filas = [
                fila
                for fila in filas
                if any(str(fila.get("unes") or "")[-3:] == sufijo for sufijo in sufijos)
            ]

        try:
            xlsx_bytes = generar_plano_unoee(filas)
        except FileNotFoundError:
            logger.error("No se encontró la plantilla del plano UNOEE.")
            return fail(
                "La plantilla del plano no está disponible. Contacta a Soporte.",
                code="PLANTILLA_NO_DISPONIBLE",
                status=500,
            )

        nombre = (
            f"plano_vacaciones_unes_{unes_filtro}.xlsx"
            if unes_filtro
            else "plano_vacaciones_general.xlsx"
        )
        return _enviar_archivo(xlsx_bytes, nombre, XLSX_MIME)

    def _filas_informe() -> list[dict[str, Any]]:
        """Asignaciones visibles para la sesión, con los filtros del informe.

        Aplica el alcance por empresa de Talento Humano, el filtro por UNES y el
        filtro por área. Es el mismo conjunto para el informe general y para el
        informe por rango de fechas; la ruta de fechas lo acota después por los
        períodos de vacaciones.
        """
        unes_filtro = _unes_para_reporte()
        area_filtro = " ".join(str(request.args.get("area") or "").split())
        filas = servicios().assignments.listar()

        # Talento Humano ve las asignaciones de su empresa; el admin, todas.
        empresa = empresa_para_tablero()
        if empresa:
            prefijo = str(empresa)
            filas = [
                fila
                for fila in filas
                if (empresa_de_unes(fila.get("unes")) or "2") == prefijo
            ]

        if unes_filtro:
            sufijos = unes_del_grupo(unes_filtro)
            filas = [
                fila
                for fila in filas
                if any(str(fila.get("unes") or "")[-3:] == sufijo for sufijo in sufijos)
            ]

        if area_filtro:
            indice = (
                cargar_indice_admin()
                if current_user().es_admin
                else cargar_indice_empresa(current_company())
            )
            filas = [
                fila
                for fila in filas
                if indice.area_de(fila.get("identificacion")) == area_filtro
            ]

        return filas

    @app.get("/api/reportes/informe-vacaciones")
    @require_talento_humano
    def exportar_informe_vacaciones():
        """Informe en Excel de las vacaciones registradas.

        Se arma con la tabla ``dbo.asignacion_vacaciones`` —no con la vista de
        colaboradores—, así que incluye exactamente lo que está grabado, aunque
        un colaborador ya no aparezca en la plantilla. Lleva las columnas de la
        tabla menos los campos internos de auditoría y decisión:
        ``fecha_registro``, ``fecha_update``, ``th_asignacion``,
        ``aprobacion_rechazo_f1..f3`` y ``estado_asignacion``.

        Filtros opcionales:

        * ``?unes=``: acota a esa unidad (acepta ``106`` y ``2-106``). Talento
          Humano y el admin pueden pedirla; para el resto manda la UNES de la
          sesión, igual que en los demás reportes.
        * ``?area=``: acota por el área de la cédula según el archivo de áreas
          de la empresa (GyJ o Colmena). El admin reúne las dos listas.

        ``empresa_para_tablero()`` mantiene el alcance por compañía de Talento
        Humano; el admin recibe las asignaciones de todas las empresas.
        """
        filas = _filas_informe()
        xlsx_bytes = generar_informe_vacaciones_excel(filas)
        return _enviar_archivo(
            xlsx_bytes, "informe_vacaciones.xlsx", XLSX_MIME
        )

    @app.get("/api/reportes/informe-por-fechas")
    @require_talento_humano
    def exportar_informe_por_fechas():
        """Volcado de ``dbo.asignacion_vacaciones`` para un rango de fechas.

        ``?inicio=`` y ``?fin=`` son obligatorios y se comparan contra los
        **períodos de vacaciones** de la asignación (``periodo1_fecha1``...
        ``periodo3_fecha2``). Se incluye el colaborador cuando al menos uno de
        sus tres períodos se cruza con el rango. El Excel lleva las columnas que
        pidió el negocio, incluidos los campos de auditoría y las decisiones por
        período.

        También acepta los filtros opcionales ``?unes=`` y ``?area=`` con el
        mismo alcance por empresa y por rol que el informe general.
        """
        inicio_texto = str(request.args.get("inicio") or "").strip()
        fin_texto = str(request.args.get("fin") or "").strip()
        if not inicio_texto or not fin_texto:
            return fail(
                "Indica la fecha inicial y la fecha final del rango.",
                code="RANGO_FECHAS_REQUERIDO",
                status=400,
            )
        try:
            inicio = date.fromisoformat(inicio_texto)
            fin = date.fromisoformat(fin_texto)
        except ValueError:
            return fail(
                "El rango de fechas no es válido. Usa el formato aaaa-mm-dd.",
                code="RANGO_FECHAS_INVALIDO",
                status=400,
            )
        if fin < inicio:
            return fail(
                "La fecha final no puede ser anterior a la fecha inicial.",
                code="RANGO_FECHAS_INVALIDO",
                status=400,
            )

        def _fecha_de_periodo(valor: Any) -> date | None:
            texto = str(valor or "").strip()
            if not texto:
                return None
            try:
                return date.fromisoformat(texto[:10])
            except ValueError:
                return None

        filas = []
        for fila in _filas_informe():
            for periodo in fila.get("periodos") or []:
                periodo = periodo or {}
                inicio_periodo = _fecha_de_periodo(periodo.get("inicio"))
                fin_periodo = _fecha_de_periodo(periodo.get("fin"))
                if inicio_periodo is None or fin_periodo is None:
                    continue
                # Basta con que un período se cruce con el rango: puede empezar
                # antes y terminar dentro, empezar dentro y terminar después, o
                # contenerlo por completo.
                if inicio_periodo <= fin and fin_periodo >= inicio:
                    filas.append(fila)
                    break

        xlsx_bytes = generar_informe_por_fechas_excel(filas)
        return _enviar_archivo(
            xlsx_bytes,
            "informe_por_fechas.xlsx",
            XLSX_MIME,
        )


    # -- notificaciones -----------------------------------------------------

    @app.get("/api/notificaciones")
    @require_auth
    def listar_notificaciones():
        """Bandeja de avisos con el alcance del rol.

        El admin ve los avisos de las compañías 2 y 4; Talento Humano, los de su
        propia compañía; cualquier otro cargo, sólo los avisos que registró.
        Lo decide el servicio con el rol y la compañía de la sesión, no la
        petición.
        """
        avisos = servicios().notifications.listar_para(current_user())
        return ok({"notificaciones": avisos, "total": len(avisos)})

    @app.get("/api/notificaciones/mias")
    @require_auth
    def listar_mis_notificaciones():
        """Avisos generados por la persona que consulta (``usuario_id``)."""
        avisos = servicios().notifications.listar_para_usuario(current_user().id)
        return ok({"notificaciones": avisos, "total": len(avisos)})

    # -- resumen ------------------------------------------------------------

    @app.get("/api/resumen")
    @require_auth
    def resumen():
        """Totales del resumen.

        Talento Humano y el admin ven la empresa completa. Cualquier otro cargo
        recibe sólo los de la UNES con la que entró: el alcance es una regla de
        acceso y lo aplica el servidor, no la interfaz.
        """
        if current_user().ve_toda_la_plantilla:
            return ok(servicios().dashboard.resumen())

        unes = current_unes()
        datos = servicios().dashboard.resumen(unes=unes)
        # «Usuarios registrados» para una UNES es su plantilla de colaboradores
        # dentro de la empresa de la cuenta.
        datos["totales"]["usuarios"] = _colaboradores_de_unes(unes, current_company())
        return ok(datos)

    return app


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as error:
        print(f"\n[configuración] {error}\n")
        return 2

    app = create_app(settings)
    logger.info(
        "API escuchando en http://%s:%s (base: %s)",
        settings.host,
        settings.port,
        settings.database.safe_target(),
    )
    # threaded=True: Flask atiende varias peticiones; el pool de conexiones y el
    # almacén de sesiones están protegidos con cerrojo.
    app.run(host=settings.host, port=settings.port, debug=False, threaded=True, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
