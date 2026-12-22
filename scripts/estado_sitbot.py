"""Datos agregados. Ejecutar con python -m scripts.estado_sitbot desde la raíz."""

from sqlalchemy import text

from app.database import engine


def mostrar(db, consulta):
    result = db.execute(text(consulta))
    print(*result.keys(), sep=" | ")
    for row in result:
        print(*row, sep=" | ")


def main():
    with engine.begin() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        db.execute(text("SET LOCAL statement_timeout='10s'"))
        mostrar(
            db,
            """SELECT count(*) AS elegibles_actuales FROM telegram_contactos
           WHERE activo AND telefono IS NOT NULL AND chat_id<>0 AND telegram_user_id<>0""",
        )
        mostrar(
            db,
            """WITH b AS (SELECT id,codigo,fecha_barrido FROM telegram_barridos ORDER BY id DESC LIMIT 6)
            SELECT b.id,b.codigo,b.fecha_barrido AT TIME ZONE 'America/Guayaquil' AS inicio,
                   count(DISTINCT i.contacto_id) AS vinculados,
                   count(DISTINCT i.contacto_id) FILTER (WHERE i.estado='COMPLETADA') AS completados
            FROM b LEFT JOIN telegram_interacciones i ON i.tipo_interaccion='BARRIDO_GAD'
            AND i.parametros->>'barrido_id'=b.id::text
            GROUP BY b.id,b.codigo,b.fecha_barrido ORDER BY b.id DESC""",
        )
        if not db.scalar(text("SELECT to_regclass('sitbot_entrada')")):
            return
        mostrar(
            db,
            """SELECT estado, count(*) AS entradas FROM sitbot_entrada GROUP BY estado""",
        )
        mostrar(
            db,
            """SELECT barrido,clase,estado,error,count(*) AS salidas
            FROM sitbot_salida WHERE barrido=(SELECT max(barrido) FROM sitbot_salida)
            OR (barrido IS NULL AND creado>now()-interval '1 hour')
            GROUP BY barrido,clase,estado,error ORDER BY barrido,clase,estado""",
        )
        mostrar(
            db,
            """SELECT count(*) AS muestras,percentile_cont(ARRAY[.50,.95,.99])
            WITHIN GROUP (ORDER BY extract(epoch FROM s.fin-e.recibido)) AS segundos_p50_p95_p99
            FROM sitbot_salida s JOIN sitbot_entrada e USING(update_id)
            WHERE s.estado='enviado' AND e.recibido>now()-interval '15 minutes'""",
        )
        mostrar(
            db,
            """SELECT count(*) AS geo_total,count(*) FILTER(WHERE intentos>=5) AS geo_revision
            FROM sitbot_geo""",
        )


if __name__ == "__main__":
    main()
