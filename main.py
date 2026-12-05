from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Optional, Any, Dict
import psycopg2
import csv
import io
import json
from database import get_connection

app = FastAPI(title="API Alquiler de Autos - Proyecto Final BD")

# Modelos Pydantic (solo validan la estructura del JSON que entra por HTTP)
class SolicitudCreate(BaseModel):
    solicitud_id: int
    tiempo_alquiler: int
    precio_total: float
    estado: str = "aprobada"
    fecha_solicitud: str
    fecha_inicio: str
    fecha_fin: str
    cliente_dni: str
    placa: str
    vendedor_dni: str
    seguro_id: Optional[int] = None
    subtotal_seguro: Optional[float] = 0.0
    pago_id: Optional[int] = None
    metodo_pago: Optional[str] = "tarjeta"

class SolicitudUpdate(BaseModel):
    estado: Optional[str] = None
    precio_total: Optional[float] = None

class SolicitudNoSQLCreate(BaseModel):
    solicitud_id: int
    datos_solicitud: Dict[str, Any]

# ============================================================================
# 1. CRUD COMPLEJO (4+ TABLAS) + TRANSACCIÓN ACID (BEGIN / COMMIT / ROLLBACK)
# ============================================================================

@app.get("/api/solicitudes", tags=["1. CRUD Solicitudes"])
def listar_solicitudes():
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT s.solicitud_id, s.estado, s.tiempo_alquiler, s.precio_total,
                       s.fecha_solicitud, s.fecha_inicio, s.fecha_fin,
                       c.dni AS cliente_dni, c.nombre || ' ' || c.apellido AS cliente,
                       ca.placa, ca.marca, ca.modelo, ca.estado AS estado_carro,
                       v.nombre || ' ' || v.apellido AS vendedor
                FROM solicitud s
                INNER JOIN cliente c ON s.cliente_dni = c.dni
                INNER JOIN carro ca ON s.placa = ca.placa
                INNER JOIN vendedor v ON s.vendedor_dni = v.dni
                ORDER BY s.solicitud_id DESC;
            """)
            return cur.fetchall()
    finally:
        conn.close()

@app.post("/api/solicitudes", status_code=201, tags=["1. CRUD Solicitudes"])
def crear_solicitud_transaccion(data: SolicitudCreate):
    conn = get_connection()
    conn.autocommit = False  # Control manual de transacción ACID
    try:
        with conn.cursor() as cur:
            cur.execute("BEGIN;")

            # Tabla 1: Insertar en solicitud (dispara CHECK y PK/FK de PostgreSQL)
            cur.execute("""
                INSERT INTO solicitud (
                    solicitud_id, tiempo_alquiler, precio_total, estado,
                    fecha_solicitud, fecha_inicio, fecha_fin,
                    cliente_dni, placa, vendedor_dni
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *;
            """, (
                data.solicitud_id, data.tiempo_alquiler, data.precio_total, data.estado,
                data.fecha_solicitud, data.fecha_inicio, data.fecha_fin,
                data.cliente_dni, data.placa, data.vendedor_dni
            ))
            nueva_solicitud = cur.fetchone()

            # Tabla 2: Actualizar estado del carro a 'alquilado'
            cur.execute("UPDATE carro SET estado = 'alquilado' WHERE placa = %s;", (data.placa,))

            # Tabla 3: Insertar seguro asociado (si aplica)
            if data.seguro_id is not None:
                cur.execute("""
                    INSERT INTO solicitud_seguro (solicitud_id, seguro_id, subtotal)
                    VALUES (%s, %s, %s);
                """, (data.solicitud_id, data.seguro_id, data.subtotal_seguro))

            # Tabla 4: Registrar pago inicial (si aplica)
            if data.pago_id is not None:
                cur.execute("""
                    INSERT INTO pago (pago_id, solicitud_id, monto, metodo_pago, estado, fecha_pago)
                    VALUES (%s, %s, %s, %s, 'confirmado', %s);
                """, (data.pago_id, data.solicitud_id, data.precio_total, data.metodo_pago, data.fecha_solicitud))

            conn.commit()
            return {
                "mensaje": "Transacción COMMIT exitosa: Solicitud, Carro, Seguro y Pago registrados",
                "solicitud": nueva_solicitud
            }
    except psycopg2.Error as e:
        conn.rollback()
        raise HTTPException(
            status_code=400,
            detail={
                "mensaje": "Error de integridad en PostgreSQL (ROLLBACK ejecutado)",
                "codigo_pg": e.pgcode,
                "constraint": e.diag.constraint_name,
                "error_sql": e.pgerror
            }
        )
    finally:
        conn.close()

@app.put("/api/solicitudes/{solicitud_id}", tags=["1. CRUD Solicitudes"])
def editar_solicitud(solicitud_id: int, data: SolicitudUpdate):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE solicitud
                SET estado = COALESCE(%s, estado),
                    precio_total = COALESCE(%s, precio_total)
                WHERE solicitud_id = %s
                RETURNING *;
            """, (data.estado, data.precio_total, solicitud_id))
            actualizada = cur.fetchone()
            conn.commit()
            if not actualizada:
                raise HTTPException(status_code=404, detail="Solicitud no encontrada")
            return {"mensaje": "Solicitud actualizada", "solicitud": actualizada}
    except psycopg2.Error as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail={"constraint": e.diag.constraint_name, "error": e.pgerror})
    finally:
        conn.close()

@app.delete("/api/solicitudes/{solicitud_id}", tags=["1. CRUD Solicitudes"])
def eliminar_solicitud(solicitud_id: int):
    conn = get_connection()
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            cur.execute("BEGIN;")
            cur.execute("SELECT placa FROM solicitud WHERE solicitud_id = %s;", (solicitud_id,))
            fila = cur.fetchone()
            if not fila:
                conn.rollback()
                raise HTTPException(status_code=404, detail="Solicitud no encontrada")

            placa = fila["placa"]
            cur.execute("DELETE FROM pago WHERE solicitud_id = %s;", (solicitud_id,))
            cur.execute("DELETE FROM solicitud WHERE solicitud_id = %s;", (solicitud_id,))
            cur.execute("UPDATE carro SET estado = 'disponible' WHERE placa = %s;", (placa,))

            conn.commit()
            return {"mensaje": f"Solicitud {solicitud_id} eliminada y carro {placa} liberado"}
    except psycopg2.Error as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=e.pgerror)
    finally:
        conn.close()

# ============================================================================
# 2. REPORTE CON JOIN (4 TABLAS), GROUP BY, HAVING Y EXPORTACIÓN A CSV
# ============================================================================

@app.get("/api/reportes/ingresos-sucursal", tags=["2. Reportes CSV"])
def reporte_ingresos_csv(minimo: float = Query(100.0, description="Ingreso mínimo acumulado para HAVING")):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT su.nombre AS sucursal,
                       cat.nombre AS categoria_vehiculo,
                       COUNT(s.solicitud_id) AS total_alquileres,
                       SUM(s.precio_total) AS ingresos_totales,
                       ROUND(AVG(s.tiempo_alquiler), 2) AS promedio_dias
                FROM solicitud s
                INNER JOIN carro ca ON s.placa = ca.placa
                INNER JOIN categoria cat ON ca.categoria_id = cat.categoria_id
                INNER JOIN sucursal su ON ca.sucursal_id = su.sucursal_id
                GROUP BY su.nombre, cat.nombre
                HAVING SUM(s.precio_total) >= %s
                ORDER BY ingresos_totales DESC;
            """, (minimo,))
            filas = cur.fetchall()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Sucursal", "Categoria_Vehiculo", "Total_Alquileres", "Ingresos_Totales", "Promedio_Dias"])
        for f in filas:
            writer.writerow([f["sucursal"], f["categoria_vehiculo"], f["total_alquileres"], f["ingresos_totales"], f["promedio_dias"]])

        output.seek(0)
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=reporte_ingresos_sucursal.csv"}
        )
    finally:
        conn.close()

# ============================================================================
# 3. MÓDULO HÍBRIDO NoSQL (JSONB en solicitud_doc)
# ============================================================================

@app.get("/api/nosql/solicitudes", tags=["3. Módulo Híbrido JSONB"])
def consultar_solicitudes_nosql(
    categoria: Optional[str] = None,
    sucursal: Optional[str] = None
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            query = """
                SELECT solicitud_id,
                       datos_solicitud ->> 'codigo_solicitud' AS codigo_solicitud,
                       datos_solicitud ->> 'estado' AS estado,
                       datos_solicitud -> 'cliente' ->> 'nombre' AS cliente,
                       datos_solicitud -> 'carro' ->> 'placa' AS placa,
                       datos_solicitud -> 'carro' -> 'categoria' ->> 'nombre' AS categoria,
                       datos_solicitud -> 'carro' -> 'sucursal' ->> 'nombre' AS sucursal,
                       datos_solicitud -> 'seguros' AS seguros_json,
                       datos_solicitud -> 'pagos' AS pagos_json
                FROM solicitud_doc
            """
            params = []
            if categoria and sucursal:
                query += """
                    WHERE datos_solicitud -> 'carro' -> 'categoria' ->> 'nombre' = %s
                      AND datos_solicitud -> 'carro' -> 'sucursal' ->> 'nombre' = %s
                """
                params.extend([categoria, sucursal])
            cur.execute(query, params)
            return cur.fetchall()
    finally:
        conn.close()

@app.post("/api/nosql/solicitudes", status_code=201, tags=["3. Módulo Híbrido JSONB"])
def insertar_solicitud_nosql(data: SolicitudNoSQLCreate):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO solicitud_doc (solicitud_id, datos_solicitud)
                VALUES (%s, %s::jsonb)
                RETURNING *;
            """, (data.solicitud_id, json.dumps(data.datos_solicitud)))
            res = cur.fetchone()
            conn.commit()
            return res
    except psycopg2.Error as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=e.pgerror)
    finally:
        conn.close()