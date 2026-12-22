"""Colas durables de SitBot. No altera tablas anteriores."""

from alembic import op

revision = "20261222_0014"
down_revision = "20260903_0013"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE sitbot_registro (
        chat bigint PRIMARY KEY, vence timestamptz NOT NULL);
    CREATE TABLE sitbot_entrada (
        update_id bigint PRIMARY KEY, actor bigint NOT NULL, datos jsonb,
        recibido timestamptz NOT NULL DEFAULT clock_timestamp(),
        estado text NOT NULL DEFAULT 'pendiente', error text,
        terminado timestamptz);
    CREATE INDEX sitbot_entrada_orden ON sitbot_entrada(actor,update_id)
        WHERE estado='pendiente';
    CREATE INDEX sitbot_entrada_turno ON sitbot_entrada(update_id)
        WHERE estado='pendiente';
    CREATE TABLE sitbot_salida (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        chat bigint NOT NULL, clase text NOT NULL, datos jsonb,
        barrido bigint REFERENCES telegram_barridos(id), contacto bigint,
        actor bigint, interaccion bigint, update_id bigint,
        estado text NOT NULL DEFAULT 'pendiente',
        intentos integer NOT NULL DEFAULT 0, error text,
        disponible timestamptz NOT NULL DEFAULT now(),
        creado timestamptz NOT NULL DEFAULT clock_timestamp(),
        fin timestamptz, UNIQUE (barrido,contacto));
    CREATE INDEX sitbot_siguiente ON sitbot_salida (disponible,id)
        WHERE estado='pendiente' AND barrido IS NULL;
    CREATE INDEX sitbot_masivo ON sitbot_salida (clase,disponible,id)
        WHERE estado='pendiente' AND barrido IS NOT NULL;
    CREATE INDEX sitbot_respuesta ON sitbot_salida (actor)
        WHERE estado='enviando' AND clase IN ('encuesta','alternativa');
    CREATE INDEX sitbot_metricas ON sitbot_salida (update_id) WHERE update_id IS NOT NULL;
    CREATE INDEX sitbot_chat ON sitbot_salida(chat,id)
        WHERE estado IN ('pendiente','enviando') AND barrido IS NULL;
    CREATE INDEX sitbot_activo ON sitbot_salida(barrido)
        WHERE estado IN ('pendiente','enviando') AND barrido IS NOT NULL;
    CREATE TABLE sitbot_geo (
        tipo text NOT NULL, registro bigint NOT NULL, interaccion bigint NOT NULL,
        intentos integer DEFAULT 0, disponible timestamptz DEFAULT now(),
        PRIMARY KEY(tipo,registro));
    CREATE TABLE sitbot_limite (id int PRIMARY KEY, hasta timestamptz NOT NULL);
    INSERT INTO sitbot_limite VALUES(1,now());
    """)


def downgrade():
    op.execute("""
    DO $$ BEGIN
      IF EXISTS (SELECT FROM sitbot_salida WHERE estado <> 'enviado')
      OR EXISTS (SELECT FROM sitbot_entrada WHERE estado <> 'listo')
      OR EXISTS (SELECT FROM sitbot_geo)
      OR EXISTS (SELECT FROM sitbot_registro WHERE vence>now())
      THEN RAISE EXCEPTION 'Hay trabajo sin resolver en SitBot'; END IF;
    END $$;
    DROP TABLE sitbot_geo,sitbot_salida,sitbot_entrada,sitbot_registro,sitbot_limite;
    """)
