# Central de Devoluções — Copyright (c) 2026 Geovanny Santana Bonfim.
# Licenciado sob a PolyForm Noncommercial 1.0.0 (ver LICENSE).
# Uso comercial ou venda exigem autorização por escrito do autor.
"""Lotes de transferência das peças de revenda entre a matriz (SP, conta 1 do Olist) e a filial (MS, conta 2).

Como o contador orientou: a NF de devolução entra na matriz, mas a peça fica fisicamente na filial (MS). Defeito e
item diferente não vão: ficam no depósito de defeitos da matriz.

Ida SP -> MS (tela /app/lotes):
1. "Fechar lote": junta as peças de revenda conferidas, com NF de devolução e estoque já no depósito de devoluções.
2. A NF de transferência é emitida no Olist da matriz SEM lançar estoque (o Olist lançaria no depósito de venda) e o
   número é informado no lote.
3. "Dar entrada no MS": para cada SKU, tira do depósito de devoluções de SP e lança no depósito da conta 2. Cada
   etapa fica registrada; repetir só faz o que faltou.

Volta MS -> SP (peças que voltam para venda). O app de bipagem da produção não mexe no estoque do Olist, então as
peças de devolução vão numa nota própria:
1. A operadora bipa as peças no app (SKU ou código de barras): cada bipada liga UMA peça ao lote, da devolução mais
   antiga daquele SKU que está no MS. Num pedido com duas peças, só a bipada entra (a outra pode estar em outra caixa).
2. "Fechar lote" e informar a NF de transferência da conta 2 (emitida SEM lançar estoque).
3. "Baixar no MS": tira as peças do depósito da conta 2.
4. "Entrada em SP": quando chegam, lança no depósito de venda da matriz. Só aí a peça volta a vender.
"""

import logging
import time
from collections import OrderedDict
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, defer, selectinload
from sqlalchemy.orm.attributes import set_committed_value

from ..config import get_settings
from ..enums import EventType, ItemCondition
from ..erp.olist import OlistClient, OlistError, invoice_state
from ..models import BackBatchPiece, Return, ReturnEvent, ReturnItem, TransferBatch

log = logging.getLogger(__name__)

# NF de devolução já na matriz: autorizada pelo app ou emitida no Olist e vinculada (ex.: emissão em massa)
INVOICE_READY = ("authorized",)
STOCK_EXTERNAL = "external"
STOCK_POSTED = "posted"  # peça no depósito de devoluções de SP (sai de lá na ida)
# Estoque da devolução já resolvido na matriz: no depósito de devoluções ou lançado fora do app. Produto excluído no
# Olist ("skipped_no_product") fica de fora: a NF de transferência não aceita produto que não existe (ou virou "pai");
# entra num lote depois que o produto for reativado e o estoque lançado.
STOCK_READY = (STOCK_POSTED, STOCK_EXTERNAL)
TO_MS, TO_SP = "to_ms", "to_sp"


class TransferError(Exception):
    def __init__(self, message: str, status_code: int = 409):
        self.status_code = status_code
        super().__init__(message)


def _resale_waiting():
    return [
        Return.received_at.is_not(None),
        Return.item_condition == ItemCondition.RESALE,
        Return.transfer_batch_id.is_(None),
        Return.handled_outside_at.is_(None),
    ]


def eligible(db: Session) -> list[Return]:
    """Peças de revenda prontas para o próximo lote (NF de devolução já na matriz)."""
    return list(db.scalars(
        select(Return)
        .where(*_resale_waiting(), Return.erp_stock_status.in_(STOCK_READY),
               (Return.erp_return_invoice_status.in_(INVOICE_READY)) | (Return.erp_stock_status == STOCK_EXTERNAL))
        .options(selectinload(Return.items))
        .order_by(Return.received_at)
    ))


def waiting_invoice(db: Session) -> int:
    """Conferidas como revenda ainda sem NF de devolução ou sem o estoque lançado: entram no lote depois."""
    return db.scalar(
        select(func.count()).select_from(Return).where(
            *_resale_waiting(), func.coalesce(Return.erp_stock_status, "").not_in(STOCK_READY),
        )
    ) or 0


def summarize(returns: list[Return]) -> list[dict[str, Any]]:
    """Peças por SKU: quantidade, nome, valor, pedidos de origem e quantas estão no depósito de devoluções de SP.

    O valor é o da NF de transferência: o mesmo valor por peça da nota da produção (TRANSFER_UNIT_VALUE, R$ 40),
    não o preço de venda.
    """
    return _rows((ret, item, item.quantity or 1) for ret in returns for item in ret.items)


def _rows(units) -> list[dict[str, Any]]:
    """Peças por SKU a partir de (devolução, item, quantidade de peças)."""
    unit = Decimal(str(get_settings().transfer_unit_value))
    by_sku: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for ret, item, qty in units:
        sku = (item.seller_sku or "SEM SKU").strip()
        row = by_sku.setdefault(sku, {"sku": sku, "name": item.product_name, "variant": item.sku_name,
                                      "quantity": 0, "amount": Decimal(0), "orders": [], "in_sp_deposit": 0})
        row["quantity"] += qty
        if ret.erp_stock_status == STOCK_POSTED:
            row["in_sp_deposit"] += qty
        row["amount"] += unit * qty
        if ret.external_order_id and ret.external_order_id not in row["orders"]:
            row["orders"].append(ret.external_order_id)
    return sorted(by_sku.values(), key=lambda r: r["sku"])


def close_batch(db: Session, actor: str | None) -> TransferBatch:
    returns = eligible(db)
    if not returns:
        raise TransferError("Nenhuma peça de revenda com NF de devolução esperando lote")
    rows = summarize(returns)
    batch = TransferBatch(
        status="closed", closed_by=actor, closed_at=datetime.now(UTC),
        pieces=sum(r["quantity"] for r in rows), amount=sum((r["amount"] for r in rows), Decimal(0)),
    )
    db.add(batch)
    db.flush()
    for ret in returns:
        ret.transfer_batch_id = batch.id
    db.commit()
    return batch


def set_invoice(db: Session, batch: TransferBatch, number: str) -> None:
    number = number.strip()
    if not number.isdigit():
        raise TransferError("Informe só o número da NF de transferência (ex.: 1001)", 422)
    batch.erp_invoice_number = number
    batch.erp_invoice_status = "informed"
    if batch.status == "closed":
        batch.status = "invoiced"
    batch.last_error = None
    db.commit()


def filial_client() -> OlistClient:
    s = get_settings()
    if not s.olist_filial_api_token:
        raise TransferError("Configure OLIST_FILIAL_API_TOKEN (token da conta 2 do Olist, filial MS)")
    return OlistClient(s.olist_filial_api_token, s.olist_api_base)


def matriz_client() -> OlistClient:
    s = get_settings()
    return OlistClient(s.olist_api_token, s.olist_api_base)


def _move(client: OlistClient, sku: str, qty: int, kind: str, deposit: str, note: str, account: str) -> None:
    """Entrada (E) ou saída (S) do SKU no depósito pelo nome (o Olist pode guardar o nome com espaço no fim)."""
    product_id = client.find_product_id_by_sku(sku)
    if not product_id:
        raise TransferError(f"SKU não cadastrado na {account} do Olist")
    exact = client.deposit_names(product_id).get(deposit.strip())
    if not exact:
        raise TransferError(f'Depósito "{deposit.strip()}" não existe no produto, na {account}')
    client.move_stock(product_id, qty, kind, exact, note)


def _run_steps(db: Session, batch: TransferBatch, rows: list[dict[str, Any]], steps: list[tuple[str, Any]],
               budget: float | None = None) -> dict[str, Any]:
    """Executa as etapas por SKU, na ordem, guardando em ms_stock_result o que já foi feito.

    Cada etapa: (chave no resultado, função(row) que devolve a quantidade movida). Um SKU só passa para a etapa
    seguinte depois da anterior; repetir faz só o que faltou. Cada movimento é gravado logo depois de feito (um lote
    grande leva mais de uma hora de chamadas ao Olist). Com `budget` (segundos), para no meio e marca "pending": a
    próxima rodada continua de onde parou.
    """
    started = time.monotonic()
    result = dict(batch.ms_stock_result or {})
    done = {key: dict(result.get(key) or {}) for key, _ in steps}
    errors: dict[str, str] = {}
    pending = False

    def save():
        batch.ms_stock_result = {**result, **{k: dict(v) for k, v in done.items()}, "errors": dict(errors),
                                 "pending": pending}
        db.commit()

    for row in rows:
        if budget is not None and time.monotonic() - started > budget:
            pending = True
            break
        sku = row["sku"]
        for key, step in steps:
            if sku in done[key]:
                continue
            try:
                qty = step(row)
            except (OlistError, TransferError) as exc:
                errors[sku] = str(exc)[:200]
                break
            done[key][sku] = qty or 0
            save()
    save()
    return batch.ms_stock_result


def _finish(batch: TransferBatch, result: dict[str, Any], status: str, what: str, stamp: str) -> None:
    errors = result["errors"]
    if result.get("pending"):
        batch.status = "posting"
        batch.last_error = (f"Fazendo a {what} aos poucos: continua sozinho a cada rodada"
                            + (f" ({len(errors)} SKU(s) com erro até agora)" if errors else ""))
        return
    if errors:
        batch.status = "error"
        batch.last_error = f"{len(errors)} SKU(s) sem {what}: " + "; ".join(f"{k}: {v}" for k, v in errors.items())
    else:
        batch.status = status
        setattr(batch, stamp, datetime.now(UTC))
        batch.last_error = None


def post_ms_stock(db: Session, batch: TransferBatch, client: OlistClient | None = None,
                  matriz: OlistClient | None = None, budget: float | None = None) -> dict[str, Any]:
    """Ida: tira cada SKU do depósito de devoluções de SP e dá entrada no depósito da filial."""
    if not batch.erp_invoice_number:
        raise TransferError("Informe o número da NF de transferência antes de dar entrada no MS")
    s = get_settings()
    client = client or filial_client()
    matriz = matriz or matriz_client()
    note = f"Transferência para o MS - NF {batch.erp_invoice_number} (lote {batch.number} do app de devoluções)"

    def out_sp(row):
        qty = int(row.get("in_sp_deposit") or 0)
        if qty and s.olist_resale_deposit_name.strip():
            _move(matriz, row["sku"], qty, "S", s.olist_resale_deposit_name, note, "matriz (conta 1)")
        return qty

    def into_ms(row):
        _move(client, row["sku"], int(row["quantity"]), "E", s.olist_filial_deposit, note, "filial (conta 2)")
        return row["quantity"]

    result = _run_steps(db, batch, summarize(list(batch.returns)), [("sp_out", out_sp), ("ok", into_ms)], budget)
    _finish(batch, result, "stocked", "entrada no MS", "ms_stock_posted_at")
    db.commit()
    return result


# ---------- volta MS -> SP ----------

def in_ms(db: Session) -> list[Return]:
    """Devoluções de revenda que entraram no MS por um lote de ida (as mais antigas primeiro)."""
    return list(db.scalars(
        select(Return)
        .join(TransferBatch, Return.transfer_batch_id == TransferBatch.id)
        .where(TransferBatch.status == "stocked", TransferBatch.direction == TO_MS,
               Return.item_condition == ItemCondition.RESALE, Return.handled_outside_at.is_(None))
        # São quase 2 mil devoluções: o JSON bruto da plataforma (raw) não é usado aqui e pesa a maior parte
        .options(defer(Return.raw), selectinload(Return.items).defer(ReturnItem.raw))
        .order_by(Return.received_at)
    ))


def ms_items(db: Session) -> list[tuple[ReturnItem, int]]:
    """Itens de devolução no MS e quantas peças de cada ainda não foram bipadas para voltar (em qualquer lote)."""
    used = dict(db.execute(
        select(BackBatchPiece.return_item_id, func.count()).group_by(BackBatchPiece.return_item_id)).all())
    out = []
    for ret in in_ms(db):
        for item in ret.items:
            # Liga o item à devolução já carregada: sem isso, item.ret virava uma consulta por peça (~1 min na tela)
            set_committed_value(item, "ret", ret)
            left = (item.quantity or 1) - used.get(item.id, 0)
            if left > 0:
                out.append((item, left))
    return out


def ms_rows(db: Session) -> list[dict[str, Any]]:
    """Peças por SKU que estão no MS esperando voltar."""
    return _rows((item.ret, item, left) for item, left in ms_items(db))


def back_rows(batch: TransferBatch) -> list[dict[str, Any]]:
    """Peças bipadas no lote de volta, por SKU (uma linha da NF por SKU)."""
    return _rows((p.item.ret, p.item, 1) for p in batch.back_pieces)


def back_returns(batch: TransferBatch) -> list[Return]:
    """Devoluções com alguma peça no lote de volta, sem repetir."""
    seen: list[Return] = []
    for p in batch.back_pieces:
        if not any(r is p.item.ret for r in seen):
            seen.append(p.item.ret)
    return seen


def open_back_batch(db: Session, actor: str | None) -> TransferBatch:
    """O lote de volta em bipagem, ou um novo."""
    batch = db.scalar(select(TransferBatch).where(TransferBatch.direction == TO_SP, TransferBatch.status == "open"))
    if batch:
        return batch
    batch = TransferBatch(direction=TO_SP, status="open", closed_by=actor, pieces=0, amount=Decimal(0))
    db.add(batch)
    db.commit()
    return batch


def current_back_batch(db: Session) -> TransferBatch | None:
    return db.scalar(select(TransferBatch).where(TransferBatch.direction == TO_SP, TransferBatch.status == "open"))


def _norm(sku: str | None) -> str:
    return (sku or "").strip().upper()


def _sku_of(code: str, skus: set[str], matriz: OlistClient | None) -> str | None:
    if code.upper() in skus:
        return code.upper()
    if matriz is None or not code.isdigit():
        return None
    try:  # código de barras (GTIN/EAN) da etiqueta: o Olist diz qual é o SKU
        ret = matriz.call("produtos.pesquisa.php", gtin=code)
    except OlistError:
        return None
    for p in (ret or {}).get("produtos") or []:
        codigo = str((p.get("produto") or {}).get("codigo") or "").strip().upper()
        if codigo in skus:
            return codigo
    return None


def _recount(batch: TransferBatch) -> None:
    rows = back_rows(batch)
    batch.pieces = sum(r["quantity"] for r in rows)
    batch.amount = sum((r["amount"] for r in rows), Decimal(0))


def scan(db: Session, batch: TransferBatch, code: str, matriz: OlistClient | None = None) -> BackBatchPiece:
    """Bipa uma peça: liga ao lote UMA peça daquele SKU, da devolução mais antiga que ainda tem peça no MS."""
    if batch.status != "open":
        raise TransferError("Este lote já foi fechado: abra um novo para bipar")
    code = code.strip()
    if not code:
        raise TransferError("Bipe ou digite o SKU da peça", 422)
    available = ms_items(db)
    sku = _sku_of(code, {_norm(i.seller_sku) for i, _ in available}, matriz if matriz is not None else matriz_client())
    if not sku:
        if _norm(code) in {_norm(p.item.seller_sku) for p in batch.back_pieces}:
            raise TransferError(f"Todas as peças de devolução {code} que estavam no MS já foram bipadas")
        raise TransferError(f"Nenhuma peça de devolução no MS com o código {code}")
    item = next(i for i, _ in available if _norm(i.seller_sku) == sku)
    piece = BackBatchPiece(item=item)
    batch.back_pieces.append(piece)
    _recount(batch)
    db.commit()
    return piece


def unscan(db: Session, batch: TransferBatch, piece_id: str) -> None:
    """Tira do lote uma peça bipada por engano."""
    if batch.status != "open":
        raise TransferError("Este lote já foi fechado")
    for piece in list(batch.back_pieces):
        if str(piece.id) == str(piece_id):
            batch.back_pieces.remove(piece)
            break
    _recount(batch)
    db.commit()


def close_back_batch(db: Session, batch: TransferBatch, actor: str | None) -> None:
    if batch.status != "open":
        raise TransferError("Este lote já foi fechado")
    if not batch.back_pieces:
        raise TransferError("Bipe ao menos uma peça antes de fechar o lote")
    batch.status, batch.closed_by, batch.closed_at = "closed", actor, datetime.now(UTC)
    db.commit()


def ship_from_ms(db: Session, batch: TransferBatch, client: OlistClient | None = None,
                 budget: float | None = None) -> dict[str, Any]:
    """Volta, na saída do MS: tira as peças do depósito da filial."""
    if batch.status == "open":
        raise TransferError("Feche o lote antes de baixar no MS")
    if not batch.erp_invoice_number:
        raise TransferError("Informe o número da NF de transferência antes de baixar no MS")
    client = client or filial_client()
    deposit = get_settings().olist_filial_deposit
    note = f"Volta para SP - NF {batch.erp_invoice_number} (lote {batch.number} do app de devoluções)"

    def out_ms(row):
        _move(client, row["sku"], int(row["quantity"]), "S", deposit, note, "filial (conta 2)")
        return row["quantity"]

    result = _run_steps(db, batch, back_rows(batch), [("ms_out", out_ms)], budget)
    _finish(batch, result, "shipped", "baixa no MS", "ms_stock_posted_at")
    db.commit()
    return result


def receive_in_sp(db: Session, batch: TransferBatch, matriz: OlistClient | None = None,
                  actor: str | None = None, budget: float | None = None) -> dict[str, Any]:
    """Volta, na chegada em SP: dá entrada das peças no depósito de venda da matriz."""
    if not batch.ms_stock_posted_at:
        raise TransferError("Baixe as peças no MS antes de dar entrada em SP")
    s = get_settings()
    if not s.olist_default_deposit_name.strip():
        raise TransferError("Configure OLIST_DEFAULT_DEPOSIT_NAME (depósito de venda da matriz)")
    matriz = matriz or matriz_client()
    note = f"Volta do MS para venda - NF {batch.erp_invoice_number} (lote {batch.number} do app de devoluções)"

    def in_sp(row):
        _move(matriz, row["sku"], int(row["quantity"]), "E", s.olist_default_deposit_name, note, "matriz (conta 1)")
        return row["quantity"]

    rets = back_returns(batch)
    result = _run_steps(db, batch, back_rows(batch), [("sp_in", in_sp)], budget)
    _finish(batch, result, "stocked", "entrada em SP", "sp_stock_posted_at")
    if batch.status == "stocked":
        for ret in rets:
            ret.events.append(ReturnEvent(event_type=EventType.ERP_STOCK_POSTED, source="erp", actor=actor,
                                          message=f"Voltou do MS para venda em SP (lote {batch.number})"))
    db.commit()
    return result


# ---------- NF de transferência automática ----------
#
# Fechado o lote, a rotina cria a NF no Olist da conta que envia (ida: matriz, conta 1; volta: filial, conta 2),
# com cada SKU em uma linha e o valor por peça de TRANSFER_UNIT_VALUE. A nota nasce em rascunho: a equipe confere e
# emite no Olist (ou a rotina emite sozinha com TRANSFER_AUTO_EMIT, depois de conferir os itens). Autorizada, o app
# mexe no estoque sozinho: na ida, "Dar entrada no MS"; na volta, "Baixar no MS". A entrada em SP na volta continua
# manual, porque depende de as peças chegarem.

CLIENT_KEYS = {"razao_social": "nome", "cnpj_cpf": "cpf_cnpj", "inscricao_estadual": "ie", "endereco": "endereco",
               "numero": "numero", "complemento": "complemento", "bairro": "bairro", "cep": "cep", "cidade": "cidade",
               "estado": "uf"}


def _party(client: OlistClient) -> dict[str, Any]:
    """Destinatário da nota: os dados cadastrais da outra conta do Olist (info.php)."""
    conta = (client.call("info.php") or {}).get("conta") or {}
    party = {dst: conta[src] for src, dst in CLIENT_KEYS.items() if conta.get(src)}
    if not party.get("cpf_cnpj"):
        raise TransferError("Não consegui ler o CNPJ da conta de destino no Olist (info.php)")
    party.update(tipo_pessoa="J", atualizar_cliente="N")
    return party


def build_transfer_invoice(batch: TransferBatch, rows: list[dict[str, Any]], dest: dict[str, Any],
                           natureza: str, today: date) -> dict[str, Any]:
    unit = Decimal(str(get_settings().transfer_unit_value)).quantize(Decimal("0.01"))
    if any(r["sku"] == "SEM SKU" for r in rows):
        raise TransferError("Há peça sem SKU no lote: a NF precisa de cada produto discriminado")
    direction = "SP para MS" if batch.direction == TO_MS else "MS para SP"
    return {
        "tipo": "S",
        "natureza_operacao": natureza,
        "data_emissao": today.strftime("%d/%m/%Y"),
        "finalidade": 1,
        "cliente": dest,
        "itens": [{"item": {"codigo": r["sku"], "descricao": (r["name"] or r["sku"])[:120], "unidade": "UN",
                            "quantidade": str(r["quantity"]), "valor_unitario": str(unit), "tipo": "P"}}
                  for r in rows],
        "frete_por_conta": "R",
        "obs": f"Transferencia {direction} de pecas devolvidas por clientes (lote {batch.number} do app de devolucoes)",
    }


def _rows_of(batch: TransferBatch) -> list[dict[str, Any]]:
    return back_rows(batch) if batch.direction == TO_SP else summarize(list(batch.returns))


def _clients(batch: TransferBatch) -> tuple[OlistClient, OlistClient]:
    """(conta que emite, conta de destino)."""
    return (matriz_client(), filial_client()) if batch.direction == TO_MS else (filial_client(), matriz_client())


def create_transfer_invoice(db: Session, batch: TransferBatch, sender: OlistClient | None = None,
                            dest: dict[str, Any] | None = None) -> None:
    s = get_settings()
    if batch.erp_invoice_id or batch.erp_invoice_number:
        raise TransferError(f"O lote {batch.number} já tem NF")
    if batch.status != "closed":
        raise TransferError("Feche o lote antes de gerar a NF")
    if sender is None or dest is None:
        sender_c, dest_c = _clients(batch)
        sender, dest = sender or sender_c, dest or _party(dest_c)
    natureza = s.transfer_natureza_ida if batch.direction == TO_MS else s.transfer_natureza_volta
    nota = build_transfer_invoice(batch, _rows_of(batch), dest, natureza, datetime.now(ZoneInfo(s.timezone)).date())
    try:
        registro = sender.create_invoice(nota)
    except OlistError as exc:
        # A nota pode ter sido criada e a resposta se perdido (tempo esgotado), ou o Olist acusar duplicidade:
        # procura o rascunho do lote no Olist antes de desistir. Nunca cria outra por conta própria.
        text_ = str(exc).lower()
        if "duplicidade" not in text_ and "conexão" not in text_:
            raise
        found = _find_created(sender, dest, batch)
        if len(found) > 1:
            numeros = ", ".join(str(n.get("numero")) for n in found)
            raise TransferError(f"O Olist ficou com {len(found)} rascunhos iguais para o lote {batch.number} "
                                f"(NFs {numeros}): exclua os repetidos no Olist e deixe um só") from exc
        if not found:
            raise
        registro = found[0]
    batch.erp_invoice_id = str(registro["id"])
    batch.erp_invoice_number = str(registro.get("numero") or "") or None
    batch.erp_invoice_status = "draft"
    batch.last_error = None
    db.commit()


def _find_created(sender: OlistClient, dest: dict[str, Any], batch: TransferBatch) -> list[dict[str, Any]]:
    """As notas do lote que já estão no Olist: mesmo destinatário, de hoje, ainda pendentes e com o valor do lote."""
    doc = "".join(ch for ch in str(dest.get("cpf_cnpj") or "") if ch.isdigit())
    today = datetime.now(ZoneInfo(get_settings().timezone)).strftime("%d/%m/%Y")
    found = (sender.call("notas.fiscais.pesquisa.php", cpf_cnpj=doc) or {}).get("notas_fiscais") or []
    out = []
    for wrapper in found:
        n = wrapper.get("nota_fiscal", wrapper)
        if (n.get("data_emissao") == today and invoice_state(n) == "draft"
                and Decimal(str(n.get("valor") or 0)) == Decimal(batch.amount or 0)):
            out.append(n)
    return out


def check_transfer_invoice(batch: TransferBatch, nota: dict[str, Any]) -> list[str]:
    """Confere o rascunho: mesmos SKUs e quantidades do lote, CFOP esperado e NCM em todos os itens."""
    s = get_settings()
    cfop = s.transfer_cfop_ida if batch.direction == TO_MS else s.transfer_cfop_volta
    expected = {r["sku"]: Decimal(r["quantity"]) for r in _rows_of(batch)}
    got: dict[str, Decimal] = {}
    problems = []
    for wrapper in nota.get("itens") or []:
        item = wrapper.get("item", wrapper)
        sku = str(item.get("codigo") or "").strip()
        got[sku] = got.get(sku, Decimal(0)) + Decimal(str(item.get("quantidade") or 0))
        if cfop and str(item.get("cfop") or "") != cfop:
            problems.append(f"{sku} com CFOP {item.get('cfop') or 'vazio'} (esperado {cfop})")
        if not str(item.get("ncm") or "").strip():
            problems.append(f"{sku} sem NCM")
    if got != expected:
        problems.append("itens da nota diferentes do lote")
    return problems[:10]


JOB_STOCK_BUDGET = 480  # segundos de estoque por rodada; o resto fica para a próxima
JOB_LOCK = 73100001  # trava no Postgres: duas rodadas nunca mexem no estoque ao mesmo tempo


def _after_authorized(db: Session, batch: TransferBatch) -> None:
    """NF autorizada: o app mexe no estoque (ida: entra no MS; volta: sai do MS), aos poucos."""
    if batch.status == "closed":
        batch.status = "invoiced"
    db.commit()
    if batch.direction == TO_MS:
        post_ms_stock(db, batch, budget=JOB_STOCK_BUDGET)
    else:
        ship_from_ms(db, batch, budget=JOB_STOCK_BUDGET)


def _try_lock(db: Session) -> bool:
    return bool(db.execute(text("select pg_try_advisory_lock(:k)"), {"k": JOB_LOCK}).scalar())


def _unlock(db: Session) -> None:
    db.execute(text("select pg_advisory_unlock(:k)"), {"k": JOB_LOCK})


def process_transfer_invoices(db: Session) -> dict[str, int]:
    """Rotina: cria as NFs dos lotes fechados, acompanha os rascunhos e, autorizadas, lança o estoque."""
    s = get_settings()
    result = {"criadas": 0, "autorizadas": 0, "emitidas": 0, "erros": 0}
    if s.transfer_invoice_mode == "off":
        return result
    if not _try_lock(db):
        return {"ocupado": 1}
    try:
        return _process(db, s, result)
    finally:
        _unlock(db)


def import_into_destination(db: Session, batch: TransferBatch) -> None:
    """Registra a NF autorizada como entrada na conta de destino, importando o XML SEM lançar estoque (o estoque é o
    app que lança, depósito por depósito). Nota já existente lá conta como feita."""
    sender, dest = _clients(batch)
    xml = sender.get_invoice_xml(batch.erp_invoice_id)
    try:
        ret = dest.import_invoice_xml(xml, post_stock=False)
        found = ret.get("idNotaFiscal") or ret.get("id") or (ret.get("registro") or {}).get("id")
    except OlistError as exc:
        text_ = str(exc).lower()
        if not any(t in text_ for t in ("duplic", "cadastrad", "já existe", "ja existe", "já consta", "ja consta")):
            raise
        found = "existente"
    batch.dest_entry_id = str(found or "ok")
    if (batch.last_error or "").startswith("Entrada da NF"):
        batch.last_error = None
    db.commit()


def _process(db: Session, s: Any, result: dict[str, int]) -> dict[str, int]:
    batches = db.scalars(select(TransferBatch).where(
        TransferBatch.status.in_(("closed", "invoiced", "error", "posting")),
        TransferBatch.erp_invoice_id.is_not(None) | (TransferBatch.status == "closed"),
    ).order_by(TransferBatch.number)).all()
    for batch in batches:
        try:
            if not batch.erp_invoice_id:
                if batch.erp_invoice_number:
                    continue  # NF informada à mão: segue pelos botões
                create_transfer_invoice(db, batch)
                result["criadas"] += 1
                continue
            if batch.erp_invoice_status == "draft":
                sender, _ = _clients(batch)
                try:
                    nota = sender.get_invoice(batch.erp_invoice_id)
                except OlistError as exc:
                    if exc.code != 32:  # "Nota Fiscal não localizada"
                        raise
                    # Não gera outra sozinho: o Olist às vezes responde isso para nota pendente na Sefaz
                    batch.last_error = (f"O Olist não encontrou a NF do lote (id {batch.erp_invoice_id}). Se o "
                                        "rascunho foi excluído, avise para o app gerar outro.")
                    db.commit()
                    continue
                batch.erp_invoice_number = str(nota.get("numero") or batch.erp_invoice_number or "") or None
                state = invoice_state(nota)
                if state == "cancelled":
                    batch.last_error = (f"NF {batch.erp_invoice_number} cancelada ou rejeitada no Olist: confira; "
                                        "para o app gerar outra, exclua a nota no Olist")
                    db.commit()
                    continue
                if state == "draft":
                    problems = check_transfer_invoice(batch, nota)
                    batch.last_error = ("Confira a NF antes de emitir: " + "; ".join(problems)) if problems else None
                    db.commit()
                    if s.transfer_auto_emit and not problems:
                        sender.emit_invoice(batch.erp_invoice_id)
                        result["emitidas"] += 1
                    continue
                batch.erp_invoice_status = "authorized"
                batch.last_error = None
                db.commit()
                result["autorizadas"] += 1
            if batch.erp_invoice_status == "authorized" and not batch.ms_stock_posted_at:
                _after_authorized(db, batch)
        except (OlistError, TransferError) as exc:
            db.rollback()
            batch.last_error = f"NF de transferência: {str(exc)[:300]}"
            db.commit()
            result["erros"] += 1
    if not s.transfer_dest_entry:
        return result
    for batch in db.scalars(select(TransferBatch).where(
        TransferBatch.erp_invoice_status == "authorized", TransferBatch.erp_invoice_id.is_not(None),
        TransferBatch.dest_entry_id.is_(None),
    ).order_by(TransferBatch.number)).all():
        try:
            import_into_destination(db, batch)
            result["entradas"] = result.get("entradas", 0) + 1
        except (OlistError, TransferError) as exc:
            db.rollback()
            batch.last_error = f"Entrada da NF na conta de destino: {str(exc)[:300]}"
            db.commit()
            result["erros"] += 1
    return result
