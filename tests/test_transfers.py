"""Lotes de transferência SP -> MS: resumo por SKU e entrada no estoque da filial (conta 2 do Olist)."""

from decimal import Decimal

import pytest

from app.erp.olist import OlistError
from app.models import Return, ReturnItem, TransferBatch
from app.services import transfers


def test_summary_groups_by_sku_with_orders():
    rows = transfers.summarize([_ret("A1", ("VC-REG-CRU-G1", 1, "79.90")), _ret("B2", ("VC-REG-CRU-G1", 2, "150"), ("VM-AZMAR-M", 1, "89"))])
    assert [(r["sku"], r["quantity"], r["amount"], r["orders"]) for r in rows] == [
        ("VC-REG-CRU-G1", 3, Decimal("120"), ["A1", "B2"]), ("VM-AZMAR-M", 1, Decimal("40"), ["B2"])]


class _DB:
    def commit(self):
        pass


class _Olist:
    """Conta do Olist de mentira: produtos pelo SKU e depósitos pelo nome."""

    def __init__(self, deposits=("Geral",), missing=(), failing=(), gtin=None):
        self.deposits, self.missing, self.failing, self.gtin = deposits, set(missing), set(failing), gtin or {}
        self.moves = []

    def find_product_id_by_sku(self, sku):
        return None if sku in self.missing else f"id-{sku}"

    def deposit_names(self, product_id):
        return {d.strip(): d for d in self.deposits}

    def move_stock(self, product_id, quantity, kind, deposit, note):
        if product_id.removeprefix("id-") in self.failing:
            raise OlistError("Olist fora")
        self.moves.append((kind, product_id, quantity, deposit))

    def call(self, method, **params):
        sku = self.gtin.get(params.get("gtin"))
        return {"produtos": [{"produto": {"codigo": sku}}]} if sku else {"produtos": []}


def _ret(order, *items, stock="posted"):
    r = Return(external_order_id=order, erp_stock_status=stock, items=[
        ReturnItem(seller_sku=sku, product_name="Vestido", quantity=qty, refund_amount=Decimal(value)) for sku, qty, value in items])
    return r


def _batch():
    b = TransferBatch(number=7, erp_invoice_number="1001", status="invoiced")
    b.returns = [_ret("A1", ("SKU-1", 2, "100")), _ret("B2", ("SKU-2", 1, "50")),
                 _ret("C3", ("SKU-2", 1, "50"), stock="skipped_no_product")]
    return b


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    s = transfers.get_settings().model_copy(update={
        "olist_resale_deposit_name": "deposito devolucoes", "olist_filial_deposit": "Geral",
        "olist_default_deposit_name": "deposito venda"})
    monkeypatch.setattr(transfers, "get_settings", lambda: s)


def test_ms_stock_needs_invoice_number():
    with pytest.raises(transfers.TransferError):
        transfers.post_ms_stock(_DB(), TransferBatch(number=1), _Olist(), _Olist())


def test_ida_takes_from_sp_returns_deposit_then_enters_ms_and_retries_only_missing():
    b = _batch()
    sp, ms = _Olist(deposits=("deposito devolucoes ", "deposito venda")), _Olist(failing={"SKU-2"})
    transfers.post_ms_stock(_DB(), b, ms, sp)
    # Sai do depósito de devoluções pelo nome exato (com espaço no fim); produto excluído não sai de SP
    assert sp.moves == [("S", "id-SKU-1", 2, "deposito devolucoes "),
                        ("S", "id-SKU-2", 1, "deposito devolucoes ")]
    assert ms.moves == [("E", "id-SKU-1", 2, "Geral")]
    assert b.status == "error" and "SKU-2" in b.last_error
    ms.failing.clear()
    transfers.post_ms_stock(_DB(), b, ms, sp)  # repetir faz só o que faltou: não tira de SP de novo
    assert len(sp.moves) == 2 and ms.moves[-1] == ("E", "id-SKU-2", 2, "Geral") and b.status == "stocked"


def test_ida_stops_sku_before_ms_when_sp_fails():
    b, sp, ms = _batch(), _Olist(deposits=("deposito devolucoes",), failing={"SKU-1"}), _Olist()
    transfers.post_ms_stock(_DB(), b, ms, sp)
    assert ("E", "id-SKU-1", 2, "Geral") not in ms.moves and b.status == "error"


class _UsedDB(_DB):
    """Banco de mentira para ms_items: quantas peças de cada item já foram bipadas em algum lote."""

    def __init__(self, used=None):
        self.used = used or {}

    def execute(self, stmt):
        return type("R", (), {"all": lambda _: list(self.used.items())})()


def _items(ret):
    for i, item in enumerate(ret.items):
        item.id = f"{ret.external_order_id}-{i}"
    return ret


def test_volta_scan_picks_oldest_return_of_the_sku(monkeypatch):
    old, new, other = _ret("OLD", ("VC-BRNC-M", 1, "68")), _ret("NEW", ("VC-BRNC-M", 1, "68")), _ret("X", ("VM-1", 1, "50"))
    monkeypatch.setattr(transfers, "ms_items", lambda db: [(old.items[0], 1), (new.items[0], 1), (other.items[0], 1)])
    batch = TransferBatch(number=3, direction="to_sp", status="open")
    assert transfers.scan(_DB(), batch, " vc-brnc-m ", _Olist()).item is old.items[0]
    assert batch.pieces == 1 and batch.amount == Decimal("40")
    monkeypatch.setattr(transfers, "ms_items", lambda db: [(new.items[0], 1), (other.items[0], 1)])
    assert transfers.scan(_DB(), batch, "7890000000017", _Olist(gtin={"7890000000017": "VM-1"})).item is other.items[0]
    with pytest.raises(transfers.TransferError, match="Nenhuma"):
        transfers.scan(_DB(), batch, "NAO-EXISTE", _Olist())


def test_volta_scan_of_order_with_two_pieces_takes_only_the_scanned_one(monkeypatch):
    # O cliente devolveu M e G no mesmo pedido: bipar o M não pode levar o G para a nota
    two = _items(_ret("P2", ("VC-AZ-M", 1, "70"), ("VC-AZ-G", 1, "70")))
    monkeypatch.setattr(transfers, "in_ms", lambda db: [two])
    batch = TransferBatch(number=8, direction="to_sp", status="open")
    piece = transfers.scan(_UsedDB(), batch, "VC-AZ-M", _Olist())
    assert piece.item.seller_sku == "VC-AZ-M"
    assert [(r["sku"], r["quantity"]) for r in transfers.back_rows(batch)] == [("VC-AZ-M", 1)]
    assert batch.pieces == 1 and transfers.back_returns(batch) == [two]
    # O G continua no MS esperando voltar
    left = transfers.ms_items(_UsedDB({two.items[0].id: 1}))
    assert [(i.seller_sku, n) for i, n in left] == [("VC-AZ-G", 1)]


def test_volta_item_with_two_pieces_counts_one_per_scan(monkeypatch):
    pair = _items(_ret("Q2", ("VM-1", 2, "100")))
    monkeypatch.setattr(transfers, "in_ms", lambda db: [pair])
    assert transfers.ms_items(_UsedDB()) == [(pair.items[0], 2)]
    assert transfers.ms_items(_UsedDB({pair.items[0].id: 1})) == [(pair.items[0], 1)]
    assert transfers.ms_items(_UsedDB({pair.items[0].id: 2})) == []
    batch = TransferBatch(number=9, direction="to_sp", status="open")
    monkeypatch.setattr(transfers, "ms_items", lambda db: [(pair.items[0], 2)])
    transfers.scan(_DB(), batch, "VM-1", _Olist())
    assert batch.pieces == 1  # uma bipada = uma peça, mesmo com 2 no item


def test_volta_scan_says_when_all_pieces_of_sku_were_scanned(monkeypatch):
    one = _items(_ret("R1", ("VM-9", 1, "50")))
    batch = TransferBatch(number=10, direction="to_sp", status="open")
    monkeypatch.setattr(transfers, "ms_items", lambda db: [(one.items[0], 1)])
    transfers.scan(_DB(), batch, "VM-9", _Olist())
    monkeypatch.setattr(transfers, "ms_items", lambda db: [])
    with pytest.raises(transfers.TransferError, match="já foram bipadas"):
        transfers.scan(_DB(), batch, "VM-9", _Olist())


def test_volta_unscan_removes_only_that_piece(monkeypatch):
    a = _items(_ret("U1", ("VM-1", 1, "50"), ("VM-2", 1, "50")))
    batch = TransferBatch(number=11, direction="to_sp", status="open")
    p1, p2 = transfers.BackBatchPiece(item=a.items[0]), transfers.BackBatchPiece(item=a.items[1])
    p1.id, p2.id = "p1", "p2"
    batch.back_pieces = [p1, p2]
    transfers.unscan(_DB(), batch, "p1")
    assert [p.item.seller_sku for p in batch.back_pieces] == ["VM-2"] and batch.pieces == 1


def test_volta_cannot_close_empty_batch():
    with pytest.raises(transfers.TransferError, match="Bipe"):
        transfers.close_back_batch(_DB(), TransferBatch(number=12, direction="to_sp", status="open"), "Ana")


def test_volta_ships_from_ms_then_enters_sp_sale_deposit():
    batch = TransferBatch(number=4, direction="to_sp", status="closed", erp_invoice_number="88")
    a, b = _ret("A", ("SKU-1", 1, "50")), _ret("B", ("SKU-1", 1, "50"), ("SKU-2", 1, "50"))
    # Do pedido B só a peça SKU-1 foi bipada: a SKU-2 não sai do MS nem entra em SP
    batch.back_pieces = [transfers.BackBatchPiece(item=a.items[0]), transfers.BackBatchPiece(item=b.items[0])]
    with pytest.raises(transfers.TransferError):
        transfers.receive_in_sp(_DB(), batch, _Olist())  # ainda não saiu do MS
    ms, sp = _Olist(), _Olist(deposits=("deposito venda",))
    transfers.ship_from_ms(_DB(), batch, ms)
    assert ms.moves == [("S", "id-SKU-1", 2, "Geral")] and batch.status == "shipped"
    transfers.receive_in_sp(_DB(), batch, sp, actor="Ana")
    assert sp.moves == [("E", "id-SKU-1", 2, "deposito venda")] and batch.status == "stocked"
    assert all(r.events and "Voltou do MS" in r.events[-1].message for r in (a, b))


def test_volta_cannot_ship_open_batch():
    with pytest.raises(transfers.TransferError, match="Feche"):
        transfers.ship_from_ms(_DB(), TransferBatch(number=5, direction="to_sp", status="open", erp_invoice_number="1"), _Olist())


def test_invoice_number_must_be_digits():
    with pytest.raises(transfers.TransferError):
        transfers.set_invoice(_DB(), TransferBatch(number=1, status="closed"), "NF abc")


class _Sender:
    def __init__(self, nota=None):
        self.created, self.emitted, self.nota = [], [], nota

    def create_invoice(self, nota):
        self.created.append(nota)
        return {"id": "991", "numero": "000123"}

    def get_invoice(self, invoice_id):
        return self.nota

    def emit_invoice(self, invoice_id):
        self.emitted.append(invoice_id)


def test_transfer_invoice_lists_each_sku_at_unit_value():
    b = TransferBatch(number=1, direction="to_ms", status="closed")
    b.returns = [_ret("A1", ("SKU-1", 2, "100")), _ret("B2", ("SKU-2", 1, "50"))]
    sender = _Sender()
    transfers.create_transfer_invoice(_DB(), b, sender, {"cpf_cnpj": "12.345.678/0002-71", "nome": "Filial"})
    nota = sender.created[0]
    assert nota["tipo"] == "S" and nota["natureza_operacao"] == "Transferência de Mercadorias"
    assert [(i["item"]["codigo"], i["item"]["quantidade"], i["item"]["valor_unitario"]) for i in nota["itens"]] == [
        ("SKU-1", "2", "40.00"), ("SKU-2", "1", "40.00")]
    assert b.erp_invoice_id == "991" and b.erp_invoice_number == "000123" and b.erp_invoice_status == "draft"
    with pytest.raises(transfers.TransferError, match="já tem NF"):
        transfers.create_transfer_invoice(_DB(), b, sender, {"cpf_cnpj": "x"})


def test_transfer_invoice_check_flags_wrong_cfop_missing_ncm_and_items():
    b = TransferBatch(number=1, direction="to_ms", status="closed")
    b.returns = [_ret("A1", ("SKU-1", 2, "100"))]
    ok = {"itens": [{"item": {"codigo": "SKU-1", "quantidade": "2.00", "cfop": "6901", "ncm": "6204.49.00"}}]}
    assert transfers.check_transfer_invoice(b, ok) == []
    bad = {"itens": [{"item": {"codigo": "SKU-1", "quantidade": "1", "cfop": "5102", "ncm": ""}}]}
    problems = transfers.check_transfer_invoice(b, bad)
    assert any("CFOP 5102" in p for p in problems) and any("NCM" in p for p in problems)
    assert "itens da nota diferentes do lote" in problems


def test_authorized_transfer_invoice_posts_stock_without_button(monkeypatch):
    b = TransferBatch(number=2, direction="to_ms", status="closed", erp_invoice_id="991",
                      erp_invoice_number="000123", erp_invoice_status="draft")
    b.returns = [_ret("A1", ("SKU-1", 1, "100"))]
    sender = _Sender({"numero": "000123", "situacao": "7", "itens": []})
    posted = []
    monkeypatch.setattr(transfers, "_clients", lambda batch: (sender, None))
    monkeypatch.setattr(transfers, "post_ms_stock", lambda db, batch, **k: posted.append(batch.number))

    class _Rows:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return self.rows

    class _DBJob(_DB):
        def scalars(self, q):
            return _Rows([b])

        def execute(self, *a, **k):
            class _R:
                def scalar(self):
                    return True
            return _R()

        def rollback(self):
            pass

    monkeypatch.setattr(transfers, "import_into_destination", lambda db, batch: None)
    result = transfers.process_transfer_invoices(_DBJob())
    assert result["autorizadas"] == 1 and posted == [2] and b.status == "invoiced"


def test_transfer_invoice_adopts_note_created_by_lost_response(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")

    class _Dup(_Sender):
        def create_invoice(self, nota):
            raise OlistError("Registro em duplicidade - Nota fiscal já cadastrada")

        def call(self, method, **params):
            return {"notas_fiscais": [{"nota_fiscal": {"id": "77", "numero": "100115", "data_emissao": today,
                                                       "valor": "40.00", "situacao": "1"}}]}

    b = TransferBatch(number=1, direction="to_ms", status="closed", amount=Decimal("40"))
    b.returns = [_ret("A1", ("SKU-1", 1, "100"))]
    transfers.create_transfer_invoice(_DB(), b, _Dup(), {"cpf_cnpj": "12.345.678/0002-71"})
    assert b.erp_invoice_id == "77" and b.erp_invoice_number == "100115"


def test_stock_steps_saved_one_by_one_and_resume_after_budget():
    b = _batch()
    commits = []

    class _DBCount(_DB):
        def commit(self):
            commits.append(dict(b.ms_stock_result or {}))

    sp, ms = _Olist(deposits=("deposito devolucoes",)), _Olist()
    transfers.post_ms_stock(_DBCount(), b, ms, sp, budget=-1)  # sem tempo: não mexe em nada
    assert b.status == "posting" and not ms.moves and not sp.moves
    transfers.post_ms_stock(_DBCount(), b, ms, sp)
    assert b.status == "stocked" and len(ms.moves) == 2
    assert any(c.get("sp_out") and not c.get("ok") for c in commits)  # gravou a saída de SP antes da entrada no MS
    transfers.post_ms_stock(_DBCount(), b, ms, sp)  # repetir não move de novo
    assert len(ms.moves) == 2


def test_destination_entry_imports_xml_without_stock(monkeypatch):
    class _Acc:
        def __init__(self, fail=None):
            self.fail, self.imported = fail, []

        def get_invoice_xml(self, invoice_id):
            return "<nfeProc>x</nfeProc>"

        def import_invoice_xml(self, xml, post_stock=False):
            if self.fail:
                raise OlistError(self.fail)
            self.imported.append((xml, post_stock))
            return {"idNotaFiscal": "55"}

    sender, dest = _Acc(), _Acc()
    monkeypatch.setattr(transfers, "_clients", lambda batch: (sender, dest))
    b = TransferBatch(number=1, direction="to_ms", erp_invoice_id="9", erp_invoice_status="authorized")
    transfers.import_into_destination(_DB(), b)
    assert dest.imported == [("<nfeProc>x</nfeProc>", False)] and b.dest_entry_id == "55"
    monkeypatch.setattr(transfers, "_clients", lambda batch: (sender, _Acc("Nota fiscal já cadastrada")))
    b2 = TransferBatch(number=2, direction="to_ms", erp_invoice_id="9", erp_invoice_status="authorized")
    transfers.import_into_destination(_DB(), b2)
    assert b2.dest_entry_id == "existente"


def _lost_response_case(notes):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")

    class _Timeout(_Sender):
        def create_invoice(self, nota):
            raise OlistError("Falha de conexão com Olist: The read operation timed out")

        def call(self, method, **params):
            return {"notas_fiscais": [{"nota_fiscal": {"id": i, "numero": n, "data_emissao": today, "valor": "40.00",
                                                       "situacao": "1"}} for i, n in notes]}

    b = TransferBatch(number=3, direction="to_ms", status="closed", amount=Decimal("40"))
    b.returns = [_ret("A1", ("SKU-1", 1, "100"))]
    return b, _Timeout()


def test_transfer_invoice_timeout_adopts_the_note_the_olist_created():
    b, sender = _lost_response_case([("88", "100116")])
    transfers.create_transfer_invoice(_DB(), b, sender, {"cpf_cnpj": "12345678000271"})
    assert b.erp_invoice_id == "88" and b.erp_invoice_number == "100116"


def test_transfer_invoice_stops_when_olist_has_two_equal_drafts():
    # 01/12: o Olist criou a nota duas vezes (100116 e 100117); o app não pode escolher uma e seguir
    b, sender = _lost_response_case([("88", "100116"), ("89", "100117")])
    with pytest.raises(transfers.TransferError, match="100116, 100117"):
        transfers.create_transfer_invoice(_DB(), b, sender, {"cpf_cnpj": "12345678000271"})
    assert b.erp_invoice_id is None


def test_invoice_creation_is_not_retried_after_timeout(monkeypatch):
    import httpx

    from app.erp.olist import OlistClient

    posts = []

    class _Http:
        def post(self, url, data=None, **kw):
            posts.append(kw.get("timeout"))
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr("app.erp.olist.time.sleep", lambda s: None)
    client = OlistClient("t", "https://x", http=_Http())
    with pytest.raises(OlistError, match="conexão"):
        client.create_invoice({"tipo": "S"})
    assert posts == [180]  # uma tentativa só, com tempo maior
    posts.clear()
    with pytest.raises(OlistError):
        client.call("produtos.pesquisa.php", pesquisa="x")
    assert len(posts) == 3  # consultas continuam com novas tentativas
