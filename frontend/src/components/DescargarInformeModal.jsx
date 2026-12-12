/**
 * Modal para descargar los informes de vacaciones (Excel).
 *
 * El modal reúne tres reportes independientes, cada uno con su propio botón:
 *
 *  1. **Informe general**: todas las asignaciones del alcance del usuario.
 *  2. **Informe por UNES y área**: el mismo informe acotado por los filtros.
 *  3. **Informe por rango de fechas**: volcado de la base para las
 *     asignaciones con al menos un período de vacaciones dentro de una fecha
 *     inicial y una final.
 *
 * Lo abre Talento Humano y el admin, que son quienes reciben la lista de áreas.
 * La descarga la ejecuta quien abre el modal (`onConfirmar`); este componente no
 * conoce la API.
 */

import { useId, useState } from 'react'
import Button from 'react-bootstrap/Button'
import Form from 'react-bootstrap/Form'
import Modal from 'react-bootstrap/Modal'
import Icon from './Icon'

export default function DescargarInformeModal({
  show,
  opcionesUnes = [],
  opcionesArea = [],
  unesInicial = '',
  areaInicial = '',
  descargando = false,
  onHide,
  onConfirmar,
}) {
  const baseId = useId()

  const [unes, setUnes] = useState(() => unesInicial || '')
  const [area, setArea] = useState(() => areaInicial || '')
  const [inicio, setInicio] = useState('')
  const [fin, setFin] = useState('')
  const [errorRango, setErrorRango] = useState(null)

  async function descargarGeneral() {
    await onConfirmar({ reporte: 'general' })
  }

  async function descargarFiltrado() {
    await onConfirmar({
      reporte: 'filtrado',
      unes: unes || '',
      area: area || '',
    })
  }

  async function descargarPorFechas() {
    if (!inicio || !fin) {
      setErrorRango('Indica la fecha inicial y la fecha final.')
      return
    }
    if (fin < inicio) {
      setErrorRango('La fecha final no puede ser anterior a la inicial.')
      return
    }
    setErrorRango(null)
    await onConfirmar({ reporte: 'fechas', inicio, fin })
  }

  function botonDescarga(etiqueta, onClick) {
    return (
      <Button
        variant="primary"
        onClick={onClick}
        disabled={descargando}
        aria-busy={descargando || undefined}
      >
        {descargando ? (
          <>
            <span className="btn__spinner" aria-hidden="true" />
            Generando…
          </>
        ) : (
          <>
            <Icon name="descargar" size={18} />
            {etiqueta}
          </>
        )}
      </Button>
    )
  }

  return (
    <Modal
      show={show}
      onHide={onHide}
      centered
      backdrop="static"
      keyboard
      size="xl"
      dialogClassName="descargas-informe-modal"
    >
      <Modal.Header closeButton>
        <Modal.Title>
          Descargar informes de vacaciones
          <small>Tres reportes en Excel</small>
        </Modal.Title>
      </Modal.Header>

      <Modal.Body>
        <div className="descargas-informe">
          <section
            className="descarga-seccion"
            aria-labelledby={`${baseId}-general-titulo`}
          >
            <h3 className="descarga-seccion__titulo" id={`${baseId}-general-titulo`}>
              Informe general
            </h3>
            <p className="descarga-seccion__texto">
              Incluye todas las vacaciones registradas dentro del alcance de tu usuario,
              sin filtros de UNES, área ni fechas.
            </p>
            <div className="descarga-seccion__acciones">
              {botonDescarga('Descargar informe general', descargarGeneral)}
            </div>
          </section>

          <section
            className="descarga-seccion"
            aria-labelledby={`${baseId}-filtrado-titulo`}
          >
            <h3 className="descarga-seccion__titulo" id={`${baseId}-filtrado-titulo`}>
              Informe por UNES y área
            </h3>
            <p className="descarga-seccion__texto">
              Acota el informe a una UNES y/o a un área. Si dejas «Todas», se incluyen
              todos los registros del alcance.
            </p>

            <div className="d-flex flex-column gap-3">
              <Form.Group controlId={`${baseId}-unes`}>
                <Form.Label>UNES</Form.Label>
                <Form.Select
                  value={unes}
                  onChange={(event) => setUnes(event.target.value)}
                  disabled={descargando}
                >
                  <option value="">Todas las UNES</option>
                  {opcionesUnes.map((opcion) => (
                    <option key={opcion.value} value={opcion.value}>
                      {opcion.label}
                    </option>
                  ))}
                </Form.Select>
                <Form.Text>
                  {opcionesUnes.length === 0
                    ? 'La tabla todavía no tiene colaboradores con UNES.'
                    : 'Sólo se incluyen las asignaciones de la UNES seleccionada.'}
                </Form.Text>
              </Form.Group>

              <Form.Group controlId={`${baseId}-area`}>
                <Form.Label>Área</Form.Label>
                <Form.Select
                  value={area}
                  onChange={(event) => setArea(event.target.value)}
                  disabled={descargando}
                >
                  <option value="">Todas las áreas</option>
                  {opcionesArea.map((opcion) => (
                    <option key={opcion} value={opcion}>
                      {opcion}
                    </option>
                  ))}
                </Form.Select>
                <Form.Text>
                  {opcionesArea.length === 0
                    ? 'No hay áreas disponibles.'
                    : 'Sólo se incluyen los colaboradores del área seleccionada.'}
                </Form.Text>
              </Form.Group>
            </div>

            <div className="descarga-seccion__acciones">
              {botonDescarga('Descargar informe filtrado', descargarFiltrado)}
            </div>
          </section>

          <section
            className="descarga-seccion"
            aria-labelledby={`${baseId}-fechas-titulo`}
          >
            <h3 className="descarga-seccion__titulo" id={`${baseId}-fechas-titulo`}>
              Informe por rango de fechas
            </h3>
            <p className="descarga-seccion__texto">
              Vuelca las columnas de la base —incluidos períodos, totales, fechas de
              auditoría y decisiones por período— para las asignaciones que tengan al
              menos un período de vacaciones dentro del rango, dentro del alcance de tu
              usuario.
            </p>

            <div className="d-flex flex-column gap-3">
              <Form.Group controlId={`${baseId}-inicio`}>
                <Form.Label>Fecha inicial</Form.Label>
                <Form.Control
                  type="date"
                  value={inicio}
                  max={fin || undefined}
                  onChange={(event) => {
                    setInicio(event.target.value)
                    if (errorRango) setErrorRango(null)
                  }}
                  disabled={descargando}
                  isInvalid={Boolean(errorRango)}
                />
              </Form.Group>

              <Form.Group controlId={`${baseId}-fin`}>
                <Form.Label>Fecha final</Form.Label>
                <Form.Control
                  type="date"
                  value={fin}
                  min={inicio || undefined}
                  onChange={(event) => {
                    setFin(event.target.value)
                    if (errorRango) setErrorRango(null)
                  }}
                  disabled={descargando}
                  isInvalid={Boolean(errorRango)}
                />
              </Form.Group>

              {errorRango ? (
                <p className="invalid-feedback d-flex" role="alert">
                  <Icon name="error" size={16} />
                  <span>{errorRango}</span>
                </p>
              ) : (
                <Form.Text>
                  Se incluyen las asignaciones con al menos un período de vacaciones
                  que se cruce con el rango, inclusive.
                </Form.Text>
              )}
            </div>

            <div className="descarga-seccion__acciones">
              {botonDescarga('Descargar informe por fechas', descargarPorFechas)}
            </div>
          </section>
        </div>
      </Modal.Body>

      <Modal.Footer>
        <Button variant="outline-secondary" onClick={onHide} disabled={descargando}>
          Cerrar
        </Button>
      </Modal.Footer>
    </Modal>
  )
}
