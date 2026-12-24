"""Usar exclusivamente una base desechable. Ninguna conexión a Telegram."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app import cola, telegram
from app import worker as w
from app.config import get_settings
from app.database import SessionLocal, engine
from app.models import TelegramContacto, TipoMonitoreoAlerta
from app.routes import flujos as f

pytestmark = pytest.mark.skipif(
    os.getenv("SITBOT_TEST_DB") != "1", reason="requiere PostgreSQL de prueba vacío"
)


class Fake:
    def __init__(self, err=None):
        self.calls = []
        self.err = err

    def send_message(self, chat_id, **kwargs):
        self.calls.append((chat_id, kwargs))
        if self.err:
            raise self.err
        return {"ok": True}

    def send_poll(self, chat_id, **kwargs):
        self.calls.append((chat_id, kwargs))
        if self.err:
            raise self.err
        return {"ok": True, "result": {"poll": {"id": str(chat_id)}}}

    def answer_callback_query(self, callback_query_id):
        self.calls.append(callback_query_id)


def sql(q, **kw):
    with engine.begin() as db:
        res = db.execute(text(q), kw)
        return res.scalar() if res.returns_rows else None


def seed(n):
    with engine.begin() as db:
        db.execute(
            text("""INSERT INTO telegram_contactos(telegram_user_id,chat_id,telefono,activo)
          SELECT i,i,'+5939'||lpad(i::text,8,'0'),true FROM generate_series(1,:n) i"""),
            dict(n=n),
        )
        db.execute(
            text("INSERT INTO tipo_monitoreo_alertas(descripcion) VALUES ('Lluvias')")
        )
        db.execute(
            text(
                "INSERT INTO tipo_monitoreo_flujo(codigo,descripcion) VALUES ('AMBOS','Ambos')"
            )
        )
        db.execute(
            text("""INSERT INTO monitoreo_opciones(tipo_monitoreo_alerta_id,tipo_monitoreo_flujo_id,nombre,orden)
        SELECT a.id,b.id,'Nivel '||i,i FROM tipo_monitoreo_alertas a,tipo_monitoreo_flujo b,generate_series(1,3) i""")
        )
        return db.scalar(text("SELECT id FROM tipo_monitoreo_alertas"))


@pytest.fixture()
def tipo(monkeypatch):
    monkeypatch.setattr(get_settings(), "barridos_async", True)
    monkeypatch.setattr(get_settings(), "telegram_admin_user_ids", "[1]")
    # La suite utiliza esquemas nuevos sin datos institucionales.
    assert engine.url.host in (
        "127.0.0.1",
        "localhost",
    ) and engine.url.database.startswith("sitbot_test")
    assert sql("SELECT count(*) FROM telegram_contactos") == 0
    yield seed(2)
    sql("""TRUNCATE sitbot_salida,sitbot_entrada,sitbot_registro,sitbot_geo,telegram_interacciones,
        telegram_contactos,telegram_barridos,telegram_barrido_respuestas,telegram_eventos,
        tipo_monitoreo_alertas,tipo_monitoreo_flujo,monitoreo_opciones,monitoreo_recomendaciones RESTART IDENTITY""")
    sql("UPDATE sitbot_limite SET hasta=now()")


def ingresar(uid, actor, txt):
    with SessionLocal() as db:
        return cola.recibir(
            db,
            dict(
                update_id=uid,
                message={"chat": {"id": actor}, "from": {"id": actor}, "text": txt},
            ),
        )


def lanzar(tipo, uno=False):
    with SessionLocal() as db:
        cs = [db.get(TelegramContacto, 1)] if uno else None
        return cola.lanzar(
            db, db.get(TipoMonitoreoAlerta, tipo), "B", "barrido", date.today(), cs
        )


def test_callback(tipo):
    fake = Fake()
    u = dict(
        update_id=7,
        callback_query={
            "id": "abc",
            "from": {"id": 1},
            "message": {"chat": {"id": 1}},
            "data": f"SCRIPT_ALERTA:{tipo}",
        },
    )
    with SessionLocal() as db:
        assert f.recibir_webhook_telegram(u, db, fake).estado == "ENCOLADO"
        assert f.recibir_webhook_telegram(u, db, fake).estado == "DUPLICADO"
    assert fake.calls == ["abc"]
    assert f._es_administrador(1)
    assert cola.procesar(engine)
    assert sql("select count(*) from sitbot_entrada where estado='revision'") == 0
    assert sql("select count(*) from sitbot_salida where barrido is not null") == 2
    with pytest.raises(HTTPException):
        lanzar(tipo)
    item = w.reservar()
    assert "Contactos en cola: 2" in item[1][1]["text"]
    w.enviar(fake, item)
    ingresar(8, 1, "/progreso")
    assert cola.procesar(engine)
    assert sql("select count(*) from sitbot_entrada where estado='revision'") == 0
    assert "pendiente: 2" in w.reservar()[1][1]["text"]


def test_reinicio(tipo):
    lanzar(tipo)
    assert w.reservar()
    with engine.begin() as db:
        w.recuperar(db)
    assert sql("select count(*) from sitbot_salida where estado='incierto'") == 1
    w.enviar(
        Fake(telegram.TelegramDeliveryError("timeout", uncertain=True)), w.reservar()
    )
    assert w.reservar() is None
    assert sql("select count(*) from sitbot_salida where estado='incierto'") == 2


def test_retry_encuesta(tipo):
    total, b, registros = lanzar(tipo, True)
    assert total == len(registros) == 1
    fake = Fake()
    w.enviar(fake, w.reservar())
    sql("update sitbot_salida set disponible=now()")
    w.enviar(Fake(telegram.TelegramDeliveryError("429", 429, 60)), w.reservar())
    assert not w.reservar()
    assert sql("select hasta>now()+interval '55 seconds' from sitbot_limite")
    sql("update sitbot_limite set hasta=now()")
    sql("update sitbot_salida set disponible=now()")
    w.enviar(fake, w.reservar())
    assert len(fake.calls) == 2 and "options" in fake.calls[1][1]
    assert sql("select estado from sitbot_salida") == "enviado"
    assert sql("select tipo_interaccion from telegram_interacciones") == "BARRIDO_GAD"
    for uid, poll in [(10, "antigua"), (11, "1")]:
        with SessionLocal() as db:
            cola.recibir(
                db,
                dict(
                    update_id=uid,
                    poll_answer={"user": {"id": 1}, "poll_id": poll, "option_ids": [0]},
                ),
            )
        cola.procesar(engine)
    assert sql("select count(*) from sitbot_salida where barrido is null") == 1
    assert (
        sql("select parametros->>'paso' from telegram_interacciones")
        == f.PASO_BARRIDO_UBICACION
    )


def test_registro_compartido(tipo):
    sql("update telegram_contactos set telegram_user_id=null,chat_id=null where id=2")
    ingresar(1, 1, "/registrar")
    ingresar(2, 1, "+593900000002")
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(cola.procesar, [engine, engine]))
    while cola.procesar(engine):
        pass
    assert sql("select count(*) from sitbot_entrada where estado='listo'") == 2
    assert sql("select count(*) from sitbot_registro") == 0
    assert "vinculada" in sql(
        "select datos->>'text' from sitbot_salida where update_id=2"
    )
    assert sql("select telegram_user_id from telegram_contactos where id=2") is None


def test_http(tipo, monkeypatch):
    for code in [429, 500, 403]:
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    code,
                    json={
                        "ok": False,
                        "error_code": code,
                        "parameters": {"retry_after": 8},
                    },
                )
            )
        )
        monkeypatch.setattr(telegram, "cliente", lambda: client)
        with pytest.raises(telegram.TelegramDeliveryError) as e:
            telegram.TelegramBotSender("ficticio").send_message(1, "hola")
        assert (
            e.value.code == code
            and e.value.uncertain == (code == 500)
            and e.value.retry_after == 8
        )
        client.close()


@pytest.mark.skipif(
    os.getenv("SITBOT_CARGA") != "1", reason="simulación de carga explícita"
)
def test_carga(tipo, monkeypatch):
    import time
    from threading import Event

    class Simulado(Fake):
        def send_message(self, chat_id, **kwargs):
            time.sleep(0.565)
            return super().send_message(chat_id, **kwargs)

        def send_poll(self, chat_id, **kwargs):
            time.sleep(0.565)
            return super().send_poll(chat_id, **kwargs)

    fake = Simulado()
    monkeypatch.setattr(w, "get_telegram_sender", lambda: fake)
    monkeypatch.setattr(w, "detener", Event())
    monkeypatch.setattr(w.signal, "signal", lambda *args: None)
    sql("""INSERT INTO telegram_contactos(telegram_user_id,chat_id,telefono,activo)
          SELECT i,i,'+5939'||lpad(i::text,8,'0'),true FROM generate_series(3,60000) i""")
    sql("""INSERT INTO telegram_interacciones(contacto_id,tipo_interaccion,parametros,estado)
       SELECT id,'REPORTE_EVENTO','{"flujo":"REPORTE_ALERTA","paso":"ESPERANDO_DESCRIPCION_ALERTA"}','PROCESANDO'
       FROM telegram_contactos WHERE chat_id>59900""")
    inicio = time.monotonic()
    assert lanzar(tipo)[0] == 60000
    print("Encolar 60000 (s)", round(time.monotonic() - inicio, 3))
    assert sql("SELECT count(distinct contacto) FROM sitbot_salida") == 60000
    with ThreadPoolExecutor(12) as executor:
        fut = executor.submit(w.main)
        try:
            time.sleep(2)
            pendientes = []
            for grupo in range(10):
                for i in range(10):
                    n = 59901 + 10 * grupo + i
                    pendientes.append(
                        executor.submit(ingresar, n, n, "Prueba de alerta")
                    )
                time.sleep(0.55)
            assert all(p.result() for p in pendientes)
            for _ in range(100):
                if (
                    sql(
                        "select count(*) from sitbot_salida where update_id is not null and estado='enviado'"
                    )
                    == 100
                ):
                    break
                time.sleep(0.1)
        finally:
            w.detener.set()
            fut.result(timeout=20)
    assert (
        sql(
            "select count(*) from sitbot_salida where update_id is not null and estado='enviado'"
        )
        == 100
    )
    assert sum("personas en riesgo" in k.get("text", "") for _, k in fake.calls) == 100
    assert (
        sql(
            "select count(*) from sitbot_salida where barrido is not null and estado='enviado'"
        )
        > 0
    )
    print(
        "Encuestas simuladas completas",
        sql(
            "select count(*) from sitbot_salida where barrido is not null and estado='enviado'"
        ),
    )
    print(
        "p50 p95 p99 (s)",
        sql("""SELECT percentile_cont(ARRAY[0.5,0.95,0.99]) WITHIN GROUP
        (ORDER BY extract(epoch FROM s.fin-e.recibido)) FROM sitbot_salida s JOIN sitbot_entrada e USING(update_id)"""),
    )


def test_geo_diferida(tipo, monkeypatch):
    from app.models import TelegramEvento, TelegramInteraccion

    with SessionLocal.begin() as db:
        evento = TelegramEvento(
            contacto_id=1,
            latitud=-2,
            longitud=-79,
            descripcion="simulado",
            foto_file_id="foto",
        )
        registro = TelegramInteraccion(
            contacto_id=1,
            tipo_interaccion=f.TIPO_REPORTE_EVENTO,
            estado="COMPLETADA",
            respuesta={},
        )
        db.add_all([evento, registro])
        cola.geografia(db, "evento", evento, registro)
    monkeypatch.setattr(
        f,
        "_resolver_ubicacion_administrativa",
        lambda *args: dict(provincia="Guayas", canton="Daule", parroquia="Daule"),
    )
    assert w.geo()
    assert sql("select canton from telegram_eventos") == "Daule"
    assert sql("select count(*) from sitbot_geo") == 0


def test_formulario_activo(tipo):
    sql("""INSERT INTO telegram_interacciones(contacto_id,tipo_interaccion,parametros,estado)
          VALUES(1,'REPORTE_EVENTO','{"flujo":"REPORTE_ALERTA"}','PROCESANDO')""")
    lanzar(tipo, True)
    assert not w.reservar()
    assert sql("select estado from sitbot_salida") == "omitido"
    assert (
        sql(
            "select estado from telegram_interacciones where tipo_interaccion='REPORTE_EVENTO'"
        )
        == "PROCESANDO"
    )


def test_encuesta_rechazada(tipo):
    lanzar(tipo, True)
    w.enviar(Fake(), w.reservar())
    sql("update sitbot_salida set disponible=now()")
    w.enviar(Fake(telegram.TelegramDeliveryError("400", 400)), w.reservar())
    item = w.reservar()
    assert item[0].clase == "alternativa"
    assert "1) Nivel 1" in item[1][1]["text"]
    w.enviar(Fake(), item)
    assert sql("select estado from sitbot_salida") == "enviado"


def test_error_antes_commit(tipo, monkeypatch):
    def falla(update, db, sender):
        sender.send_message(chat_id=1, text="No debe publicarse")
        db.commit()
        raise RuntimeError("error simulado")

    monkeypatch.setattr(f, "procesar_update", falla)
    ingresar(11, 1, "prueba")
    assert cola.procesar(engine)
    assert sql("SELECT count(*) FROM sitbot_salida") == 0
    assert (
        sql("SELECT estado FROM sitbot_entrada WHERE datos IS NOT NULL") == "revision"
    )


def test_piloto_solo_autor(tipo, monkeypatch):
    monkeypatch.setattr(get_settings(), "barridos_piloto", True)
    fake = Fake()
    with SessionLocal() as db:
        boton = f._teclado_menu_scripts(db)["inline_keyboard"][0][0]
        assert boton["text"].startswith("Solo para mí")
        assert boton["callback_data"] == f"SCRIPT_PILOTO:{tipo}"

        def pulsar(actor, data, privado=True):
            return f._recibir_callback_menu_principal(
                {
                    "id": "abc",
                    "from": {"id": actor},
                    "message": {
                        "chat": {"id": actor, "type": "private" if privado else "group"}
                    },
                    "data": data,
                },
                db,
                fake,
            ).estado

        assert pulsar(1, f"SCRIPT_ALERTA:{tipo}") == "BARRIDO_BLOQUEADO"
        assert pulsar(2, boton["callback_data"]) == "SCRIPT_NO_AUTORIZADO"
        assert pulsar(1, boton["callback_data"], False) == "BARRIDO_BLOQUEADO"
        with pytest.raises(HTTPException) as error:
            f.solicitar_barrido(None, db, fake)
        assert error.value.status_code == 409
        assert pulsar(1, boton["callback_data"]) == "BARRIDO_ENCOLADO"
    assert sql("select count(*) from sitbot_salida") == 1
    assert sql("select chat from sitbot_salida") == 1
    assert w.reservar()[0].chat == 1
    monkeypatch.setattr(get_settings(), "barridos_piloto", False)
    with SessionLocal() as db:
        assert pulsar(1, boton["callback_data"]) == "BARRIDO_BLOQUEADO"


def test_piloto_no_despacha_cola_masiva(tipo, monkeypatch):
    lanzar(tipo)
    monkeypatch.setattr(get_settings(), "barridos_piloto", True)
    assert w.reservar() is None
    assert sql("select count(*) from sitbot_salida where estado='pendiente'") == 2


def test_turnos_chat_y_prioridad(tipo):
    with SessionLocal.begin() as db:
        cola.Salida(db, 101).send_message(1, text="menú")
        cola.Salida(db, 102).send_poll(1, question="primera", options=["a", "b"])
        cola.Salida(db, 103).send_poll(2, question="segunda", options=["a", "b"])
    sql("update sitbot_salida set actor=chat where clase='send_poll'")
    assert w.reservar()[0].update_id == 103
    menu = w.reservar()
    assert menu[0].update_id == 101
    assert w.reservar() is None
    w.enviar(Fake(), menu)
    assert w.reservar()[0].update_id == 102


def test_menu_consecutivo(tipo):
    for uid in (1, 2):
        ingresar(uid, 1, "/start")
        assert cola.procesar(engine)
    assert sql("SELECT count(*) FROM sitbot_salida") == 1
    assert sql("SELECT count(*) FROM sitbot_entrada WHERE estado='listo'") == 2
    w.enviar(Fake(), w.reservar())
    ingresar(3, 1, "/start")
    cola.procesar(engine)
    assert sql("SELECT count(*) FROM sitbot_salida") == 2


def test_turno_fifo(tipo):
    with SessionLocal.begin() as db:
        cola.Salida(db, 100).send_message(1, text="menú")
        cola.Salida(db, 101).send_poll(2, question="urgente", options=["a", "b"])
    sql("update sitbot_salida set actor=chat where clase='send_poll'")
    assert w.reservar(preferir_preguntas=False)[0].update_id == 100


@pytest.mark.skipif(
    os.getenv("SITBOT_CARGA") != "1", reason="simulación con cola previa"
)
def test_cola_previa(tipo, monkeypatch):
    import time
    from threading import Event

    class Red(Fake):
        def send_message(self, chat_id, **kwargs):
            time.sleep(0.565)
            return super().send_message(chat_id, **kwargs)

        def send_poll(self, chat_id, **kwargs):
            time.sleep(0.565)
            return super().send_poll(chat_id, **kwargs)

    fake = Red()
    monkeypatch.setattr(w, "get_telegram_sender", lambda: fake)
    monkeypatch.setattr(w, "detener", Event())
    monkeypatch.setattr(w.signal, "signal", lambda *args: None)
    sql("""INSERT INTO sitbot_salida(chat,clase,datos)
        SELECT i,'send_message','{"text":"Menú de prueba"}' FROM generate_series(5000,5465) i""")
    sql("""INSERT INTO sitbot_salida(chat,clase,datos)
        SELECT i,'send_poll','{"question":"Encuesta","options":["1","2"]}' FROM generate_series(6000,6070) i""")
    sql("""INSERT INTO telegram_contactos(telegram_user_id,chat_id,telefono,activo)
          SELECT i,i,'+5939'||lpad(i::text,8,'0'),true FROM generate_series(3,102) i""")
    sql("""INSERT INTO telegram_interacciones(contacto_id,tipo_interaccion,parametros,estado)
       SELECT id,'REPORTE_EVENTO','{"flujo":"REPORTE_ALERTA","paso":"ESPERANDO_DESCRIPCION_ALERTA"}','PROCESANDO'
       FROM telegram_contactos WHERE chat_id>2""")
    assert lanzar(tipo)[0] == 102
    with ThreadPoolExecutor(12) as pool:
        fut = pool.submit(w.main)
        try:
            for grupo in range(10):
                futures = [
                    pool.submit(ingresar, i, i, "Alerta de prueba")
                    for i in range(3 + grupo * 10, 13 + grupo * 10)
                ]
                time.sleep(0.55)
                assert all(j.result() for j in futures)
            for _ in range(100):
                if (
                    sql(
                        "select count(*) from sitbot_salida where update_id is not null and estado='enviado'"
                    )
                    == 100
                ):
                    break
                time.sleep(0.1)
        finally:
            w.detener.set()
            fut.result(timeout=15)
    assert (
        sql(
            "select count(*) from sitbot_salida where update_id is not null and estado='enviado'"
        )
        == 100
    )
    assert (
        sql(
            "select count(*) from sitbot_salida where clase='send_message' and update_id is null and estado='enviado'"
        )
        > 0
    )
    completos = sql(
        "select count(*) from sitbot_salida where barrido is not null and estado='enviado'"
    )
    print("Contactos con saludo y encuesta bajo saturación", completos)
    assert completos > 0
    print(
        "Cola 537, p50/p95/p99 de 100 preguntas",
        sql("""SELECT percentile_cont(ARRAY[0.5,0.95,0.99]) WITHIN GROUP
        (ORDER BY extract(epoch FROM s.fin-e.recibido)) FROM sitbot_salida s JOIN sitbot_entrada e USING(update_id)"""),
    )


@pytest.mark.skipif(
    os.getenv("SITBOT_CARGA") != "1", reason="campaña completa simulada"
)
def test_barrido_200(tipo, monkeypatch):
    from threading import Event
    import time

    class Simulado(Fake):
        def send_message(self, chat_id, **kwargs):
            time.sleep(0.565)
            return super().send_message(chat_id, **kwargs)

        def send_poll(self, chat_id, **kwargs):
            time.sleep(0.565)
            return super().send_poll(chat_id, **kwargs)

    fake = Simulado()
    monkeypatch.setattr(w, "get_telegram_sender", lambda: fake)
    monkeypatch.setattr(w, "detener", Event())
    monkeypatch.setattr(w.signal, "signal", lambda *args: None)
    sql("""INSERT INTO telegram_contactos(telegram_user_id,chat_id,telefono,activo)
          SELECT i,i,'+5939'||lpad(i::text,8,'0'),true FROM generate_series(3,200) i""")
    assert lanzar(tipo)[0] == 200
    inicio = time.monotonic()
    with ThreadPoolExecutor(1) as pool:
        fut = pool.submit(w.main)
        try:
            for _ in range(450):
                if (
                    sql("select count(*) from sitbot_salida where estado='enviado'")
                    == 200
                ):
                    break
                time.sleep(0.1)
        finally:
            w.detener.set()
            fut.result(timeout=15)
    print("200 saludos y 200 encuestas (s)", round(time.monotonic() - inicio, 3))
    assert len(fake.calls) == 400
    for i in range(1, 201):
        assert ["options" in data for chat, data in fake.calls if chat == i] == [
            False,
            True,
        ]
    assert (
        sql("select count(*) from telegram_interacciones where parametros ? 'poll_id'")
        == 200
    )


def test_general_telegram(tipo, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    clave = datetime.now(ZoneInfo("America/Guayaquil")).strftime("%Y%m%d") + "-01"
    monkeypatch.setattr(get_settings(), "barridos_piloto", True)
    monkeypatch.setattr(f, "TIPO_ALERTA_LLUVIAS_ID", tipo)
    monkeypatch.setenv("SITBOT_GENERAL", clave)
    with SessionLocal() as db:
        boton = f._teclado_menu_scripts(db)["inline_keyboard"][-1][0]
    assert boton["text"] == "General · Lluvias"
    menu = Fake()

    def pedir(actor=1, chat="private", data=boton["callback_data"]):
        with SessionLocal() as db:
            return f._recibir_callback_menu_principal(
                {"id":"abc", "from":{"id":actor}, "message":{"chat":{"id":actor,"type":chat}}, "data":data},
                db, menu).estado

    def elegir():
        assert pedir() == "CONFIRMACION_REQUERIDA"
        mensaje = menu.calls[-1][1]
        assert "Lluvias" in mensaje["text"] and "TODOS" in mensaje["text"]
        return [r[0]["callback_data"] for r in mensaje["reply_markup"]["inline_keyboard"]]

    si, no = elegir()
    assert pedir(data=no) == "BARRIDO_CANCELADO"
    assert pedir(data=si) == "BARRIDO_NO_INICIADO"
    assert pedir(data=elegir()[0]) == "BARRIDO_NO_INICIADO"
    assert sql("select count(*) from sitbot_salida") == 0
    with SessionLocal() as db:
        cola.lanzar(
            db,
            db.get(TipoMonitoreoAlerta, tipo),
            "PILOTO",
            "Prueba",
            date.today(),
            [db.get(TelegramContacto, 1)],
            piloto_id=1,
        )
    fake = Fake()
    w.enviar(fake, w.reservar())
    sql("update sitbot_salida set disponible=now()")
    w.enviar(fake, w.reservar())

    assert pedir(2) == "SCRIPT_NO_AUTORIZADO"
    assert pedir(chat="group") == "BARRIDO_BLOQUEADO"
    assert pedir(data="SCRIPT_GENERAL:GENERAL-TG-20000101-01:1") == "BARRIDO_NO_INICIADO"
    viejo = elegir()[0]
    si = elegir()[0]
    assert pedir(data=viejo) == "BARRIDO_NO_INICIADO"
    assert pedir(2, data=si) == "SCRIPT_NO_AUTORIZADO"
    assert sql("select count(*) from sitbot_salida") == 1
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: pedir(data=si), range(2))) == ["BARRIDO_ENCOLADO", "BARRIDO_NO_INICIADO"]
    assert sql("select count(*) from sitbot_salida") == 3
    monkeypatch.delenv("SITBOT_GENERAL")
    assert w.reservar() is None
    assert pedir() == "BARRIDO_BLOQUEADO"
    monkeypatch.setenv("SITBOT_GENERAL", clave)
    for _ in range(2):
        w.enviar(fake, w.reservar())
    sql("update sitbot_salida set disponible=now()")
    for _ in range(2):
        w.enviar(fake, w.reservar())
    assert pedir(data=elegir()[0]) == "BARRIDO_NO_INICIADO"
    assert sql("select count(*) from telegram_barridos") == 2
    assert w.reservar() is None
    assert len(fake.calls) == 6


def test_general_permanente(tipo, monkeypatch, tmp_path):
    from scripts.relevo_worker import habilitar_general
    from app.config import Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BARRIDOS_GENERAL_PERMANENTE", raising=False)
    monkeypatch.setenv("SITBOT_GENERAL", "20000101-01")
    archivo = tmp_path / ".env"
    archivo.write_text("BARRIDOS_PILOTO=true\nBARRIDOS_ASYNC=true")
    habilitar_general()
    habilitar_general()
    assert archivo.read_text().count("BARRIDOS_GENERAL_PERMANENTE") == 1
    assert Settings().barridos_general_permanente
    conf = get_settings()
    monkeypatch.setattr(conf, "barridos_piloto", True)
    monkeypatch.setattr(conf, "telegram_admin_user_ids", "[1,2]")
    monkeypatch.setattr(conf, "barridos_general_permanente", True)
    menu = Fake()
    with SessionLocal() as db:
        botones = f._teclado_menu_scripts(db)["inline_keyboard"]
        assert botones[0][0]["text"].startswith("Solo para mí")
        general = botones[-1][0]["callback_data"]
        assert general == f"SCRIPT_GENERAL:NUEVO:{tipo}"

    def pulsar(actor, data):
        with SessionLocal() as db:
            return f._recibir_callback_menu_principal(
                {"id": "x", "from": {"id": actor}, "data": data,
                 "message": {"chat": {"id": actor, "type": "private"}}},
                db, menu).estado

    def seleccionar(actor):
        assert pulsar(actor, general) == "CONFIRMACION_REQUERIDA"
        return menu.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    a, b = seleccionar(1), seleccionar(2)
    assert sql("select count(*) from sitbot_salida") == 0
    assert pulsar(1, a) == "BARRIDO_ENCOLADO"
    assert pulsar(1, a) == "BARRIDO_NO_INICIADO"
    assert pulsar(1, seleccionar(1)) == "BARRIDO_NO_INICIADO"
    assert sql("select count(*) from sitbot_salida") == 2
    monkeypatch.delenv("SITBOT_GENERAL")
    fake = Fake()
    for _ in range(4):
        sql("update sitbot_salida set disponible=now()")
        w.enviar(fake, w.reservar())
    assert w.reservar() is None
    assert pulsar(2, b) == "BARRIDO_NO_INICIADO"
    assert pulsar(1, seleccionar(1)) == "BARRIDO_ENCOLADO"
    assert sql("select count(distinct codigo) from telegram_barridos") == 2
