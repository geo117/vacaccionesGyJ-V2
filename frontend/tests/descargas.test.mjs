/**
 * Comprobación del nombre de archivo que propone el servidor al descargar.
 *
 * Se verifica sobre la función pura y no montando nada: `node --test` sin jsdom,
 * y lo que importa aquí —que el nombre con tildes de `filename*` no se pierda—
 * no necesita DOM.
 */

import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'

import { nombreDeArchivoDesdeCabecera } from '../src/utils/descargas.js'

test('lee el nombre del `filename*` con codificación UTF-8', () => {
  const cabecera = "attachment; filename=\"2-109_vacaciones.pdf\"; filename*=UTF-8''2-109_vacaciones.pdf"
  assert.equal(nombreDeArchivoDesdeCabecera(cabecera), '2-109_vacaciones.pdf')
})

test('decodifica tildes y la ñ del `filename*`', () => {
  const cabecera = "attachment; filename*=UTF-8''plano%20de%20a%C3%B1o.xlsx"
  assert.equal(nombreDeArchivoDesdeCabecera(cabecera), 'plano de año.xlsx')
})

test('cae al `filename` simple cuando no hay `filename*`', () => {
  assert.equal(
    nombreDeArchivoDesdeCabecera('attachment; filename="plano_vacaciones_general.xlsx"'),
    'plano_vacaciones_general.xlsx',
  )
})

test('acepta un `filename` sin comillas', () => {
  assert.equal(
    nombreDeArchivoDesdeCabecera('attachment; filename=2-109_vacaciones.pdf'),
    '2-109_vacaciones.pdf',
  )
})

test('devuelve null cuando la cabecera no trae nombre', () => {
  assert.equal(nombreDeArchivoDesdeCabecera('attachment'), null)
  assert.equal(nombreDeArchivoDesdeCabecera(''), null)
  assert.equal(nombreDeArchivoDesdeCabecera(undefined), null)
})

const MODAL_INFORME = new URL('../src/components/DescargarInformeModal.jsx', import.meta.url)
const API = new URL('../src/services/api.js', import.meta.url)
const ASIGNACIONES = new URL('../src/pages/AsignacionesPage.jsx', import.meta.url)
const ESTILOS_MODAL = new URL('../src/styles/modal.css', import.meta.url)

test('las tres secciones se muestran en tres columnas', async () => {
  const estilos = await readFile(ESTILOS_MODAL, 'utf8')

  assert.ok(
    estilos.includes('grid-template-columns: repeat(3, minmax(0, 1fr))'),
    'el contenedor de las tres secciones debe usar tres columnas',
  )
  assert.ok(
    estilos.includes('.descarga-seccion__acciones'),
    'falta el contenedor del botón de cada sección',
  )
})

test('el modal tiene tres secciones, cada una con su botón de descarga', async () => {
  const fuente = await readFile(MODAL_INFORME, 'utf8')

  assert.ok(fuente.includes('Informe general'), 'falta la sección general')
  assert.ok(fuente.includes('Informe por UNES y área'), 'falta la sección por UNES y área')
  assert.ok(fuente.includes('Informe por rango de fechas'), 'falta la sección por fechas')
  assert.ok(fuente.includes('Descargar informe general'), 'falta el botón del informe general')
  assert.ok(fuente.includes('Descargar informe filtrado'), 'falta el botón del informe filtrado')
  assert.ok(
    fuente.includes('Descargar informe por fechas'),
    'falta el botón del informe por fechas',
  )
  assert.ok(fuente.includes('type="date"'), 'faltan los campos de fecha')
  assert.ok(fuente.includes('Fecha inicial'), 'falta la fecha inicial')
  assert.ok(fuente.includes('Fecha final'), 'falta la fecha final')
  assert.ok(
    fuente.includes('al menos un período de vacaciones'),
    'el filtro debe explicar que usa los períodos de vacaciones',
  )
  assert.ok(
    fuente.includes('La fecha final no puede ser anterior a la inicial'),
    'el modal debe validar un rango invertido',
  )
})

test('el informe por fechas llama al endpoint y usa el nombre propio', async () => {
  const api = await readFile(API, 'utf8')
  const pagina = await readFile(ASIGNACIONES, 'utf8')

  assert.ok(api.includes('/api/reportes/informe-por-fechas'), 'falta el endpoint por fechas')
  assert.ok(api.includes('informePorFechas'), 'falta el método de la API')
  assert.ok(api.includes("parametros.set('inicio'"), 'la fecha inicial debe viajar en la consulta')
  assert.ok(api.includes("parametros.set('fin'"), 'la fecha final debe viajar en la consulta')
  assert.ok(pagina.includes("'informe-fechas'"), 'la página debe distinguir el informe por fechas')
  assert.ok(
    pagina.includes('informe_por_fechas.xlsx'),
    'el nombre de archivo debe ser informe_por_fechas.xlsx',
  )
})
