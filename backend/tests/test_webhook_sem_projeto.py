"""Mensagem de contato SEM projeto não pode sumir (16/12/2026).

Causa: `_auto_associate_project` fazia `select(Project)`, e as 4 relações do Project eram `lazy="selectin"`.
Cada consulta carregava todas as mensagens de todos os projetos (52 mil), estourava o `command_timeout` de 30 s,
invalidava a transação e o webhook respondia 200: a mensagem não era gravada e a Evolution não reenviava.
Daí 119 `Unhandled DB error` em 72 h e nenhum texto de contato sem projeto desde 23/11.
"""

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import RelationshipProperty

from app.models import Project
from app.routers import webhook


def test_relacoes_do_project_nao_carregam_sozinhas():
    """Carregar projeto não pode puxar mensagens, contatos, gravações e tarefas."""
    for nome in ("contacts", "messages", "recordings", "tasks"):
        rel = getattr(Project, nome).property
        assert isinstance(rel, RelationshipProperty)
        assert rel.lazy == "noload", f"Project.{nome} está lazy={rel.lazy!r}"


class FakeResult:
    def __init__(self, linhas):
        self.linhas = linhas

    def all(self):
        return self.linhas

    def scalars(self):  # o código antigo pedia entidades Project
        raise AssertionError("a consulta não pode carregar a entidade Project")


class FakeDb:
    def __init__(self, linhas):
        self.linhas = linhas
        self.comandos = []

    async def execute(self, stmt):
        self.comandos.append(stmt)
        return FakeResult(self.linhas)


def _contato(project_id=None):
    return SimpleNamespace(project_id=project_id)


@pytest.mark.anyio
async def test_associacao_por_palavra_consulta_so_colunas():
    pid = uuid.uuid4()
    db = FakeDb([SimpleNamespace(id=pid, name="Gianni", keywords=["cardápio", "ceia"])])
    achou = await webhook._auto_associate_project(db, _contato(), "Qual o valor da CEIA de natal?")
    assert achou == pid
    stmt = db.comandos[0]
    descricoes = stmt.column_descriptions
    # selecionar a entidade Project daria uma coluna só, de nome «Project»: é isso que dispara o carregamento das relações
    assert [d["name"] for d in descricoes] == ["id", "name", "keywords"]


@pytest.mark.anyio
async def test_sem_palavra_nao_associa_e_contato_com_projeto_nao_consulta():
    db = FakeDb([SimpleNamespace(id=uuid.uuid4(), name="X", keywords=["zzz"])])
    assert await webhook._auto_associate_project(db, _contato(), "oi tudo bem") is None
    assert await webhook._auto_associate_project(db, _contato(), "") is None
    dono = uuid.uuid4()
    n = len(db.comandos)
    assert await webhook._auto_associate_project(db, _contato(dono), "qualquer") == dono
    assert len(db.comandos) == n


class FakeRequest:
    def __init__(self, corpo):
        self.corpo = corpo

    async def json(self):
        return self.corpo


class BgTasks:
    def __init__(self):
        self.tarefas = []

    def add_task(self, fn, *a, **k):
        self.tarefas.append(fn)


class DbQueRollback:
    def __init__(self):
        self.rollbacks = 0

    async def rollback(self):
        self.rollbacks += 1


@pytest.mark.anyio
async def test_erro_ao_gravar_devolve_500_para_a_evolution_reenviar(monkeypatch):
    async def quebra(*a, **k):
        raise RuntimeError("banco caiu")

    monkeypatch.setattr(webhook, "_process_message", quebra)
    corpo = {"event": "messages.upsert", "instance": "guyfolkz", "data": {
        "key": {"remoteJid": "5511999990000@s.whatsapp.net", "fromMe": False, "id": "ABC123"},
        "message": {"conversation": "oi"}, "messageType": "conversation", "messageTimestamp": 1765900000}}
    db = DbQueRollback()
    r = await webhook.evolution_webhook(FakeRequest(corpo), BgTasks(), db)
    assert getattr(r, "status_code", 200) == 500
    assert json.loads(r.body)["status"] == "error"
    assert db.rollbacks == 1
