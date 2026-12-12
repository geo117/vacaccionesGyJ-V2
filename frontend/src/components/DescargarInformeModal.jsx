/**
 * Modal para descargar el informe de vacaciones (Excel).
 *
 * El informe sale de las asignaciones registradas —la estructura de
 * `dbo.asignacion_vacaciones` sin los campos internos— y se puede acotar por
 * **UNES** y por **área**. Los dos filtros son opcionales: la primera opción de
 * cada desplegable («Todas») deja el informe completo.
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

  async function handleConfirmar() {
    await onConfirmar({ unes: unes || '', area: area || '' })
  }

  return (
    <Modal show={show} onHide={onHide} centered backdrop="static" keyboard>
      <Modal.Header closeButton>
        <Modal.Title>
          Descargar informe de vacaciones
          <small>Vacaciones registradas en Excel</small>
        </Modal.Title>
      </Modal.Header>

      <Modal.Body>
        <p>
          Se genera un informe en Excel con las vacaciones registradas. Puedes acotarlo
          por UNES y por área; si dejas «Todas», el informe incluye todos los registros
          del alcance de tu usuario.
        </p>

        <Form.Group controlId={`${baseId}-unes`} style={{ marginTop: 'var(--space-5)' }}>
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
              ? 'La tabla todavía no tiene colaboradores con UNES. El informe incluirá todos los registros.'
              : 'Sólo se incluyen las asignaciones de la UNES seleccionada.'}
          </Form.Text>
        </Form.Group>

        <Form.Group controlId={`${baseId}-area`} style={{ marginTop: 'var(--space-5)' }}>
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
              ? 'No hay áreas disponibles; el informe incluye todas.'
              : 'Sólo se incluyen los colaboradores del área seleccionada.'}
          </Form.Text>
        </Form.Group>
      </Modal.Body>

      <Modal.Footer>
        <Button variant="outline-secondary" onClick={onHide} disabled={descargando}>
          Cancelar
        </Button>
        <Button
          variant="primary"
          onClick={handleConfirmar}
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
              Descargar informe
            </>
          )}
        </Button>
      </Modal.Footer>
    </Modal>
  )
}
