"""Prueba end-to-end del backend contra la base real.

    cd backend
    python test_backend.py

Cubre lo que puede fallar en silencio: credenciales, control de rol,
administración de usuarios, persistencia de los períodos, decisiones que generan
notificaciones y el resumen.

Deja la base con datos de prueba. Úsala contra una base de desarrollo.
"""

from __future__ import annotations

import io
import sys
import uuid
from datetime import date, timedelta

from app import create_app
from assignments import normalizar_periodos
from colmena import anotar_dia_31_habil
from config import load_settings
from db import Database
from dias_inhabiles import dias_habiles
from security import hash_password, looks_hashed

PASSED: list[str] = []
FAILED: list[str] = []

# Contraseña de prueba que se deja a los usuarios de Talento Humano. Se fija una
# conocida porque los hashes de la base corresponden a contraseñas que no
# conocemos.
PASSWORD_TH = "Temporal1"
PASSWORD_ADMIN = "Temporal7"
PASSWORD_OTRO = "Temporal9*"

# UNES de trabajo para la prueba. Existe en la vista corporativa (UNES SABANETA).
UNES_PRUEBA = "109"

TH_CARGO = "talento humano"
ADMIN_CARGO = "admin"
OTRO_CARGO = "gerente unes"


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  PASS  {name}")
    else:
        FAILED.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}")


def main() -> int:
    settings = load_settings()
    app = create_app(settings)
    client = app.test_client()
    database = Database(settings.database)

    # ------------------------------------------------------------------
    # Preparación: un usuario de Talento Humano activo con contraseña conocida
    # y otro de cargo distinto para poder comprobar el control de rol.
    #
    # No se da por hecho que exista ninguno: si no hay, se crea uno. Así la
    # prueba no depende de que alguien haya dejado la base en cierto estado —y
    # tampoco se rompe si se cambia el cargo del usuario que estaba.
    # ------------------------------------------------------------------
    print("\n================ PREPARACIÓN ================")
    fila = database.query_one(
        "SELECT TOP 1 id, correo, nombre FROM dbo.Usuarios "
        "WHERE LOWER(cargo) = ? AND LOWER(ISNULL(activo, '')) IN ('si', 'sí', '1', 'true') "
        "ORDER BY id",
        (TH_CARGO,),
    )

    if fila is None:
        sufijo_th = uuid.uuid4().hex[:8]
        correo_th = f"prueba.th.{sufijo_th}@example.com"
        with database.cursor(commit=True) as cursor:
            cursor.execute(
                "INSERT INTO dbo.Usuarios "
                "(nombre, correo, password_hash, cargo, company, activo, fecha_creacion) "
                "OUTPUT INSERTED.id VALUES (?, ?, ?, ?, 2, 'si', GETDATE())",
                ("Talento Humano De Prueba", correo_th, hash_password(PASSWORD_TH), TH_CARGO),
            )
            th_id = int(cursor.fetchone()[0])
        th_correo = correo_th
        print(f"  No había Talento Humano activo: se creó id={th_id} correo={th_correo}")
    else:
        th_id, th_correo = int(fila[0]), str(fila[1])
        database.execute(
            "UPDATE dbo.Usuarios SET password_hash = ?, activo = 'si' WHERE id = ?",
            (hash_password(PASSWORD_TH), th_id),
        )
        print(f"  Talento Humano: id={th_id} correo={th_correo} (contraseña fijada para la prueba)")

    sufijo = uuid.uuid4().hex[:8]
    otro_correo = f"prueba.otro.{sufijo}@example.com"

    # Un admin activo: es el único cargo que puede administrar cuentas.
    fila_admin = database.query_one(
        "SELECT TOP 1 id, correo FROM dbo.Usuarios "
        "WHERE LOWER(cargo) = ? AND LOWER(ISNULL(activo, '')) IN ('si', 'sí', '1', 'true') "
        "ORDER BY id",
        (ADMIN_CARGO,),
    )

    if fila_admin is None:
        correo_admin = f"prueba.admin.{uuid.uuid4().hex[:8]}@example.com"
        with database.cursor(commit=True) as cursor:
            cursor.execute(
                "INSERT INTO dbo.Usuarios "
                "(nombre, correo, password_hash, cargo, company, activo, fecha_creacion) "
                "OUTPUT INSERTED.id VALUES (?, ?, ?, ?, 2, 'si', GETDATE())",
                ("Admin De Prueba", correo_admin, hash_password(PASSWORD_ADMIN), ADMIN_CARGO),
            )
            admin_id = int(cursor.fetchone()[0])
        print(f"  No había admin activo: se creó id={admin_id} correo={correo_admin}")
    else:
        admin_id, correo_admin = int(fila_admin[0]), str(fila_admin[1])
        database.execute(
            "UPDATE dbo.Usuarios SET password_hash = ?, activo = 'si' WHERE id = ?",
            (hash_password(PASSWORD_ADMIN), admin_id),
        )
        print(f"  Admin: id={admin_id} correo={correo_admin} (contraseña fijada para la prueba)")

    # ------------------------------------------------------------------
    print("\n================ LOGIN ================")
    # Talento Humano entra sólo con correo y contraseña: su tablero es la
    # plantilla completa de la empresa y no necesita una UNES.
    respuesta = client.post(
        "/api/auth/login", json={"correo": th_correo, "password": PASSWORD_TH}
    )
    cuerpo = respuesta.get_json() or {}
    check("Talento Humano entra sin UNES", respuesta.status_code == 200, str(respuesta.status_code))
    usuario_sin_unes = cuerpo.get("usuario") or {}
    check(
        "la sesión de Talento Humano queda sin UNES",
        usuario_sin_unes.get("unes") == "",
        str(usuario_sin_unes.get("unes")),
    )
    token_th = cuerpo.get("token")
    if not token_th:
        print("Sin token de Talento Humano no se puede continuar.")
        return 1
    auth_th = {"Authorization": f"Bearer {token_th}"}

    # Una UNES escrita con formato inválido se rechaza antes de tocar la base.
    respuesta = client.post(
        "/api/auth/login",
        json={"correo": th_correo, "password": PASSWORD_TH, "unes": "abc"},
    )
    check("rechaza una UNES con formato inválido", respuesta.status_code == 400, str(respuesta.status_code))
    check("código UNES_INVALIDA", (respuesta.get_json() or {}).get("code") == "UNES_INVALIDA")

    # Si la escribe, se conserva en la sesión.
    respuesta = client.post(
        "/api/auth/login",
        json={"correo": th_correo, "password": PASSWORD_TH, "unes": UNES_PRUEBA},
    )
    cuerpo = respuesta.get_json() or {}
    check("login de Talento Humano con UNES", respuesta.status_code == 200, str(respuesta.status_code))
    usuario = cuerpo.get("usuario") or {}
    check("la sesión declara el cargo", usuario.get("cargo", "").lower() == TH_CARGO, str(usuario.get("cargo")))
    check("la sesión dice que es Talento Humano", usuario.get("esTalentoHumano") is True)
    check("la sesión dice que puede aprobar", usuario.get("puedeAprobar") is True)
    check("la sesión conserva la UNES digitada", usuario.get("unes") == UNES_PRUEBA, str(usuario.get("unes")))
    check("la respuesta NO trae password_hash", "password_hash" not in respuesta.get_data(as_text=True))

    respuesta = client.get("/api/auth/session", headers=auth_th)
    check(
        "GET /api/auth/session confirma el cargo",
        (respuesta.get_json() or {}).get("usuario", {}).get("cargo", "").lower() == TH_CARGO,
    )
    check(
        "la sesión no se emite para una cuenta inactiva",
        (respuesta.get_json() or {}).get("usuario", {}).get("activo") is True,
    )

    # El admin también entra sin UNES: ve toda la plantilla y administra cuentas.
    respuesta = client.post(
        "/api/auth/login", json={"correo": correo_admin, "password": PASSWORD_ADMIN}
    )
    cuerpo_admin = respuesta.get_json() or {}
    check("el admin entra sin UNES", respuesta.status_code == 200, str(respuesta.status_code))
    usuario_admin = cuerpo_admin.get("usuario") or {}
    check("la sesión dice que es admin", usuario_admin.get("esAdmin") is True)
    check(
        "el admin ve toda la plantilla",
        usuario_admin.get("veTodaLaPlantilla") is True,
    )
    check(
        "el admin también puede aprobar y rechazar",
        usuario_admin.get("puedeAprobar") is True,
    )
    token_admin = cuerpo_admin.get("token")
    if not token_admin:
        print("Sin token de admin no se puede continuar.")
        return 1
    auth_admin = {"Authorization": f"Bearer {token_admin}"}

    # ------------------------------------------------------------------
    print("\n================ ADMINISTRACIÓN DE USUARIOS ================")
    # Talento Humano ya no administra cuentas: sólo el admin.
    respuesta = client.get("/api/usuarios", headers=auth_th)
    check(
        "Talento Humano NO puede listar usuarios (403)",
        respuesta.status_code == 403,
        str(respuesta.status_code),
    )

    respuesta = client.get("/api/usuarios", headers=auth_admin)
    usuarios = (respuesta.get_json() or {}).get("usuarios", [])
    check("listar usuarios", respuesta.status_code == 200 and len(usuarios) > 0, str(respuesta.status_code))
    check("el listado no expone password_hash", "password_hash" not in respuesta.get_data(as_text=True))
    check("el listado trae el cargo", "cargo" in (usuarios[0] if usuarios else {}))

    respuesta = client.post(
        "/api/usuarios",
        headers=auth_admin,
        json={
            "nombre": "Prueba Otro Cargo",
            "correo": otro_correo,
            "cargo": OTRO_CARGO,
            "company": 2,
            "password": PASSWORD_OTRO,
        },
    )
    creado = (respuesta.get_json() or {}).get("usuario") or {}
    check("crear usuario", respuesta.status_code == 201, f"{respuesta.status_code} {respuesta.get_data(as_text=True)[:120]}")
    check("el usuario creado queda con su cargo", creado.get("cargo") == OTRO_CARGO)
    check("el usuario creado queda con su empresa", creado.get("company") == 2, str(creado.get("company")))
    check("el usuario creado NO es Talento Humano", creado.get("esTalentoHumano") is False)
    otro_id = creado.get("id")
    if not otro_id:
        print("Sin el usuario creado no se puede continuar.")
        return 1

    respuesta = client.post(
        "/api/usuarios",
        headers=auth_admin,
        json={"nombre": "Duplicado", "correo": otro_correo, "cargo": OTRO_CARGO, "company": 2, "password": PASSWORD_OTRO, "unes": UNES_PRUEBA},
    )
    check("rechaza un correo duplicado", respuesta.status_code == 409, str(respuesta.status_code))

    respuesta = client.post(
        "/api/usuarios", headers=auth_admin, json={"nombre": "", "correo": "no-es-correo", "cargo": "", "password": "corta"}
    )
    check("rechaza datos incompletos", respuesta.status_code == 400, str(respuesta.status_code))

    respuesta = client.put(
        f"/api/usuarios/{otro_id}", headers=auth_admin, json={"nombre": "Prueba Editada", "cargo": "analista"}
    )
    check("editar usuario", respuesta.status_code == 200, str(respuesta.status_code))
    check(
        "el cambio se guardó",
        ((respuesta.get_json() or {}).get("usuario") or {}).get("nombre") == "Prueba Editada",
    )

    # ------------------------------------------------------------------
    print("\n================ CONTROL DE ROL ================")
    # Un cargo distinto a Talento Humano sí necesita la UNES: su listado se
    # filtra por ella. Las credenciales son correctas, así que el error no es
    # "credenciales incorrectas" sino que falta el dato.
    respuesta = client.post(
        "/api/auth/login",
        json={"correo": otro_correo, "password": PASSWORD_OTRO},
    )
    check("otro cargo sin UNES no entra", respuesta.status_code == 400, str(respuesta.status_code))
    check(
        "código UNES_REQUERIDA",
        (respuesta.get_json() or {}).get("code") == "UNES_REQUERIDA",
        str(respuesta.get_data(as_text=True)[:120]),
    )

    respuesta = client.post(
        "/api/auth/login",
        json={"correo": otro_correo, "password": PASSWORD_OTRO, "unes": UNES_PRUEBA},
    )
    cuerpo_otro = respuesta.get_json() or {}
    check("login del usuario de otro cargo", respuesta.status_code == 200, str(respuesta.status_code))
    check("la sesión dice que no puede aprobar", (cuerpo_otro.get("usuario") or {}).get("puedeAprobar") is False)
    token_otro = cuerpo_otro.get("token")
    auth_otro = {"Authorization": f"Bearer {token_otro}"}

    respuesta = client.get("/api/usuarios", headers=auth_otro)
    check("otro cargo NO puede listar usuarios (403)", respuesta.status_code == 403, str(respuesta.status_code))
    check("código FORBIDDEN_ROLE", (respuesta.get_json() or {}).get("code") == "FORBIDDEN_ROLE")

    respuesta = client.post(
        "/api/usuarios",
        headers=auth_otro,
        json={"nombre": "Intruso", "correo": f"intruso.{sufijo}@example.com", "cargo": TH_CARGO, "password": PASSWORD_OTRO, "unes": UNES_PRUEBA},
    )
    check("otro cargo NO puede crear usuarios (403)", respuesta.status_code == 403, str(respuesta.status_code))
    check(
        "no se creó el intruso",
        database.query_one("SELECT COUNT(*) FROM dbo.Usuarios WHERE correo = ?", (f"intruso.{sufijo}@example.com",))[0] == 0,
    )

    respuesta = client.delete(f"/api/usuarios/{otro_id}", headers=auth_otro)
    check("otro cargo NO puede eliminar usuarios (403)", respuesta.status_code == 403, str(respuesta.status_code))
    check(
        "el usuario sigue existiendo",
        database.query_one("SELECT COUNT(*) FROM dbo.Usuarios WHERE id = ?", (otro_id,))[0] == 1,
    )

    # ------------------------------------------------------------------
    print("\n================ ASIGNACIONES ================")
    respuesta = client.get("/api/asignaciones", headers=auth_otro)
    check("cualquier sesión puede listar asignaciones", respuesta.status_code == 200, str(respuesta.status_code))

    hoy = date.today()

    # Regla de días: los domingos y festivos de `fechas_inactivas.json` no suman.
    # Se comprueba con fechas fijas para no depender del día en que se ejecute.
    check(
        "un rango sin fechas inactivas cuenta todos sus días",
        dias_habiles(date(2026, 3, 2), date(2026, 3, 6)) == 5,
    )
    check(
        "diciembre 2026 descuenta sus domingos y festivos (25 de 31)",
        dias_habiles(date(2026, 12, 1), date(2026, 12, 31)) == 25,
    )
    # DIA 31 HABIL: sólo deja de contar cuando el valor es NO. Sin dato, el día
    # 31 sigue el cálculo general. Se usa marzo de 2026 (sin festivos en la
    # lista) para aislar la regla.
    check(
        "DIA 31 HABIL = NO descuenta el día 31",
        dias_habiles(date(2026, 3, 30), date(2026, 3, 31), dia_31_habil=False) == 1,
    )
    check(
        "DIA 31 HABIL = SI cuenta el día 31",
        dias_habiles(date(2026, 3, 30), date(2026, 3, 31), dia_31_habil=True) == 2,
    )
    check(
        "sin dato de DIA 31 HABIL el día 31 cuenta",
        dias_habiles(date(2026, 3, 30), date(2026, 3, 31)) == 2,
    )

    # La regla es exclusiva de la empresa 4: la misma cédula de Colmena con
    # DIA 31 HABIL = NO descuenta el 31 en su empresa, pero no en otra.
    _, total_colmena = normalizar_periodos(
        [{"inicio": "2026-03-30", "fin": "2026-03-31"}],
        identificacion="1030664218",
        empresa="4",
    )
    _, total_otra = normalizar_periodos(
        [{"inicio": "2026-03-30", "fin": "2026-03-31"}],
        identificacion="1030664218",
        empresa="2",
    )
    check("DIA 31 HABIL se aplica en la empresa 4", total_colmena == 1, str(total_colmena))
    check("DIA 31 HABIL no se aplica en otras empresas", total_otra == 2, str(total_otra))

    anotadas = anotar_dia_31_habil(
        [
            {"identificacion": "1030664218", "unes": "4-301"},
            {"identificacion": "1030664218", "unes": "2-109"},
        ]
    )
    check(
        "dia31Habil sólo se anota en filas de la empresa 4",
        anotadas[0].get("dia31Habil") is False and "dia31Habil" not in anotadas[1],
        str(anotadas),
    )

    payload = {
        "identificacion": f"9{sufijo[:6]}",
        "empleado": "Empleado De Prueba",
        "cargo": "Auxiliar",
        "descUnes": "UNES de prueba",
        "unes": "UNES 999",
        "correo": otro_correo,
        # Con decimal a propósito: los días a corte de la vista vienen así (7.2) y
        # el resultado guardado tiene que conservar ese decimal.
        "diasACorte": 7.2,
        "observaciones": "Registro creado por la prueba automática.",
        "periodos": [
            {"inicio": hoy.isoformat(), "fin": (hoy + timedelta(days=4)).isoformat()},
            {"inicio": (hoy + timedelta(days=10)).isoformat(), "fin": (hoy + timedelta(days=12)).isoformat()},
            {"inicio": None, "fin": None},
        ],
    }
    respuesta = client.post("/api/asignaciones", headers=auth_th, json=payload)
    creada = (respuesta.get_json() or {}).get("asignacion") or {}
    check("crear asignación con tres períodos", respuesta.status_code == 201, f"{respuesta.status_code} {respuesta.get_data(as_text=True)[:160]}")
    asignacion_id = creada.get("id")
    # Los días son hábiles: se descuentan los inactivos que caigan en el rango,
    # por eso el esperado se calcula con la misma regla y no con días calendario.
    esperado_p1 = dias_habiles(hoy, hoy + timedelta(days=4))
    esperado_p2 = dias_habiles(hoy + timedelta(days=10), hoy + timedelta(days=12))
    check(
        f"los días del período 1 descuentan inactivos ({esperado_p1})",
        creada.get("periodos", [{}])[0].get("dias") == esperado_p1,
        str(creada.get("periodos")),
    )
    check(
        f"los días del período 2 descuentan inactivos ({esperado_p2})",
        creada.get("periodos", [{}, {}])[1].get("dias") == esperado_p2,
        str(creada.get("periodos")),
    )
    check(
        f"el total es la suma ({esperado_p1 + esperado_p2})",
        creada.get("totalDias") == esperado_p1 + esperado_p2,
        str(creada.get("totalDias")),
    )
    check("el estado inicial es pendiente", creada.get("estado") == "pendiente")
    check("la fecha de regreso se calcula", bool(creada.get("fechaRegreso")), str(creada.get("fechaRegreso")))

    if not asignacion_id:
        print("Sin la asignación creada no se puede continuar.")
        return 1

    # El total que envía el cliente NO debe imponerse sobre el calculado.
    respuesta = client.put(
        f"/api/asignaciones/{asignacion_id}/periodos",
        headers=auth_th,
        json={
            "periodos": [
                {"inicio": hoy.isoformat(), "fin": (hoy + timedelta(days=19)).isoformat()},
                {"inicio": None, "fin": None},
                {"inicio": None, "fin": None},
            ],
            "totalDias": 1,
            "fechaIngreso": (hoy + timedelta(days=20)).isoformat(),
        },
    )
    actualizada = (respuesta.get_json() or {}).get("asignacion") or {}
    check("guardar períodos", respuesta.status_code == 200, str(respuesta.status_code))
    esperado20 = dias_habiles(hoy, hoy + timedelta(days=19))
    check(
        f"el total se recalcula y no se acepta el del cliente ({esperado20})",
        actualizada.get("totalDias") == esperado20,
        str(actualizada.get("totalDias")),
    )

    respuesta = client.put(
        f"/api/asignaciones/{asignacion_id}/periodos",
        headers=auth_th,
        json={
            "periodos": [
                {"inicio": hoy.isoformat(), "fin": (hoy + timedelta(days=10)).isoformat()},
                {"inicio": (hoy + timedelta(days=5)).isoformat(), "fin": (hoy + timedelta(days=8)).isoformat()},
                {"inicio": None, "fin": None},
            ]
        },
    )
    check("rechaza períodos que se cruzan", respuesta.status_code == 400, str(respuesta.status_code))
    check("código PERIODOS_CRUZADOS", (respuesta.get_json() or {}).get("code") == "PERIODOS_CRUZADOS")

    respuesta = client.put(
        f"/api/asignaciones/{asignacion_id}/periodos",
        headers=auth_th,
        json={"periodos": [{"inicio": (hoy + timedelta(days=5)).isoformat(), "fin": hoy.isoformat()}]},
    )
    check("rechaza un rango invertido", respuesta.status_code == 400, str(respuesta.status_code))

    # ------------------------------------------------------------------
    print("\n================ DECISIONES Y NOTIFICACIONES ================")
    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/decision",
        headers=auth_otro,
        json={"decision": "rechazada", "motivo": "Intento sin permiso"},
    )
    check("otro cargo NO puede aprobar ni rechazar (403)", respuesta.status_code == 403, str(respuesta.status_code))

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/decision",
        headers=auth_th,
        json={"decision": "rechazada"},
    )
    check("rechazar sin motivo se rechaza", respuesta.status_code == 400, str(respuesta.status_code))
    check("código MOTIVO_REQUERIDO", (respuesta.get_json() or {}).get("code") == "MOTIVO_REQUERIDO")

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/decision",
        headers=auth_th,
        json={"decision": "rechazada", "motivo": "Fechas superpuestas con el turno.", "observaciones": "Avisado por correo."},
    )
    rechazada = (respuesta.get_json() or {}).get("asignacion") or {}
    check("rechazar con motivo", respuesta.status_code == 200, str(respuesta.status_code))
    check("el estado queda rechazada", rechazada.get("estado") == "rechazada")
    check("el motivo se guardó", rechazada.get("motivoRechazo") == "Fechas superpuestas con el turno.")

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/decision",
        headers=auth_th,
        json={"decision": "aprobada", "decisionesPeriodos": ["aprobada", None, None]},
    )
    aprobada = (respuesta.get_json() or {}).get("asignacion") or {}
    periodos_aprobados = aprobada.get("periodos") or []
    check("aprobar", respuesta.status_code == 200, str(respuesta.status_code))
    check("el estado queda aprobada", aprobada.get("estado") == "aprobada")
    check("al aprobar se limpia el motivo de rechazo", aprobada.get("motivoRechazo") is None)
    check(
        "la decisión del período 1 se guarda",
        periodos_aprobados[0].get("decision") == "aprobada",
        str(periodos_aprobados),
    )
    check(
        "los períodos sin decisión quedan vacíos",
        periodos_aprobados[1].get("decision") is None
        and periodos_aprobados[2].get("decision") is None,
        str(periodos_aprobados),
    )
    guardado_decision = database.query_one(
        "SELECT aprobacion_rechazo_f1, aprobacion_rechazo_f2, aprobacion_rechazo_f3 "
        "FROM dbo.asignacion_vacaciones WHERE id = ?",
        (asignacion_id,),
    )
    check(
        "las decisiones quedan en las columnas aprobacion_rechazo_f1..f3",
        guardado_decision is not None
        and guardado_decision[0] == "aprobada"
        and guardado_decision[1] is None
        and guardado_decision[2] is None,
        str(guardado_decision),
    )

    # ------------------------------------------------------------------
    print("\n================ DECISIÓN POR PERÍODO ================")
    # Dos períodos programados y uno vacío para probar las reglas de estado.
    respuesta = client.put(
        f"/api/asignaciones/{asignacion_id}/periodos",
        headers=auth_th,
        json={
            "periodos": [
                {"inicio": hoy.isoformat(), "fin": (hoy + timedelta(days=17)).isoformat()},
                {"inicio": (hoy + timedelta(days=20)).isoformat(), "fin": (hoy + timedelta(days=37)).isoformat()},
                {"inicio": None, "fin": None},
            ]
        },
    )
    check("se reprograman dos períodos para las decisiones", respuesta.status_code == 200, str(respuesta.status_code))

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/periodos/1/decision",
        headers=auth_otro,
        json={"decision": "aprobada"},
    )
    check("otro cargo NO puede decidir un período (403)", respuesta.status_code == 403, str(respuesta.status_code))

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/periodos/2/decision",
        headers=auth_th,
        json={"decision": "aprobada"},
    )
    parcial = (respuesta.get_json() or {}).get("asignacion") or {}
    check("aprobar un período responde 200", respuesta.status_code == 200, str(respuesta.status_code))
    check("con un período aprobado y otro sin decidir queda pendiente", parcial.get("estado") == "pendiente", str(parcial.get("estado")))
    check(
        "la decisión del período 2 se guarda en su columna",
        (parcial.get("aprobacionRechazoF2") == "aprobada"),
        str(parcial.get("aprobacionRechazoF2")),
    )

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/periodos/1/decision",
        headers=auth_th,
        json={"decision": "rechazada", "motivo": "El período 1 se cruza con el turno."},
    )
    mixta = (respuesta.get_json() or {}).get("asignacion") or {}
    check("rechazar un período responde 200", respuesta.status_code == 200, str(respuesta.status_code))
    check("con un rechazo y un aprobado queda en verificación", mixta.get("estado") == "en_verificacion", str(mixta.get("estado")))
    check("la decisión del período 1 se guarda en su columna", mixta.get("aprobacionRechazoF1") == "rechazada", str(mixta.get("aprobacionRechazoF1")))

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/periodos/2/decision",
        headers=auth_th,
        json={"decision": "rechazada"},
    )
    todos_rechazados = (respuesta.get_json() or {}).get("asignacion") or {}
    check("con todos los períodos rechazados queda rechazada", todos_rechazados.get("estado") == "rechazada", str(todos_rechazados.get("estado")))

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/periodos/1/decision",
        headers=auth_th,
        json={"decision": "aprobada"},
    )
    de_nuevo_mixta = (respuesta.get_json() or {}).get("asignacion") or {}
    check("al aprobar uno de los rechazados vuelve a verificación", de_nuevo_mixta.get("estado") == "en_verificacion", str(de_nuevo_mixta.get("estado")))

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/periodos/2/decision",
        headers=auth_th,
        json={"decision": "aprobada"},
    )
    todos_aprobados = (respuesta.get_json() or {}).get("asignacion") or {}
    check("con todos los períodos aprobados queda aprobada", todos_aprobados.get("estado") == "aprobada", str(todos_aprobados.get("estado")))
    check("al aprobar todo se limpia el motivo", todos_aprobados.get("motivoRechazo") is None, str(todos_aprobados.get("motivoRechazo")))

    respuesta = client.post(
        f"/api/asignaciones/{asignacion_id}/periodos/3/decision",
        headers=auth_th,
        json={"decision": "aprobada"},
    )
    check(
        "no se puede decidir un período que no está programado",
        respuesta.status_code == 400
        and (respuesta.get_json() or {}).get("code") == "PERIODO_SIN_PROGRAMAR",
        str(respuesta.status_code),
    )

    guardado_periodos = database.query_one(
        "SELECT aprobacion_rechazo_f1, aprobacion_rechazo_f2, aprobacion_rechazo_f3 "
        "FROM dbo.asignacion_vacaciones WHERE id = ?",
        (asignacion_id,),
    )
    check(
        "las decisiones por período quedan persistidas en la tabla",
        guardado_periodos is not None
        and guardado_periodos[0] == "aprobada"
        and guardado_periodos[1] == "aprobada"
        and guardado_periodos[2] is None,
        str(guardado_periodos),
    )

    # ------------------------------------------------------------------
    print("\n================ SIN DUPLICADOS ================")
    # Volver a programar las fechas del mismo colaborador no puede dejar dos
    # filas: la segunda alta reutiliza la asignación y, al decidir (también por
    # período), se limpian las copias exactas que hubiera de versiones previas.
    cedula_unica = f"8{sufijo[:6]}"

    def asignacion_de_prueba(desplazamiento: int) -> dict:
        return {
            **payload,
            "identificacion": cedula_unica,
            "empleado": "Empleado Sin Duplicados",
            "periodos": [
                {
                    "inicio": (hoy + timedelta(days=desplazamiento)).isoformat(),
                    "fin": (hoy + timedelta(days=desplazamiento + 4)).isoformat(),
                },
                {"inicio": None, "fin": None},
                {"inicio": None, "fin": None},
            ],
        }

    primera = client.post("/api/asignaciones", headers=auth_th, json=asignacion_de_prueba(40))
    primera_asignacion = (primera.get_json() or {}).get("asignacion") or {}
    id_unico = primera_asignacion.get("id")
    check("primera alta del colaborador de prueba", primera.status_code == 201, str(primera.status_code))

    segunda = client.post("/api/asignaciones", headers=auth_th, json=asignacion_de_prueba(60))
    segunda_asignacion = (segunda.get_json() or {}).get("asignacion") or {}
    check("la segunda alta reutiliza el mismo radicado", segunda_asignacion.get("id") == id_unico, f"{segunda_asignacion.get('id')} != {id_unico}")
    filas_unicas = database.query_one(
        "SELECT COUNT(*) FROM dbo.asignacion_vacaciones WHERE identificacion = ?",
        (cedula_unica,),
    )[0]
    check("no se duplica la fila al reprogramar las fechas", filas_unicas == 1, str(filas_unicas))

    # Se simula una copia exacta que pudo dejar una versión anterior.
    database.execute(
        "INSERT INTO dbo.asignacion_vacaciones ("
        "identificacion, empleado, cargo, desc_unes, unes, correo, estado_asignacion, "
        "dias_a_corte, observaciones, periodo1_fecha1, periodo1_fecha2, periodo1_dias1, "
        "periodo2_fecha1, periodo2_fecha2, periodo2_dias2, "
        "periodo3_fecha1, periodo3_fecha2, periodo3_dias3, "
        "total_dias_empleado, motivo_rechazo, th_asignacion, fecha_regreso, "
        "fecha_reintegro_lab, fecha_registro, fecha_update) "
        "SELECT identificacion, empleado, cargo, desc_unes, unes, correo, estado_asignacion, "
        "dias_a_corte, observaciones, periodo1_fecha1, periodo1_fecha2, periodo1_dias1, "
        "periodo2_fecha1, periodo2_fecha2, periodo2_dias2, "
        "periodo3_fecha1, periodo3_fecha2, periodo3_dias3, "
        "total_dias_empleado, motivo_rechazo, th_asignacion, fecha_regreso, "
        "fecha_reintegro_lab, GETDATE(), GETDATE() "
        "FROM dbo.asignacion_vacaciones WHERE id = ?",
        (id_unico,),
    )
    filas_con_copia = database.query_one(
        "SELECT COUNT(*) FROM dbo.asignacion_vacaciones WHERE identificacion = ?",
        (cedula_unica,),
    )[0]
    check("la copia exacta quedó sembrada para la prueba", filas_con_copia == 2, str(filas_con_copia))

    respuesta = client.post(
        f"/api/asignaciones/{id_unico}/periodos/1/decision",
        headers=auth_th,
        json={"decision": "aprobada"},
    )
    check("aprobar un período sobre una fila duplicada responde 200", respuesta.status_code == 200, str(respuesta.status_code))
    filas_finales = database.query_one(
        "SELECT COUNT(*) FROM dbo.asignacion_vacaciones WHERE identificacion = ?",
        (cedula_unica,),
    )[0]
    check("la aprobación por período deja una sola fila", filas_finales == 1, str(filas_finales))

    database.execute(
        "DELETE FROM dbo.asignacion_vacaciones WHERE identificacion = ?", (cedula_unica,)
    )
    # Los avisos de esta prueba no deben desplazar a los que se revisan abajo
    # (la lista de comprobación mira sólo los últimos diez).
    database.execute(
        "DELETE FROM dbo.notificaciones WHERE msj_notificacion LIKE ?",
        ("%Empleado Sin Duplicados%",),
    )

    filas = database.query_named(
        "SELECT TOP 10 msj_notificacion, unes, usuario_id FROM dbo.notificaciones ORDER BY id DESC"
    )
    mensajes = " || ".join(str(f["msj_notificacion"]) for f in filas)
    check("se generaron notificaciones", len(filas) > 0, str(len(filas)))
    check("hay aviso de asignación de fechas", "asignó las fechas" in mensajes)
    check("hay aviso de rechazo con motivo", "rechazó" in mensajes and "Fechas superpuestas" in mensajes)
    check("hay aviso de aprobación", "aprobó" in mensajes)
    # usuario_id guarda el id de quien hizo la acción (Talento Humano), no el del
    # colaborador afectado.
    check(
        "las notificaciones guardan el id del usuario que actuó",
        all(f["usuario_id"] == th_id for f in filas[:4]),
        str([(f["usuario_id"], th_id) for f in filas[:4]]),
    )

    respuesta = client.get("/api/notificaciones", headers=auth_th)
    avisos_th = (respuesta.get_json() or {}).get("notificaciones", [])
    check("Talento Humano ve las notificaciones", respuesta.status_code == 200 and len(avisos_th) > 0, str(len(avisos_th)))
    empresa_th = database.query_one(
        "SELECT company FROM dbo.Usuarios WHERE id = ?", (th_id,)
    )[0]
    ids_empresa_th = {
        int(f["id"])
        for f in database.query_named(
            "SELECT id FROM dbo.Usuarios WHERE company = ?", (empresa_th,)
        )
    }
    check(
        "Talento Humano sólo ve avisos de su compañía",
        all(a["usuarioId"] in ids_empresa_th for a in avisos_th),
        str(sorted({a["usuarioId"] for a in avisos_th} - ids_empresa_th)[:5]),
    )

    # El admin ve las compañías 2 y 4, sin importar la empresa de su cuenta.
    respuesta = client.get("/api/notificaciones", headers=auth_admin)
    avisos_admin = (respuesta.get_json() or {}).get("notificaciones", [])
    check(
        "el admin ve la bandeja de notificaciones",
        respuesta.status_code == 200 and len(avisos_admin) > 0,
        str(len(avisos_admin)),
    )
    ids_admin = {
        int(f["id"])
        for f in database.query_named(
            "SELECT id FROM dbo.Usuarios WHERE company IN (2, 4)"
        )
    }
    check(
        "el admin sólo ve avisos de las compañías 2 y 4",
        all(a["usuarioId"] in ids_admin for a in avisos_admin),
        str(sorted({a["usuarioId"] for a in avisos_admin} - ids_admin)[:5]),
    )

    # Un cargo distinto a Talento Humano sólo ve los avisos que él mismo generó;
    # ya no recibe la bandeja de su UNES ni las acciones de otros usuarios.
    respuesta = client.get("/api/notificaciones", headers=auth_otro)
    avisos_otro = (respuesta.get_json() or {}).get("notificaciones", [])
    check("otro cargo recibe su bandeja", respuesta.status_code == 200, str(respuesta.status_code))
    check(
        "la bandeja del otro cargo sólo trae avisos propios",
        all(a["usuarioId"] == otro_id for a in avisos_otro),
        str(sorted({a["usuarioId"] for a in avisos_otro})[:5]),
    )
    check(
        "la bandeja no le muestra avisos de Talento Humano",
        all(a["usuarioId"] != th_id for a in avisos_otro),
        str([a["usuarioId"] for a in avisos_otro][:5]),
    )

    # Y en "mías" ve los avisos que él mismo generó, no los de Talento Humano.
    respuesta = client.get("/api/notificaciones/mias", headers=auth_otro)
    mios = (respuesta.get_json() or {}).get("notificaciones", [])
    check(
        "sólo aparecen los avisos propios",
        all(a["usuarioId"] == otro_id for a in mios),
        str({a["usuarioId"] for a in mios}),
    )

    respuesta = client.get("/api/notificaciones/mias", headers=auth_th)
    mios_th = (respuesta.get_json() or {}).get("notificaciones", [])
    check("Talento Humano ve sus avisos personales", len(mios_th) >= 3, str(len(mios_th)))
    check(
        "los avisos personales de Talento Humano son suyos",
        all(a["usuarioId"] == th_id for a in mios_th),
        str({a["usuarioId"] for a in mios_th}),
    )
    texto_mios = " || ".join(a["mensaje"] for a in mios_th)
    check("está el aviso de asignación", "asignó las fechas" in texto_mios)
    check("está el aviso de rechazo", "rechazó" in texto_mios)
    check("está el aviso de aprobación", "aprobó" in texto_mios)

    # ------------------------------------------------------------------
    print("\n================ INFORME POR FECHAS ================")
    from openpyxl import load_workbook

    respuesta = client.get(
        f"/api/reportes/informe-por-fechas?inicio={hoy.isoformat()}&fin={hoy.isoformat()}",
        headers=auth_th,
    )
    check(
        "el informe por fechas responde 200",
        respuesta.status_code == 200,
        f"{respuesta.status_code} {respuesta.content_type}",
    )
    check(
        "el nombre del archivo es informe_por_fechas.xlsx",
        "informe_por_fechas.xlsx" in respuesta.headers.get("Content-Disposition", ""),
        respuesta.headers.get("Content-Disposition", ""),
    )

    libro = load_workbook(io.BytesIO(respuesta.data))
    hoja = libro.active
    columnas_esperadas = [
        "identificacion", "empleado", "cargo", "desc_unes", "unes", "dias_a_corte",
        "periodo1_fecha1", "periodo1_fecha2", "periodo1_dias1",
        "periodo2_fecha1", "periodo2_fecha2", "periodo2_dias2",
        "periodo3_fecha1", "periodo3_fecha2", "periodo3_dias3",
        "total_dias_empleado", "fecha_registro", "fecha_update",
        "fecha_reintegro_lab",
        "aprobacion_rechazo_f1", "aprobacion_rechazo_f2", "aprobacion_rechazo_f3",
    ]
    encabezados = [celda.value for celda in hoja[1]]
    check(
        "el informe por fechas lleva las columnas pedidas, en orden",
        encabezados == columnas_esperadas,
        str(encabezados),
    )
    filas_reporte = list(hoja.iter_rows(min_row=2, values_only=True))
    check(
        "el rango incluye la asignación con un período en el rango",
        any(fila[0] == payload["identificacion"] for fila in filas_reporte),
        str([fila[0] for fila in filas_reporte]),
    )

    # El segundo período de la asignación está en hoy+20..hoy+37. Un rango
    # futuro debe encontrarla aunque `fecha_registro` sea hoy: el filtro son los
    # períodos de vacaciones, no la fecha en que se grabó la fila.
    respuesta_periodo = client.get(
        f"/api/reportes/informe-por-fechas?"
        f"inicio={(hoy + timedelta(days=20)).isoformat()}&fin={(hoy + timedelta(days=25)).isoformat()}",
        headers=auth_th,
    )
    hoja_periodo = load_workbook(io.BytesIO(respuesta_periodo.data)).active
    ids_periodo = {
        fila[0] for fila in hoja_periodo.iter_rows(min_row=2, values_only=True)
    }
    check(
        "el informe por fechas busca por los períodos de vacaciones",
        payload["identificacion"] in ids_periodo,
        str(ids_periodo),
    )

    respuesta_sin_periodos = client.get(
        f"/api/reportes/informe-por-fechas?"
        f"inicio={(hoy + timedelta(days=100)).isoformat()}&fin={(hoy + timedelta(days=130)).isoformat()}",
        headers=auth_th,
    )
    hoja_sin_periodos = load_workbook(io.BytesIO(respuesta_sin_periodos.data)).active
    ids_sin_periodos = {
        fila[0] for fila in hoja_sin_periodos.iter_rows(min_row=2, values_only=True)
    }
    check(
        "un rango sin períodos no incluye la asignación",
        payload["identificacion"] not in ids_sin_periodos,
        str(ids_sin_periodos),
    )

    respuesta = client.get("/api/reportes/informe-por-fechas", headers=auth_th)
    check(
        "el informe por fechas exige inicio y fin",
        respuesta.status_code == 400
        and (respuesta.get_json() or {}).get("code") == "RANGO_FECHAS_REQUERIDO",
        f"{respuesta.status_code} {(respuesta.get_json() or {}).get('code')}",
    )
    respuesta = client.get(
        f"/api/reportes/informe-por-fechas?inicio={(hoy + timedelta(days=1)).isoformat()}&fin={hoy.isoformat()}",
        headers=auth_th,
    )
    check(
        "el informe por fechas rechaza un rango invertido",
        respuesta.status_code == 400
        and (respuesta.get_json() or {}).get("code") == "RANGO_FECHAS_INVALIDO",
        f"{respuesta.status_code} {(respuesta.get_json() or {}).get('code')}",
    )

    # ------------------------------------------------------------------
    print("\n================ RESUMEN ================")
    respuesta = client.get("/api/resumen", headers=auth_th)
    datos = respuesta.get_json() or {}
    check("resumen disponible", respuesta.status_code == 200, str(respuesta.status_code))
    totales = datos.get("totales") or {}
    check("trae los totales", "usuarios" in totales and "asignaciones" in totales)
    check("cuenta todos los usuarios", totales.get("usuarios", 0) >= 2, str(totales.get("usuarios")))
    check("cuenta las asignaciones", totales.get("asignaciones", 0) >= 1, str(totales.get("asignaciones")))
    check("el consolidado por empleado viene con datos", len(datos.get("empleados") or []) >= 2)
    empleado = next((e for e in datos.get("empleados", []) if e["correo"] == otro_correo), None)
    check("el empleado aparece en el consolidado", empleado is not None)
    if empleado:
        check("sus días totales se suman", empleado["diasTotales"] >= 20, str(empleado["diasTotales"]))
        check("sus aprobadas se cuentan", empleado["aprobadas"] >= 1, str(empleado["aprobadas"]))
    check("Talento Humano ve el alcance global", datos.get("alcance") == "global", str(datos.get("alcance")))

    # El mismo endpoint para un cargo con UNES: el alcance es una regla de
    # acceso, así que el servidor acota los totales a esa unidad y no devuelve
    # el consolidado de cuentas de toda la empresa.
    respuesta = client.get("/api/resumen", headers=auth_otro)
    datos_otro = respuesta.get_json() or {}
    check("el resumen del otro cargo responde", respuesta.status_code == 200, str(respuesta.status_code))
    check(
        "el resumen viene acotado a la UNES de la sesión",
        datos_otro.get("alcance") == "unes" and datos_otro.get("unes") == UNES_PRUEBA,
        f"alcance={datos_otro.get('alcance')} unes={datos_otro.get('unes')}",
    )
    check(
        "no expone el consolidado de toda la empresa",
        datos_otro.get("empleados") == [],
        str(len(datos_otro.get("empleados") or [])),
    )

    # ------------------------------------------------------------------
    print("\n================ TABLERO POR UNES ================")
    # Un cargo distinto a Talento Humano entra con una UNES y sólo ve esa
    # plantilla: el filtro es una regla de acceso y lo aplica el servidor.
    respuesta = client.get("/api/asignaciones", headers=auth_otro)
    tablero = respuesta.get_json() or {}
    check("el tablero responde", respuesta.status_code == 200, str(respuesta.status_code))
    check("respeta la UNES de la sesión", tablero.get("unes") == UNES_PRUEBA, str(tablero.get("unes")))

    if tablero.get("origen") == "vista":
        filas_tablero = tablero.get("asignaciones") or []
        check("trae la plantilla de la UNES", len(filas_tablero) > 50, str(len(filas_tablero)))
        check(
            "todos los colaboradores son de esa UNES",
            all(str(f.get("unes", "")).endswith(UNES_PRUEBA) for f in filas_tablero),
        )
        check(
            "todos traen identificación",
            all(f.get("identificacion") for f in filas_tablero),
        )
        check(
            "los que no tienen fechas quedan pendientes y sin días asignados",
            all(
                f["estado"] == "pendiente" and float(f["diasAsignados"]) == 0
                for f in filas_tablero
                if f.get("sinAsignacion")
            ),
        )
        check(
            "días a usar = días a corte - días asignados",
            all(
                abs(float(f["diasAUsar"]) - (float(f["diasACorte"]) - float(f["diasAsignados"]))) < 0.05
                for f in filas_tablero
            ),
        )
        # El resultado del cálculo se persiste en la columna `dias_a_corte`, que
        # es de tipo DECIMAL(6,1): la base y la pantalla no pueden discrepar.
        guardado = database.query_one(
            "SELECT dias_a_corte, total_dias_empleado FROM dbo.asignacion_vacaciones WHERE id = ?",
            (asignacion_id,),
        )
        check("el resultado se guarda en la tabla", guardado is not None)
        if guardado is not None:
            en_base = float(guardado[0])
            total_en_base = float(guardado[1])
            corte_enviado = float(payload.get("diasACorte") or 0)
            check(
                "la columna dias_a_corte guarda «corte - asignados»",
                abs(en_base - (corte_enviado - total_en_base)) < 0.05,
                f"guardado={en_base}, corte={corte_enviado} − total={total_en_base}",
            )
            check(
                "el resultado guardado tiene un decimal exacto",
                abs(round(float(guardado[0]), 1) - float(guardado[0])) < 0.001,
                str(guardado[0]),
            )
            tipo_columna = database.query_one(
                "SELECT DATA_TYPE, NUMERIC_SCALE FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_NAME = 'asignacion_vacaciones' AND COLUMN_NAME = 'dias_a_corte'"
            )
            check(
                "la columna dias_a_corte es decimal (no entera)",
                tipo_columna is not None
                and str(tipo_columna[0]).lower() in ("decimal", "numeric")
                and int(tipo_columna[1]) >= 1,
                str(tuple(tipo_columna)) if tipo_columna else "no encontrada",
            )
            # Si el colaborador de la prueba está en la vista, el tablero toma el
            # corte de ahí; si no, usa el guardado. En los dos casos, el número
            # que se muestra es «corte − asignados».
            fila_tablero = next((f for f in filas_tablero if f.get("id") == asignacion_id), None)
            if fila_tablero is not None:
                check(
                    "el tablero muestra el mismo resultado que la base",
                    abs(float(fila_tablero["diasAUsar"]) - en_base) < 0.05
                    or fila_tablero.get("corteDesdeLaVista") is True,
                    f"tablero={fila_tablero['diasAUsar']} base={en_base} "
                    f"desdeVista={fila_tablero.get('corteDesdeLaVista')}",
                )
        check(
            "sin fechas programadas, días a usar es el corte (positivo)",
            all(
                float(f["diasAUsar"]) == float(f["diasACorte"]) and float(f["diasAUsar"]) >= 0
                for f in filas_tablero
                if f.get("sinAsignacion")
            ),
        )
        check(
            "los días se muestran con un decimal",
            all(round(float(f["diasAUsar"]), 1) == float(f["diasAUsar"]) for f in filas_tablero),
        )
        # La asignación de prueba se creó con UNES "UNES 999", así que **no**
        # debe aparecer en el tablero de la UNES 109: el filtro no es cosmético,
        # es lo que impide ver movimientos de otras UNES.
        ajenas = [
            f for f in filas_tablero if not str(f.get("unes", "")).strip().endswith(UNES_PRUEBA)
        ]
        check("no se cuelan asignaciones de otras UNES", ajenas == [], str(len(ajenas)))
        check(
            "la asignación de prueba (de otra UNES) queda fuera del tablero",
            all(f.get("identificacion") != payload["identificacion"] for f in filas_tablero),
        )
    else:
        print(f"  (la vista corporativa no respondió; origen={tablero.get('origen')})")
        check("sin vista, se degrada al listado local", tablero.get("origen") == "local")

    # ------------------------------------------------------------------
    print("\n================ TABLERO DE TALENTO HUMANO ================")
    # Talento Humano entra sin UNES: su tablero es la plantilla completa de la
    # empresa, no la de una unidad concreta.
    respuesta = client.get("/api/asignaciones", headers=auth_th)
    tablero_th = respuesta.get_json() or {}
    check("el tablero de Talento Humano responde", respuesta.status_code == 200, str(respuesta.status_code))
    check("Talento Humano no queda atado a una UNES", tablero_th.get("unes") == "", str(tablero_th.get("unes")))

    if tablero_th.get("origen") == "vista":
        filas_th = tablero_th.get("asignaciones") or []
        unes_th = {str(f.get("unes", "")).strip() for f in filas_th}
        check("Talento Humano ve más de una UNES", len(unes_th) > 1, str(len(unes_th)))
        check("Talento Humano ve la plantilla completa", len(filas_th) > 50, str(len(filas_th)))
        check(
            "incluye la asignación de prueba (de otra UNES)",
            any(f.get("id") == asignacion_id for f in filas_th),
            str(asignacion_id),
        )
    else:
        print(f"  (la vista corporativa no respondió; origen={tablero_th.get('origen')})")
        check("sin vista, Talento Humano se degrada al listado local", tablero_th.get("origen") == "local")

    # El admin también ve toda la plantilla, igual que Talento Humano.
    respuesta = client.get("/api/asignaciones", headers=auth_admin)
    tablero_admin = respuesta.get_json() or {}
    check("el tablero del admin responde", respuesta.status_code == 200, str(respuesta.status_code))
    check("el admin no queda atado a una UNES", tablero_admin.get("unes") == "", str(tablero_admin.get("unes")))
    if tablero_admin.get("origen") == "vista":
        unes_admin = {
            str(f.get("unes", "")).strip() for f in (tablero_admin.get("asignaciones") or [])
        }
        check("el admin ve más de una UNES", len(unes_admin) > 1, str(len(unes_admin)))
    else:
        check("sin vista, el admin se degrada al listado local", tablero_admin.get("origen") == "local")

    # ------------------------------------------------------------------
    print("\n================ ACTIVAR / DESACTIVAR ================")
    respuesta = client.get("/api/usuarios", headers=auth_admin)
    listado = (respuesta.get_json() or {}).get("usuarios", [])
    check("el listado trae el estado activo", all("activo" in u for u in listado))
    check("el usuario nuevo nace activo", next(u for u in listado if u["id"] == otro_id)["activo"] is True)

    # Desactivar al otro usuario: su sesión debe morir en el acto.
    respuesta = client.patch(
        f"/api/usuarios/{otro_id}/activo", headers=auth_admin, json={"activo": False}
    )
    check("desactivar un usuario", respuesta.status_code == 200, str(respuesta.status_code))
    check(
        "la respuesta confirma que quedó inactivo",
        ((respuesta.get_json() or {}).get("usuario") or {}).get("activo") is False,
    )

    respuesta = client.get("/api/auth/session", headers=auth_otro)
    check("la sesión del desactivado muere al instante", respuesta.status_code == 401, str(respuesta.status_code))

    respuesta = client.post(
        "/api/auth/login", json={"correo": otro_correo, "password": PASSWORD_OTRO, "unes": UNES_PRUEBA}
    )
    check("la cuenta desactivada no puede entrar", respuesta.status_code == 401, str(respuesta.status_code))
    check(
        "el mensaje no revela que la cuenta existe",
        (respuesta.get_json() or {}).get("code") == "INVALID_CREDENTIALS",
    )

    respuesta = client.patch(
        f"/api/usuarios/{otro_id}/activo", headers=auth_admin, json={"activo": True}
    )
    check("volver a activar", respuesta.status_code == 200, str(respuesta.status_code))
    respuesta = client.post(
        "/api/auth/login", json={"correo": otro_correo, "password": PASSWORD_OTRO, "unes": UNES_PRUEBA}
    )
    check("la cuenta reactivada vuelve a entrar", respuesta.status_code == 200, str(respuesta.status_code))
    token_otro = (respuesta.get_json() or {}).get("token")
    auth_otro = {"Authorization": f"Bearer {token_otro}"}

    respuesta = client.patch(
        f"/api/usuarios/{admin_id}/activo", headers=auth_admin, json={"activo": False}
    )
    check("no puede desactivarse a sí mismo", respuesta.status_code == 409, str(respuesta.status_code))
    check(
        "código NO_SE_PUEDE_DESACTIVAR_A_SI_MISMO",
        (respuesta.get_json() or {}).get("code") == "NO_SE_PUEDE_DESACTIVAR_A_SI_MISMO",
    )

    respuesta = client.patch(f"/api/usuarios/{otro_id}/activo", headers=auth_otro, json={"activo": False})
    check("otro cargo no puede cambiar el estado (403)", respuesta.status_code == 403, str(respuesta.status_code))

    # ------------------------------------------------------------------
    print("\n================ EDICIÓN DE FECHAS ================")
    check("el listado trae actEdicion", all("actEdicion" in u for u in listado))

    respuesta = client.patch(
        f"/api/usuarios/{otro_id}/edicion", headers=auth_admin, json={"actEdicion": False}
    )
    check("desactivar la edición", respuesta.status_code == 200, str(respuesta.status_code))
    check(
        "la respuesta confirma que la edición quedó en no",
        ((respuesta.get_json() or {}).get("usuario") or {}).get("actEdicion") is False,
    )

    respuesta = client.get("/api/auth/session", headers=auth_otro)
    check(
        "desactivar la edición no cierra la sesión",
        respuesta.status_code == 200,
        str(respuesta.status_code),
    )

    respuesta = client.post("/api/asignaciones", headers=auth_otro, json={})
    check(
        "sin edición no puede programar fechas (403)",
        respuesta.status_code == 403,
        str(respuesta.status_code),
    )
    check(
        "código EDICION_DESHABILITADA",
        (respuesta.get_json() or {}).get("code") == "EDICION_DESHABILITADA",
    )

    respuesta = client.patch(
        f"/api/usuarios/{otro_id}/edicion", headers=auth_admin, json={"actEdicion": True}
    )
    check("reactivar la edición", respuesta.status_code == 200, str(respuesta.status_code))
    check(
        "la respuesta confirma que la edición quedó en si",
        ((respuesta.get_json() or {}).get("usuario") or {}).get("actEdicion") is True,
    )

    respuesta = client.patch(
        f"/api/usuarios/{otro_id}/edicion", headers=auth_otro, json={"actEdicion": False}
    )
    check(
        "otro cargo no puede cambiar la edición (403)",
        respuesta.status_code == 403,
        str(respuesta.status_code),
    )

    # ------------------------------------------------------------------
    print("\n================ PROTECCIONES ================")
    respuesta = client.delete(f"/api/usuarios/{admin_id}", headers=auth_admin)
    check("no puede eliminar su propio usuario", respuesta.status_code == 409, str(respuesta.status_code))
    check("código NO_SE_PUEDE_ELIMINAR_A_SI_MISMO", (respuesta.get_json() or {}).get("code") == "NO_SE_PUEDE_ELIMINAR_A_SI_MISMO")

    respuesta = client.delete(f"/api/usuarios/{otro_id}", headers=auth_admin)
    check("eliminar un usuario", respuesta.status_code == 200, str(respuesta.status_code))
    check(
        "el usuario ya no existe",
        database.query_one("SELECT COUNT(*) FROM dbo.Usuarios WHERE id = ?", (otro_id,))[0] == 0,
    )
    respuesta = client.get("/api/usuarios", headers=auth_otro)
    check("la sesión del eliminado muere", respuesta.status_code == 401, str(respuesta.status_code))

    respuesta = client.get("/api/usuarios")
    check("sin token no se puede administrar (401)", respuesta.status_code == 401, str(respuesta.status_code))

    # Limpieza: la asignación de prueba y **los avisos que generó**. Si los avisos
    # se quedaran, cada corrida de la suite iría llenando la bandeja de
    # notificaciones con datos de prueba, que es justo lo que hay que evitar.
    avisos_antes = database.query_one("SELECT COUNT(*) FROM dbo.notificaciones")[0]
    database.execute("DELETE FROM dbo.asignacion_vacaciones WHERE id = ?", (asignacion_id,))
    database.execute(
        "DELETE FROM dbo.notificaciones WHERE msj_notificacion LIKE ? OR msj_notificacion LIKE ?",
        ("%Empleado De Prueba%", "%PRUEBA%"),
    )
    avisos_despues = database.query_one("SELECT COUNT(*) FROM dbo.notificaciones")[0]
    print(
        f"\n  (limpieza: asignación {asignacion_id} eliminada; "
        f"avisos de prueba borrados: {avisos_antes - avisos_despues})"
    )

    print(f"\nResumen: {len(PASSED)} correctas, {len(FAILED)} fallidas")
    for fallo in FAILED:
        print(f"  - {fallo}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
